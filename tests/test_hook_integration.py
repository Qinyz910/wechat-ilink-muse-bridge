#!/usr/bin/env python3
"""Integration tests for the Muse hook driver script + `ilink_core.engine` hook-tick.

Runs examples/muse-hook/ilink-watch.sh (now a thin zero-jq wrapper calling
`ilink.py hook-tick --format shell`) in a sandbox against the real
`ilink_core.engine.run_hook_tick` with scripted poll/commit/typing callbacks,
pinning the full two-phase contract end to end:

  * a batch is queued BEFORE commit is called, exactly once
  * an empty batch still commits
  * a failing commit leaves the queue intact and persists in the commit ledger
  * stale-claim recycling never overwrites a non-empty pending queue
  * a hard crash (empty/invalid poll output) is a poll failure, not silence
  * a corrupt or misshapen pending queue is quarantined (PENDING_CORRUPT)
  * a second instance cannot run while `ilink-watch.lock` is held
  * secondary allowlisted owners (`owner_ids`) also receive instant typing (R-07)

    python3 -m unittest discover -s tests -v
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT_SRC = os.path.join(ROOT, "examples", "muse-hook", "ilink-watch.sh")

RUNTIME_STUB = """# Test stub for the Muse hook runtime library (the script sources it).
log() { echo "LOG $*" >> "$TRACE_CALLS"; }
silent() { echo "SILENT $*" >> "$TRACE_CALLS"; }
wake() { echo "WAKE $1 $2" >> "$TRACE_CALLS"; }
"""

FAKE_CLIENT_TEMPLATE = """#!/usr/bin/env python3
import json, os, sys
sys.path.insert(0, {root!r})
import ilink  # noqa: E402
from ilink_core import engine  # noqa: E402

trace = os.environ["TRACE_CALLS"]
HERE = os.path.dirname(os.path.abspath(__file__))
CURSOR_FILE = os.path.join(HERE, "cursor")
FAIL_ONCE_FILE = os.path.join(HERE, "fail_commit_once")

if len(sys.argv) > 1 and sys.argv[1] == "version-check":
    sys.exit(0)

def fake_poll():
    cur = ""
    if os.path.exists(CURSOR_FILE):
        with open(CURSOR_FILE, encoding="utf-8") as f:
            cur = f.read().strip()
    raw = os.environ.get("FAKE_OUT2", "") if cur == "B2" else os.environ.get("FAKE_OUT", "")
    if raw.startswith("TOKEN_STALE"):
        return "token_stale", raw
    if raw.startswith("NO_TOKEN") or raw.startswith("TOKEN_EXPIRED"):
        return "token_expired", raw
    if raw.startswith("POLL_ERROR"):
        return "error", raw
    try:
        data = json.loads(raw)
    except Exception:
        return "error", "POLL_CRASH:empty-or-invalid-output"
    if not isinstance(data, dict) or not isinstance(data.get("msgs"), list):
        return "error", "POLL_CRASH:empty-or-invalid-output"
    return "ok", data

def fake_commit(payload):
    data = json.dumps(payload, separators=(",", ":"))
    if os.environ.get("FAKE_COMMIT_FAIL") or os.path.exists(FAIL_ONCE_FILE):
        if os.path.exists(FAIL_ONCE_FILE):
            os.remove(FAIL_ONCE_FILE)
        with open(trace, "a", encoding="utf-8") as f:
            f.write("COMMIT_FAIL " + data + "\\n")
        return False
    state_dir = os.environ.get("ILINK_HOOK_STATE_DIR") or os.environ["ILINK_HOOK_STATE"]
    pend = os.path.join(state_dir, "ilink-pending.json")
    order = "ORDER_OK" if os.path.exists(pend) else "ORDER_NA"
    with open(trace, "a", encoding="utf-8") as f:
        f.write("COMMIT " + data + " " + order + "\\n")
    if payload.get("cursor"):
        with open(CURSOR_FILE, "w", encoding="utf-8") as f:
            f.write(payload["cursor"])
    return True

def fake_typing(sender, word):
    with open(trace, "a", encoding="utf-8") as f:
        f.write(f"TYPING {{sender}} {{word}}\\n")
    return True

