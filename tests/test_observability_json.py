#!/usr/bin/env python3
"""Tests for `--json` observability output, structured bridge.jsonl redaction/rotation, and fast warm-wait."""
import contextlib
import io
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
DATA_DIR = tempfile.mkdtemp(prefix="ilink-test-obs-data-")
STATE_DIR = tempfile.mkdtemp(prefix="ilink-test-obs-state-")
os.environ["ILINK_DATA_DIR"] = DATA_DIR
os.environ["ILINK_HOOK_STATE_DIR"] = STATE_DIR
import ilink  # noqa: E402
from ilink_core import engine, store  # noqa: E402


class ObservabilityJsonTest(unittest.TestCase):
    def setUp(self):
        ilink.BRIDGE = DATA_DIR
        ilink.SESSION_FILE = os.path.join(DATA_DIR, "session.json")
        ilink.CONTACTS_FILE = os.path.join(DATA_DIR, "contacts.json")
        ilink.SEEN_FILE = os.path.join(DATA_DIR, "seen_ids.json")
        ilink.SEND_LEDGER_FILE = os.path.join(DATA_DIR, "send_ledger.json")
        ilink.SEND_AUDIT_FILE = os.path.join(DATA_DIR, "send_audit.jsonl")
        ilink.QUOTE_CACHE_FILE = os.path.join(DATA_DIR, "quote_cache.json")
        ilink.MEDIA_DIR = os.path.join(DATA_DIR, "media")
        os.environ["ILINK_HOOK_STATE_DIR"] = STATE_DIR
        for d in (DATA_DIR, STATE_DIR):
            for name in os.listdir(d):
                p = os.path.join(d, name)
                if os.path.isfile(p):
                    os.unlink(p)
        os.makedirs(ilink.MEDIA_DIR, exist_ok=True)
        with open(ilink.SESSION_FILE, "w", encoding="utf-8") as f:
            json.dump({"bot_token": "tok", "login_at": int(time.time()) - 120}, f)

    def _run_cli(self, argv):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = ilink.main(argv)
        return rc, json.loads(buf.getvalue())

    def test_health_stats_watchdog_smoke_preflight_json(self):
        rc, h = self._run_cli(["ilink.py", "health", "--offline", "--json"])
        self.assertEqual(rc, 0)
        self.assertEqual(h["verdict"], "OK")
        self.assertTrue(h["auth"]["logged_in"])

        rc, st = self._run_cli(["ilink.py", "stats", "--json"])
        self.assertEqual(rc, 0)
        self.assertEqual(st["session"]["state"], "logged_in")
        self.assertIn("queue", st)

        hb = os.path.join(STATE_DIR, "ilink-heartbeat")
        open(hb, "w", encoding="utf-8").close()
        rc, wd = self._run_cli(["ilink.py", "watchdog", "--json"])
        self.assertEqual(rc, 0)
        self.assertEqual(wd["status"], "ok")

        rc, sm = self._run_cli(["ilink.py", "smoke-test", "--no-send", "--json"])
        self.assertEqual(rc, 0)
        self.assertTrue(sm["ok"])
        self.assertTrue(any(c["name"] == "receive" and c["status"] == "PASS" for c in sm["checks"]))

        with mock.patch("urllib.request.urlopen", return_value=mock.MagicMock()):
            rc, pf = self._run_cli(["ilink.py", "preflight", "--json"])
        self.assertEqual(rc, 0)
        self.assertTrue(pf["ok"])

    def test_structured_log_redacts_secrets_and_rotates(self):
        store.log_event(
            "test",
            "secret_check",
            bot_token="SECRET_TOKEN",
            context_token="SECRET_CTX",
            text="private body",
            safe_count=3,
        )
        log_path = os.path.join(DATA_DIR, "bridge.jsonl")
        with open(log_path, encoding="utf-8") as f:
            entry = json.loads(f.readline())
        self.assertEqual(entry["event"], "secret_check")
        self.assertEqual(entry["safe_count"], 3)
        self.assertNotIn("bot_token", entry)
        self.assertNotIn("context_token", entry)
        self.assertNotIn("text", entry)

        # Force rotation with small max bytes.
        with mock.patch.object(store, "BRIDGE_LOG_MAX_BYTES", 50):
            store.log_event("test", "rotate_trigger", detail="x" * 60)
        self.assertTrue(os.path.exists(log_path + ".1"))

    def test_warm_wait_subsecond_pickup(self):
        # Verify low-latency warm-wait picks up a pending batch well under 1s.
        pend = os.path.join(STATE_DIR, "ilink-pending.json")
        out_buf = io.StringIO()

        def drop_msg():
            time.sleep(0.15)
            with open(pend, "w", encoding="utf-8") as f:
                json.dump({"msgs": [{"message_id": 99}]}, f)

        t = threading.Thread(target=drop_msg)
        t0 = time.monotonic()
        t.start()
        with contextlib.redirect_stdout(out_buf):
            rc = engine.cmd_warm_wait(
                state_dir=STATE_DIR, idle_secs=3, total_secs=60, poll_secs=0.05
            )
        elapsed = time.monotonic() - t0
        t.join(5)
        self.assertEqual(rc, 0)
        self.assertEqual(out_buf.getvalue().strip(), "NEW_MESSAGES")
        self.assertLess(elapsed, 1.0)


if __name__ == "__main__":
    unittest.main()
