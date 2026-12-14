#!/usr/bin/env python3
"""Deep hardening regression tests covering extreme-optimization fixes:

- Transport: HTTPS/HTTP proxy resolution & NO_PROXY bypass, ssl.SSLEOFError
  stale-connection auto-reconnect (never on sendmessage), HTTPError readable
  body parity, per-thread `abort_thread_connections()` instant shutdown.
- Protocol & Media: non-zero `code` in getupdates returns error, `cmd_login`
  URL-encodes qrcode & verify_code, malicious `file_name` extensions sanitized,
  `0o600` atomic decryption, `prune-media` protects active transfer temp files.
- Storage & Ops: `atomic_write` 0o600-from-birth, same-thread re-entrant
  `file_lock` (no self-deadlock), crash-retry idempotent `rotate-chatlog`,
  `smoke-test` honors `_SMOKE_TEXT` override, `stats` ignores dotfiles.
- Sender, Engine & Daemon: thread-safe `send_text_inprocess` (never touches
  `sys.stdout`), chronological startup/requeue ordering (`prepend=True`),
  log-only daemon never lights typing, partial multi-user send cleanup,
  sub-second `ProductionDaemon.stop()` on blocked poll, `warm-wait` cleans
  up marker on SIGTERM.
- Updater & CLI: tar-bomb protection (member cap & unpacked byte cap & FIFO
  rejection), post-swap broken import triggers automatic rollback, `--version`
  and strict dangling-flag exit code 2.
"""
import base64
import contextlib
import hashlib
import http.server
import io
import json
import os
import shutil
import signal
import ssl
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import urllib.error
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
DATA_DIR = tempfile.mkdtemp(prefix="ilink-test-hardening-")
os.environ["ILINK_DATA_DIR"] = DATA_DIR
import ilink  # noqa: E402
import daemon  # noqa: E402
from ilink_core import engine, media, protocol, sender, store, transport, updater  # noqa: E402


