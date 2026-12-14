#!/usr/bin/env python3
"""Tests for the production two-thread `daemon.ProductionDaemon` runtime."""
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import daemon  # noqa: E402
from ilink_core import engine  # noqa: E402


class ProductionDaemonTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ilink-prod-daemon-")
        self.data_dir = os.path.join(self.root, "data")
        self.state_dir = os.path.join(self.root, "state")
        os.makedirs(self.data_dir)
        os.makedirs(self.state_dir)
        with open(os.path.join(self.data_dir, "owner.json"), "w", encoding="utf-8") as f:
            json.dump({"owner_id": "u1", "owner_ids": ["u1"]}, f)
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def test_short_debounce_and_presend_recheck_merges_burst_in_process(self):
        # Message 1 starts composing; while reply_fn is running, message 2 lands
        # via Poller -> pre-send recheck merges [m1, m2] and sends ONE reply with
        # zero subprocess calls.
        m1 = {"from_user_id": "u1", "context_token": "c1", "message_id": "101", "text": "吃完了", "kind": "text"}
        m2 = {"from_user_id": "u1", "context_token": "c2", "message_id": "102", "text": "吃干净了", "kind": "text"}
        composing_started = threading.Event()
        m2_delivered = threading.Event()
        sent = []
        commits = []
        compose_inputs = []

        poll_round = {"n": 0}

        def fake_poll():
            poll_round["n"] += 1
            if poll_round["n"] == 1:
                return "ok", {"msgs": [m1], "commit": {"cursor": "C1", "ids": ["101"]}}
            if poll_round["n"] == 2:
                composing_started.wait(timeout=5)
                return "ok", {"msgs": [m2], "commit": {"cursor": "C2", "ids": ["102"]}}
            time.sleep(0.05)
            return "ok", {"msgs": [], "commit": None}

        def fake_commit(c):
            commits.append(c)
            if c and c.get("cursor") == "C2":
                m2_delivered.set()
            return True

        def fake_reply(user, items, joined):
            compose_inputs.append(joined)
            if len(compose_inputs) == 1:
                composing_started.set()
                m2_delivered.wait(timeout=5)
            return f"合回：{joined}"

        def fake_send(user, ctx, reply, key):
            sent.append((user, ctx, reply, key))
            return 0, "SEND_OK"

        with mock.patch("subprocess.run", side_effect=AssertionError("must not shell out")):
            rt = daemon.ProductionDaemon(
                echo=True,
                data_dir=self.data_dir,
                state_dir=self.state_dir,
                debounce_secs=0.05,
                poll_fn=fake_poll,
                commit_fn=fake_commit,
                send_fn=fake_send,
                typing_fn=lambda *_: True,
                alert_fn=lambda *_: None,
                reply_fn=fake_reply,
            )
            rt.start()
            try:
                deadline = time.time() + 8
                while not sent and time.time() < deadline:
                    time.sleep(0.05)
            finally:
                rt.stop(timeout=5)

        self.assertEqual(len(sent), 1)
        user, ctx, reply, key = sent[0]
        self.assertEqual(user, "u1")
        self.assertEqual(ctx, "c2")  # latest context_token
        self.assertEqual(key, "101")  # idempotency key from first msg of burst
        self.assertIn("吃完了", reply)
        self.assertIn("吃干净了", reply)
        self.assertGreaterEqual(len(compose_inputs), 2)
        self.assertEqual([c["cursor"] for c in commits if c], ["C1", "C2"])
        self.assertFalse(os.path.exists(rt.proc_path))

    def test_startup_recovers_crashed_processing_and_pending(self):
        # Simulate a hard crash that left batches in both processing and pending.
        m1 = {"from_user_id": "u1", "context_token": "c1", "message_id": "201", "text": "旧消息", "kind": "text"}
        m2 = {"from_user_id": "u1", "context_token": "c2", "message_id": "202", "text": "新消息", "kind": "text"}
        with open(os.path.join(self.state_dir, engine.PROCESSING_NAME), "w", encoding="utf-8") as f:
            json.dump({"msgs": [m1]}, f)
        with open(os.path.join(self.state_dir, engine.PENDING_NAME), "w", encoding="utf-8") as f:
            json.dump({"msgs": [m2]}, f)

        sent = []
        done = threading.Event()

        def fake_send(user, ctx, reply, key):
            sent.append((user, ctx, reply, key))
            done.set()
            return 0, "SEND_OK"

        def idle_poll():
            time.sleep(0.05)
            return "ok", {"msgs": [], "commit": None}

        rt = daemon.ProductionDaemon(
            echo=True,
            data_dir=self.data_dir,
            state_dir=self.state_dir,
            debounce_secs=0.02,
            poll_fn=idle_poll,
            commit_fn=lambda _c: True,
            send_fn=fake_send,
            typing_fn=lambda *_: True,
            alert_fn=lambda *_: None,
        )
        rt.start()
        try:
            self.assertTrue(done.wait(timeout=5))
        finally:
            rt.stop(timeout=5)

        self.assertEqual(len(sent), 1)
        self.assertIn("旧消息", sent[0][2])
        self.assertIn("新消息", sent[0][2])

    def test_commit_failure_persisted_and_retried_before_next_poll(self):
        m1 = {"from_user_id": "u1", "context_token": "c1", "message_id": "301", "text": "hi", "kind": "text"}
        events = []
        commit_attempts = {"n": 0}
        both_done = threading.Event()

        def fake_poll():
            events.append("poll")
            if len([e for e in events if e == "poll"]) == 1:
                return "ok", {"msgs": [m1], "commit": {"cursor": "C-RETRY", "ids": ["301"]}}
            both_done.set()
            time.sleep(0.05)
            return "ok", {"msgs": [], "commit": None}

        def flaky_commit(c):
            commit_attempts["n"] += 1
            events.append(f"commit-{commit_attempts['n']}")
            return commit_attempts["n"] >= 2

        rt = daemon.ProductionDaemon(
            echo=False,
            data_dir=self.data_dir,
            state_dir=self.state_dir,
            debounce_secs=0.01,
            poll_fn=fake_poll,
            commit_fn=flaky_commit,
            typing_fn=lambda *_: True,
            alert_fn=lambda *_: None,
        )
        rt.start()
        try:
            self.assertTrue(both_done.wait(timeout=6))
        finally:
            rt.stop(timeout=5)

        # Sequence: poll #1 -> commit-1 (fails, persisted) -> commit-2 (retry succeeds) -> poll #2
        self.assertEqual(events[:4], ["poll", "commit-1", "commit-2", "poll"])
        self.assertFalse(os.path.exists(rt.commit_pending_path))

    def test_alert_loop_and_external_alert_cmd(self):
        alert_file = os.path.join(self.root, "alert_out.json")
        cmd = f'{sys.executable} -c "import sys; open({alert_file!r}, \'w\').write(sys.stdin.read())"'
        alerts_seen = []
        done = threading.Event()
        step = {"n": 0}

        def fake_poll():
            step["n"] += 1
            if step["n"] == 1:
                return "token_expired", "TOKEN_EXPIRED"
            done.set()
            time.sleep(0.05)
            return "ok", {"msgs": [], "commit": None}

        with mock.patch.dict(os.environ, {"ILINK_ALERT_CMD": cmd}):
            rt = daemon.ProductionDaemon(
                echo=False,
                data_dir=self.data_dir,
                state_dir=self.state_dir,
                debounce_secs=0.01,
                poll_fn=fake_poll,
                commit_fn=lambda _c: True,
                typing_fn=lambda *_: True,
                alert_fn=lambda ev, pl: (alerts_seen.append((ev, pl)), engine.dispatch_alert_cmd(ev, pl)),
            )
            # Speed up the 60s expired wait so we transition straight to recovery.
            orig_wait = rt.stop_event.wait
            rt.stop_event.wait = lambda t=None: orig_wait(min(t, 0.05) if t else None)
            rt.start()
            try:
                self.assertTrue(done.wait(timeout=5))
                time.sleep(0.3)
            finally:
                rt.stop(timeout=5)

        self.assertGreaterEqual(len(alerts_seen), 2)
        self.assertEqual(alerts_seen[0][0], "token_expired")
        self.assertEqual(alerts_seen[1][0], "recovered")
        self.assertEqual(alerts_seen[1][1]["kind"], "token")
        # External ILINK_ALERT_CMD received valid JSON on stdin.
        deadline = time.time() + 3
        while not os.path.exists(alert_file) and time.time() < deadline:
            time.sleep(0.05)
        self.assertTrue(os.path.exists(alert_file))
        with open(alert_file, encoding="utf-8") as f:
            recorded = json.load(f)
        self.assertIn(recorded["event"], ("token_expired", "recovered"))


if __name__ == "__main__":
    unittest.main()