res = engine.run_hook_tick(poll_fn=fake_poll, commit_fn=fake_commit, typing_fn=fake_typing)
if not res["locked_out"]:
    for msg in res["logs"]:
        print("LOG\\t" + engine._sanitize_tsv(msg))
    if res["action"] == "wake" and res["event"]:
        p = json.dumps(res["payload"] or {{}}, ensure_ascii=False, separators=(",", ":"))
        print("WAKE\\t" + engine._sanitize_tsv(res["event"]) + "\\t" + engine._sanitize_tsv(p))
    elif res["action"] == "silent":
        print("SILENT\\t" + engine._sanitize_tsv(res["message"] or ""))
"""

BATCH = json.dumps({
    "msgs": [{"from_user_id": "owner1", "message_type": 1, "message_id": 7,
              "item_list": [{"type": 1, "text_item": {"text": "hi"}}]}],
    "commit": {"cursor": "B2", "ids": ["7"]},
})
EMPTY = json.dumps({"msgs": [], "commit": {"cursor": "B9", "ids": []}})


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class HookIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ilink-hook-it-")
        self.bridge = os.path.join(self.dir, "bridge")
        self.state = os.path.join(self.dir, "state")
        os.makedirs(self.bridge)
        os.makedirs(self.state)
        self.calls = os.path.join(self.dir, "calls.log")
        open(self.calls, "w", encoding="utf-8").close()
        with open(os.path.join(self.bridge, "ilink.py"), "w", encoding="utf-8") as f:
            f.write(FAKE_CLIENT_TEMPLATE.format(root=ROOT))
        with open(os.path.join(self.bridge, "owner.json"), "w", encoding="utf-8") as f:
            json.dump({"owner_id": "owner1", "owner_ids": ["owner1", "owner2"]}, f)
        self.runtime = os.path.join(self.dir, "runtime.sh")
        with open(self.runtime, "w", encoding="utf-8", newline="\n") as f:
            f.write(RUNTIME_STUB)
        self.script = SCRIPT_SRC
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def run_hook(self, fake_out=None, dry=False, extra_env=None, legacy_env=False):
        env = dict(os.environ)
        env.update({
            "ILINK_DATA_DIR": self.bridge,
            "ILINK_HOOK_STATE_DIR": self.state,
            "ILINK_HOOK_STATE": self.state,
            "ILINK_STALE_USE_MTIME": "1",
            "HATCH_HOOK_RUNTIME": self.runtime,
            "HATCH_HOOK_DRY_RUN": "1" if dry else "0",
            "TRACE_CALLS": self.calls,
        })
        env.pop("ILINK_CLIENT", None)
        if legacy_env:
            env.pop("ILINK_HOOK_STATE_DIR", None)
            env["ILINK_HOOK_STATE"] = self.state
        if fake_out is not None:
            env["FAKE_OUT"] = fake_out
        if extra_env:
            env.update(extra_env)
        r = subprocess.run(
            ["bash", self.script], env=env, capture_output=True, text=True, timeout=60
        )
        assert r.returncode == 0, r.stderr
        with open(self.calls, encoding="utf-8") as f:
            return f.read()

    def pending(self):
        p = os.path.join(self.state, "ilink-pending.json")
        if not os.path.exists(p):
            return None
        with open(p, encoding="utf-8") as f:
            return json.load(f)

    def test_batch_is_queued_before_commit(self):
        calls = self.run_hook(BATCH)
        self.assertIn("new_wechat_messages", calls)
        self.assertEqual(self.pending(), {"msgs": json.loads(BATCH)["msgs"]})
        self.assertIn('COMMIT {"cursor":"B2","ids":["7"]} ORDER_OK', calls)
        self.assertIn("TYPING owner1 start", calls)

    def test_secondary_owner_gets_instant_typing(self):
        # R-07 regression: secondary accounts listed in owner_ids must also
        # trigger instant typing on arrival.
        batch2 = json.dumps({
            "msgs": [{"from_user_id": "owner2", "message_type": 1, "message_id": 8}],
            "commit": {"cursor": "B3", "ids": ["8"]},
        })
        calls = self.run_hook(batch2)
        self.assertIn("TYPING owner2 start", calls)

    def test_legacy_state_env_alias_still_works(self):
        calls = self.run_hook(BATCH, legacy_env=True)
        self.assertIn("new_wechat_messages", calls)
        self.assertEqual(self.pending(), {"msgs": json.loads(BATCH)["msgs"]})

    def test_empty_batch_still_commits(self):
        calls = self.run_hook(EMPTY)
        self.assertNotIn("new_wechat_messages", calls)
        self.assertIsNone(self.pending())
        self.assertIn('COMMIT {"cursor":"B9","ids":[]}', calls)

    def test_failed_commit_keeps_queue(self):
        calls = self.run_hook(BATCH, extra_env={"FAKE_COMMIT_FAIL": "1"})
        self.assertIn("new_wechat_messages", calls)
        self.assertEqual(self.pending(), {"msgs": json.loads(BATCH)["msgs"]})
        with open(os.path.join(self.bridge, "poll.log"), encoding="utf-8") as f:
            self.assertIn("COMMIT_FAILED", f.read())

    def test_recycling_never_overwrites_pending(self):
        proc = os.path.join(self.state, "ilink-processing.json")
        with open(proc, "w", encoding="utf-8") as f:
            json.dump({"msgs": [{"message_id": 1}]}, f)
        subprocess.run(["touch", "-d", "15 minutes ago", proc], check=True)
        pend_path = os.path.join(self.state, "ilink-pending.json")
        with open(pend_path, "w", encoding="utf-8") as f:
            json.dump({"msgs": [{"message_id": 2}]}, f)
        self.run_hook(EMPTY)
        self.assertEqual(self.pending(), {"msgs": [{"message_id": 2}]})
        self.assertTrue(os.path.exists(proc))

    def test_crash_output_is_a_poll_failure(self):
        self.run_hook("")
        with open(os.path.join(self.bridge, "poll.log"), encoding="utf-8") as f:
            self.assertIn("POLL_CRASH", f.read())
        with open(os.path.join(self.bridge, "alert-state.json"), encoding="utf-8") as f:
            self.assertIn("err_since", json.load(f))

    def write_warm(self, heartbeat_age=0, until_offset=1800):
        import time
        now = int(time.time())
        warm = {
            "since": now - 60,
            "activity": now - 10,
            "heartbeat": now - heartbeat_age,
            "until": now + until_offset,
        }
        with open(os.path.join(self.state, "ilink-warm.json"), "w", encoding="utf-8") as f:
            json.dump(warm, f)

    def test_warm_worker_suppresses_pending_wake(self):
        pend_path = os.path.join(self.state, "ilink-pending.json")
        with open(pend_path, "w", encoding="utf-8") as f:
            json.dump({"msgs": [{"from_user_id": "owner1", "message_id": 21}]}, f)
        self.write_warm()
        calls = self.run_hook()
        self.assertNotIn("WAKE", calls)
        self.assertIn("warm worker on duty", calls)

    def test_stale_warm_marker_rearms_wake(self):
        pend_path = os.path.join(self.state, "ilink-pending.json")
        with open(pend_path, "w", encoding="utf-8") as f:
            json.dump({"msgs": [{"from_user_id": "owner1", "message_id": 22}]}, f)
        self.write_warm(heartbeat_age=120)
        calls = self.run_hook()
        self.assertIn("WAKE pending_wechat_messages", calls)

    def test_warm_worker_gets_new_batch_without_wake(self):
        self.write_warm()
        calls = self.run_hook(BATCH)
        self.assertEqual(self.pending(), {"msgs": json.loads(BATCH)["msgs"]})
        self.assertIn('COMMIT {"cursor":"B2","ids":["7"]} ORDER_OK', calls)
        self.assertNotIn("WAKE", calls)

    def test_corrupt_pending_is_quarantined_not_treated_as_empty(self):
        pend_path = os.path.join(self.state, "ilink-pending.json")
        with open(pend_path, "w", encoding="utf-8") as f:
            f.write("{corrupt queue")
        calls = self.run_hook(EMPTY)
        self.assertFalse(os.path.exists(pend_path))
        quarantined = [
            n for n in os.listdir(self.state)
            if n.startswith("ilink-pending.json.corrupt-")
        ]
        self.assertEqual(len(quarantined), 1)
        self.assertIn("PENDING_CORRUPT", calls)
        with open(os.path.join(self.bridge, "poll.log"), encoding="utf-8") as f:
            self.assertIn("PENDING_CORRUPT", f.read())
        self.assertIn('COMMIT {"cursor":"B9","ids":[]}', calls)

    def test_structurally_invalid_pending_is_quarantined(self):
        pend_path = os.path.join(self.state, "ilink-pending.json")
        for content in ('{"msgs": "invalid"}', '{}', '{"msgs": 5}'):
            with open(pend_path, "w", encoding="utf-8") as f:
                f.write(content)
            before = {
                n for n in os.listdir(self.state)
                if n.startswith("ilink-pending.json.corrupt-")
            }
            calls = self.run_hook(EMPTY)
            self.assertFalse(
                os.path.exists(pend_path), f"misshapen pending survived: {content}"
            )
            after = {
                n for n in os.listdir(self.state)
                if n.startswith("ilink-pending.json.corrupt-")
            }
            self.assertEqual(len(after - before), 1, content)
            self.assertIn("PENDING_CORRUPT", calls)
            with open(os.path.join(self.bridge, "poll.log"), encoding="utf-8") as f:
                self.assertIn("PENDING_CORRUPT", f.read())
            self.assertIn('COMMIT {"cursor":"B9","ids":[]}', calls)

    def test_valid_empty_pending_is_quiet(self):
        pend_path = os.path.join(self.state, "ilink-pending.json")
        with open(pend_path, "w", encoding="utf-8") as f:
            json.dump({"msgs": []}, f)
        calls = self.run_hook()
        self.assertIn("pending file empty", calls)
        self.assertNotIn("PENDING_CORRUPT", calls)
        self.assertTrue(os.path.exists(pend_path))

    def test_lock_excludes_second_instance(self):
        import fcntl
        lock_path = os.path.join(self.state, "ilink-watch.lock")
        with open(lock_path, "w", encoding="utf-8") as lock_f:
            fcntl.flock(lock_f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            calls = self.run_hook(BATCH)
        self.assertEqual(calls.strip(), "")
        self.assertIsNone(self.pending())

    def test_failed_commit_is_deferred_via_ledger_not_duplicated(self):
        open(os.path.join(self.bridge, "fail_commit_once"), "w", encoding="utf-8").close()
        ledger = os.path.join(self.state, "ilink-commit-pending.json")
        calls1 = self.run_hook(BATCH)
        self.assertIn("new_wechat_messages", calls1)
        self.assertIn("COMMIT_FAIL", calls1)
        self.assertEqual(self.pending(), {"msgs": json.loads(BATCH)["msgs"]})
        with open(ledger, encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"cursor": "B2", "ids": ["7"]})
        with open(os.path.join(self.bridge, "poll.log"), encoding="utf-8") as f:
            self.assertIn("COMMIT_FAILED", f.read())
        os.remove(os.path.join(self.state, "ilink-pending.json"))
        open(self.calls, "w", encoding="utf-8").close()
        calls2 = self.run_hook(BATCH, extra_env={"FAKE_OUT2": EMPTY})
        self.assertIn('COMMIT {"cursor":"B2","ids":["7"]}', calls2)
        self.assertLess(
            calls2.index('COMMIT {"cursor":"B2"'),
            calls2.index('COMMIT {"cursor":"B9"'),
        )
        self.assertNotIn("new_wechat_messages", calls2)
        self.assertIsNone(self.pending())
        self.assertFalse(os.path.exists(ledger))
        with open(os.path.join(self.bridge, "cursor"), encoding="utf-8") as f:
            self.assertEqual(f.read(), "B9")

    def test_pending_wake_reports_real_message_count(self):
        pend_path = os.path.join(self.state, "ilink-pending.json")
        with open(pend_path, "w", encoding="utf-8") as f:
            json.dump(
                {"msgs": [{"from_user_id": "owner1", "message_id": n} for n in (11, 12, 13)]},
                f,
            )
        calls = self.run_hook()
        self.assertIn('WAKE pending_wechat_messages {"count":3', calls)


if __name__ == "__main__":
    unittest.main()