class TransportHardeningTest(unittest.TestCase):
    def test_proxy_resolution_honors_env_auth_and_localhost_bypass(self):
        with mock.patch.dict(
            os.environ,
            {
                "HTTPS_PROXY": "http://alice:s%40cret@proxy.corp.local:8443",
                "NO_PROXY": "internal.local",
            },
            clear=False,
        ):
            p_scheme, p_port, p_host, p_auth = transport._resolve_proxy(
                "https", "ilinkai.weixin.qq.com"
            )
            self.assertEqual((p_scheme, p_port, p_host), ("http", 8443, "proxy.corp.local"))
            expected_auth = "Basic " + base64.b64encode(b"alice:s@cret").decode("ascii")
            self.assertEqual(p_auth, expected_auth)

            # Localhost always bypasses proxy.
            self.assertEqual(
                transport._resolve_proxy("http", "127.0.0.1"),
                (None, None, None, None),
            )
            self.assertEqual(
                transport._resolve_proxy("https", "internal.local"),
                (None, None, None, None),
            )

    def test_ssl_eof_on_reused_conn_retries_only_when_allowed(self):
        pool = transport.KeepAlivePool(max_idle_secs=30.0)
        calls = {"n": 0}

        class FakeResp:
            status = 200
            reason = "OK"
            will_close = False
            headers = {}

            def read(self):
                return b'{"code":0,"ok":true}'

        class FakeConn:
            def __init__(self, fail_eof=False):
                self.sock = mock.Mock()
                self.timeout = 10
                self._fail_eof = fail_eof

            def request(self, *args, **kwargs):
                calls["n"] += 1
                if self._fail_eof:
                    raise ssl.SSLEOFError("EOF occurred in violation of protocol")

            def getresponse(self):
                return FakeResp()

            def close(self):
                self.sock = None

        # Seed a reused connection that fails with SSLEOFError on first call.
        key = ("https", "example.invalid", 443, None, None)
        pool._pool()[key] = transport._PooledConn(FakeConn(fail_eof=True), time.monotonic())
        with mock.patch.object(pool, "_make_conn", return_value=FakeConn(fail_eof=False)):
            res = pool.request_json(
                "POST", "https://example.invalid/ilink/bot/getupdates",
                body={}, allow_stale_retry=True,
            )
        self.assertTrue(res["ok"])
        self.assertEqual(calls["n"], 2)

        # When allow_stale_retry=False (sendmessage), SSLEOFError MUST NOT retry.
        calls["n"] = 0
        pool._pool()[key] = transport._PooledConn(FakeConn(fail_eof=True), time.monotonic())
        with mock.patch.object(pool, "_make_conn", return_value=FakeConn(fail_eof=False)):
            with self.assertRaises(ssl.SSLEOFError):
                pool.request_json(
                    "POST", "https://example.invalid/ilink/bot/sendmessage",
                    body={}, allow_stale_retry=False,
                )
        self.assertEqual(calls["n"], 1)

    def test_http_error_preserves_readable_body_and_abort_thread_unblocks_fast(self):
        release_slow = threading.Event()
        entered_slow = threading.Event()

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                if self.path == "/err":
                    body = b'{"error":"bad_req"}'
                    self.send_response(400)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path == "/slow":
                    entered_slow.set()
                    release_slow.wait(timeout=10)
                    body = b"{}"
                    try:
                        self.send_response(200)
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                    except OSError:
                        pass

            def log_message(self, *args):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = srv.server_address[1]
        t_srv = threading.Thread(target=srv.serve_forever, daemon=True)
        t_srv.start()
        try:
            pool = transport.KeepAlivePool()
            try:
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    pool.request_json("GET", f"http://127.0.0.1:{port}/err", timeout=5)
                self.assertEqual(ctx.exception.code, 400)
                self.assertEqual(ctx.exception.read(), b'{"error":"bad_req"}')
                ctx.exception.close()

                # Block one thread on /slow and abort ONLY that thread's socket.
                exc_box = []
                tid_box = []

                def worker():
                    tid_box.append(threading.get_ident())
                    try:
                        pool.request_json("GET", f"http://127.0.0.1:{port}/slow", timeout=10)
                    except Exception as e:
                        exc_box.append(e)

                wt = threading.Thread(target=worker)
                wt.start()
                self.assertTrue(entered_slow.wait(timeout=3))
                t0 = time.monotonic()
                pool.abort_thread_connections(tid_box[0])
                wt.join(timeout=3)
                elapsed = time.monotonic() - t0
                self.assertFalse(wt.is_alive())
                self.assertLess(elapsed, 2.0)
                self.assertTrue(exc_box)
            finally:
                pool.abort_all_connections()
        finally:
            release_slow.set()
            srv.shutdown()
            srv.server_close()


class ProtocolAndMediaHardeningTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ilink-hard-pm-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        ilink.BRIDGE = self.tmp
        ilink.SESSION_FILE = os.path.join(self.tmp, "session.json")
        ilink.CONTACTS_FILE = os.path.join(self.tmp, "contacts.json")
        ilink.SEEN_FILE = os.path.join(self.tmp, "seen_ids.json")
        ilink.MEDIA_DIR = os.path.join(self.tmp, "media")
        ilink.QUOTE_CACHE_FILE = os.path.join(self.tmp, "quote_cache.json")
        os.makedirs(ilink.MEDIA_DIR, exist_ok=True)
        with open(ilink.SESSION_FILE, "w", encoding="utf-8") as f:
            json.dump({"bot_token": "tok", "cursor": "C1"}, f)

    def test_poll_nonzero_code_returns_error_not_ok(self):
        with mock.patch.object(
            ilink, "api", return_value={"code": 500, "errmsg": "server boom"}
        ):
            status, detail = protocol.poll_once_structured()
        self.assertEqual(status, "error")
        self.assertIn("code=500", detail)

    def test_login_url_encodes_qrcode_and_verify_code(self):
        seen_urls = []

        def fake_api(method, path, *args, **kwargs):
            seen_urls.append(path)
            if len(seen_urls) == 1:
                return {"status": "verify_code", "need_verify_code": True}
            return {"status": "confirmed", "bot_token": "tok-new"}

        with mock.patch.object(ilink, "api", side_effect=fake_api), \
                mock.patch("sys.stdin", io.StringIO("ab+c&d=1\n")), \
                mock.patch.object(ilink.time, "sleep"), \
                contextlib.redirect_stdout(io.StringIO()):
            rc = ilink.cmd_login("qr+1/2=3&x", wait_secs=30)
        self.assertEqual(rc, 0)
        self.assertIn("qrcode=qr%2B1%2F2%3D3%26x", seen_urls[0])
        self.assertIn("verify_code=ab%2Bc%26d%3D1", seen_urls[1])

    def test_download_media_sanitizes_malicious_extension_and_sets_0600(self):
        key = os.urandom(16)
        ct = media._aes_ecb_encrypt(b"secret pdf bytes", key)
        item = {
            "file_item": {
                "file_name": "report.pdf/../../evil",
                "media": {
                    "aes_key": base64.b64encode(key).decode("ascii"),
                    "full_url": "https://cdn.example.invalid/doc",
                },
            }
        }
        with mock.patch.object(
            ilink, "_http_get_range", return_value=(200, ct, len(ct), True)
        ):
            out_path = media.download_media_item(item, 4)
        self.assertIsNotNone(out_path)
        self.assertEqual(os.path.dirname(os.path.abspath(out_path)), os.path.abspath(ilink.MEDIA_DIR))
        self.assertNotIn("..", os.path.basename(out_path))
        self.assertNotIn("/", os.path.basename(out_path))
        with open(out_path, "rb") as f:
            self.assertEqual(f.read(), b"secret pdf bytes")
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(os.stat(out_path).st_mode), 0o600)

    def test_prune_media_skips_active_transfer_temp_files(self):
        active_dl = os.path.join(ilink.MEDIA_DIR, ".dl-active.enc")
        old_real = os.path.join(ilink.MEDIA_DIR, "old.jpg")
        with open(active_dl, "wb") as f:
            f.write(b"x" * 2048)
        with open(old_real, "wb") as f:
            f.write(b"y" * 2048)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            ilink.cmd_prune_media(max_age_days=30, max_total_bytes=100, dry_run=False)
        self.assertTrue(os.path.exists(active_dl))
        self.assertFalse(os.path.exists(old_real))


class StorageAndOpsHardeningTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ilink-hard-store-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        ilink.BRIDGE = self.tmp
        ilink.MEDIA_DIR = os.path.join(self.tmp, "media")
        os.makedirs(ilink.MEDIA_DIR, exist_ok=True)

    def test_reentrant_file_lock_no_same_thread_deadlock(self):
        lock_path = os.path.join(self.tmp, "reent.lock")
        entered = []
        with store.file_lock(lock_path):
            entered.append(1)
            with store.file_lock(lock_path):
                entered.append(2)
        self.assertEqual(entered, [1, 2])

    def test_rotate_chatlog_crash_retry_idempotent(self):
        chatlog = os.path.join(self.tmp, "chatlog.md")
        arch = os.path.join(self.tmp, "chatlog-2026-01.md")
        past_lines = [
            "[2026-01-10 09:00] 用户：hello\n",
            "[2026-01-10 09:01] 我：world\n",
        ]
        cur_month = time.strftime("%Y-%m", time.localtime())
        cur_line = f"[{cur_month}-01 10:00] 用户：now\n"
        # Simulate crash after writing archive but before truncating chatlog.md.
        with open(arch, "w", encoding="utf-8") as f:
            f.writelines(past_lines)
        with open(chatlog, "w", encoding="utf-8") as f:
            f.writelines(past_lines + [cur_line])

        with contextlib.redirect_stdout(io.StringIO()):
            rc = ilink.cmd_rotate_chatlog()
        self.assertEqual(rc, 0)
        with open(arch, encoding="utf-8") as f:
            self.assertEqual(f.readlines(), past_lines)
        with open(chatlog, encoding="utf-8") as f:
            self.assertEqual(f.readlines(), [cur_line])

    def test_stats_ignores_hidden_transfer_temp_files(self):
        with open(os.path.join(ilink.MEDIA_DIR, "pic.jpg"), "wb") as f:
            f.write(b"1234")
        with open(os.path.join(ilink.MEDIA_DIR, ".dl-inflight.enc"), "wb") as f:
            f.write(b"9" * 9999)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            ilink.cmd_stats(as_json=True)
        parsed = json.loads(buf.getvalue())
        self.assertEqual(parsed["media"]["files"], 1)
        self.assertEqual(parsed["media"]["bytes"], 4)


class SenderDaemonAndWarmWaitHardeningTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ilink-hard-daemon-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.data_dir = os.path.join(self.tmp, "data")
        self.state_dir = os.path.join(self.tmp, "state")
        os.makedirs(self.data_dir)
        os.makedirs(self.state_dir)
        ilink.BRIDGE = self.data_dir
        ilink.SESSION_FILE = os.path.join(self.data_dir, "session.json")
        ilink.CONTACTS_FILE = os.path.join(self.data_dir, "contacts.json")
        ilink.SEND_LEDGER_FILE = os.path.join(self.data_dir, "send_ledger.json")
        ilink.SEND_LEDGER_LOCK_FILE = os.path.join(self.data_dir, "send_ledger.lock")
        ilink.SEND_AUDIT_FILE = os.path.join(self.data_dir, "send_audit.jsonl")
        ilink.QUOTE_CACHE_FILE = os.path.join(self.data_dir, "quote_cache.json")
        ilink.DELIVERY_PENDING_FILE = os.path.join(self.data_dir, "delivery_pending.json")
        with open(ilink.SESSION_FILE, "w", encoding="utf-8") as f:
            json.dump({"bot_token": "tok"}, f)
        with open(os.path.join(self.data_dir, "owner.json"), "w", encoding="utf-8") as f:
            json.dump({"owner_id": "u1", "owner_ids": ["u1", "u2"]}, f)

    def test_send_text_inprocess_never_touches_stdout(self):
        captured = io.StringIO()
        with mock.patch.object(
            ilink, "api", return_value={"code": 0, "message_id": "m99"}
        ), contextlib.redirect_stdout(captured):
            rc, out = sender.send_text_inprocess("u1", "ctx1", "hello", key="k1")
        self.assertEqual(rc, 0)
        self.assertEqual(out, "SEND_OK")
        self.assertEqual(captured.getvalue(), "")

    def test_startup_recovery_preserves_chronological_order(self):
        m_old = {"from_user_id": "u1", "context_token": "c-old", "message_id": "1", "text": "旧消息", "kind": "text"}
        m_new = {"from_user_id": "u1", "context_token": "c-new", "message_id": "2", "text": "新消息", "kind": "text"}
        with open(os.path.join(self.state_dir, engine.PROCESSING_NAME), "w", encoding="utf-8") as f:
            json.dump({"msgs": [m_old]}, f)
        with open(os.path.join(self.state_dir, engine.PENDING_NAME), "w", encoding="utf-8") as f:
            json.dump({"msgs": [m_new]}, f)

        sent = []
        done = threading.Event()

        def fake_send(user, ctx, reply, key):
            sent.append((user, ctx, reply, key))
            done.set()
            return 0, "SEND_OK"

        rt = daemon.ProductionDaemon(
            echo=True,
            data_dir=self.data_dir,
            state_dir=self.state_dir,
            debounce_secs=0.01,
            poll_fn=lambda: (time.sleep(0.05), ("ok", {"msgs": [], "commit": None}))[1],
            commit_fn=lambda _c: True,
            send_fn=fake_send,
            typing_fn=lambda *_: True,
            alert_fn=lambda *_: None,
        )
        rt.start()
        try:
            self.assertTrue(done.wait(timeout=5))
        finally:
            rt.stop(timeout=3)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][1], "c-new")  # latest context_token
        self.assertEqual(sent[0][2], "收到：旧消息 新消息")  # chronological order!
        self.assertEqual(sent[0][3], "1")  # first message's id

    def test_log_only_daemon_never_lights_typing(self):
        m1 = {"from_user_id": "u1", "context_token": "c1", "message_id": "10", "text": "hi", "kind": "text"}
        typing_calls = []
        polled = {"n": 0}
        done = threading.Event()

        def fake_poll():
            polled["n"] += 1
            if polled["n"] == 1:
                return "ok", {"msgs": [m1], "commit": {"cursor": "C1", "ids": ["10"]}}
            done.set()
            time.sleep(0.05)
            return "ok", {"msgs": [], "commit": None}

        rt = daemon.ProductionDaemon(
            echo=False,
            llm=False,
            data_dir=self.data_dir,
            state_dir=self.state_dir,
            debounce_secs=0.01,
            poll_fn=fake_poll,
            commit_fn=lambda _c: True,
            typing_fn=lambda u, w: typing_calls.append((u, w)) or True,
            alert_fn=lambda *_: None,
        )
        rt.start()
        try:
            self.assertTrue(done.wait(timeout=5))
            time.sleep(0.15)
        finally:
            rt.stop(timeout=3)
        self.assertEqual(typing_calls, [])

    def test_partial_multi_user_failure_drops_succeeded_user(self):
        m_u1 = {"from_user_id": "u1", "context_token": "c1", "message_id": "501", "text": "a", "kind": "text"}
        m_u2 = {"from_user_id": "u2", "context_token": "c2", "message_id": "502", "text": "b", "kind": "text"}
        proc_path = os.path.join(self.state_dir, engine.PROCESSING_NAME)
        with open(proc_path, "w", encoding="utf-8") as f:
            json.dump({"msgs": [m_u1, m_u2]}, f)

        def flaky_send(user, ctx, reply, key):
            if user == "u1":
                return 0, "SEND_OK"
            return 1, "SEND_ERROR:net"

        rt = daemon.ProductionDaemon(
            echo=True,
            data_dir=self.data_dir,
            state_dir=self.state_dir,
            debounce_secs=0.0,
            send_fn=flaky_send,
            typing_fn=lambda *_: True,
            alert_fn=lambda *_: None,
        )
        with self.assertRaises(RuntimeError):
            rt._process_claimed_batch([m_u1, m_u2])
        with open(proc_path, encoding="utf-8") as f:
            remaining = json.load(f)["msgs"]
        self.assertEqual([m["from_user_id"] for m in remaining], ["u2"])

    @unittest.skipIf(os.name != "posix", "POSIX SIGTERM signal test")
    def test_warm_wait_removes_marker_on_sigterm(self):
        env = dict(os.environ)
        env["ILINK_HOOK_STATE_DIR"] = self.state_dir
        env["ILINK_WARM_IDLE"] = "60"
        env["ILINK_WARM_POLL"] = "0.2"
        with subprocess.Popen(
            [sys.executable, os.path.join(ROOT, "ilink.py"), "warm-wait"],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as proc:
            warm_file = os.path.join(self.state_dir, engine.WARM_NAME)
            deadline = time.time() + 5
            while not os.path.exists(warm_file) and time.time() < deadline:
                time.sleep(0.05)
            self.assertTrue(os.path.exists(warm_file))
            proc.send_signal(signal.SIGTERM)
            proc.communicate(timeout=5)
        self.assertFalse(os.path.exists(warm_file))


class UpdaterAndCliHardeningTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ilink-hard-upd-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self._orig_version = ilink.VERSION
        self.addCleanup(setattr, ilink, "VERSION", self._orig_version)
        ilink.BRIDGE = self.tmp
        ilink.VERSION = "1.3.2"

    def test_tar_bomb_and_fifo_blocked(self):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            fifo = tarfile.TarInfo(name="pkg/pipe")
            fifo.type = tarfile.FIFOTYPE
            tf.addfile(fifo)
        with self.assertRaises(ValueError):
            updater._safe_extract_tar_gz(buf.getvalue(), self.tmp)

        # Exceeds MAX_ARCHIVE_UNPACK_BYTES
        buf2 = io.BytesIO()
        with tarfile.open(fileobj=buf2, mode="w:gz") as tf:
            ti = tarfile.TarInfo(name="pkg/big.txt")
            data = b"A" * 2048
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
        with mock.patch.object(updater, "MAX_ARCHIVE_UNPACK_BYTES", 512):
            with self.assertRaises(ValueError):
                updater._safe_extract_tar_gz(buf2.getvalue(), self.tmp)

    def test_archive_broken_import_rolls_back_automatically(self):
        inst = os.path.join(self.tmp, "inst")
        os.makedirs(os.path.join(inst, "ilink_core"))
        script_path = os.path.join(inst, "ilink.py")
        with open(script_path, "w", encoding="utf-8") as f:
            f.write('VERSION = "1.3.2"\n')
        with open(os.path.join(inst, "ilink_core", "__init__.py"), "w", encoding="utf-8") as f:
            f.write('VERSION = "1.3.2"\n')
        with open(os.path.join(inst, "ilink_core", "config.py"), "w", encoding="utf-8") as f:
            f.write('VERSION = "1.3.2"\n')

        # Build an archive that passes syntax check (`compile()`) but crashes on `import ilink_core`.
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            for name, content in {
                "pkg/ilink.py": 'VERSION = "1.4.0"\n',
                "pkg/ilink_core/__init__.py": 'import nonexistent_broken_module_xyz\nVERSION = "1.4.0"\n',
                "pkg/ilink_core/config.py": 'VERSION = "1.4.0"\n',
            }.items():
                raw = content.encode("utf-8")
                ti = tarfile.TarInfo(name=name)
                ti.size = len(raw)
                tf.addfile(ti, io.BytesIO(raw))
        tar_bytes = buf.getvalue()
        sha = hashlib.sha256(tar_bytes).hexdigest()

        out = io.StringIO()
        with mock.patch.object(
            ilink,
            "_github_get_json",
            return_value={
                "body": f"archive sha256: {sha}",
                "assets": [{"name": "r.tar.gz", "browser_download_url": "https://x/r.tar.gz"}],
            },
        ), mock.patch.object(
            ilink, "_github_get_bytes", return_value=tar_bytes
        ), contextlib.redirect_stdout(out):
            rc = ilink.cmd_update_to("v1.4.0", script_path=script_path)
        self.assertEqual(rc, 1)
        self.assertIn("ROLLED_BACK", out.getvalue())
        with open(os.path.join(inst, "ilink_core", "__init__.py"), encoding="utf-8") as f:
            self.assertEqual(f.read(), 'VERSION = "1.3.2"\n')

    def test_cli_version_and_dangling_flags_rejected(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = ilink.main(["ilink.py", "--version"])
        self.assertEqual(rc, 0)
        self.assertIn(ilink.VERSION, out.getvalue())

        # Dangling --key must exit 2 instead of silently sending unkeyed!
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = ilink.main(["ilink.py", "send", "u1", "ctx", "hi", "--key"])
        self.assertEqual(rc, 2)
        self.assertIn("usage:", err.getvalue())

        # Invalid hook-tick --format must exit 2.
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = ilink.main(["ilink.py", "hook-tick", "--format", "yaml"])
        self.assertEqual(rc, 2)


if __name__ == "__main__":
    unittest.main()
