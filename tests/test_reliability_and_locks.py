#!/usr/bin/env python3
"""Tests for R-01..R-11 reliability fixes: locked RMW, streaming media, Keep-Alive pool."""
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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
DATA_DIR = tempfile.mkdtemp(prefix="ilink-test-rel-")
os.environ["ILINK_DATA_DIR"] = DATA_DIR
import ilink  # noqa: E402
from ilink_core import media, protocol, store, transport  # noqa: E402


def _pin():
    ilink.BRIDGE = DATA_DIR
    ilink.SESSION_FILE = os.path.join(DATA_DIR, "session.json")
    ilink.CONTACTS_FILE = os.path.join(DATA_DIR, "contacts.json")
    ilink.SEEN_FILE = os.path.join(DATA_DIR, "seen_ids.json")
    ilink.SEND_LEDGER_FILE = os.path.join(DATA_DIR, "send_ledger.json")
    ilink.SEND_LEDGER_LOCK_FILE = os.path.join(DATA_DIR, "send_ledger.lock")
    ilink.SEND_AUDIT_FILE = os.path.join(DATA_DIR, "send_audit.jsonl")
    ilink.DELIVERY_PENDING_FILE = os.path.join(DATA_DIR, "delivery_pending.json")
    ilink.QUOTE_CACHE_FILE = os.path.join(DATA_DIR, "quote_cache.json")
    ilink.QUOTE_CACHE_LOCK_FILE = os.path.join(DATA_DIR, "quote_cache.lock")
    ilink.VERSION_NOTIFY_FILE = os.path.join(DATA_DIR, "version_notify.json")
    ilink.VERSION_NOTIFY_LOCK_FILE = os.path.join(DATA_DIR, "version_notify.lock")
    ilink.MEDIA_DIR = os.path.join(DATA_DIR, "media")
    os.makedirs(ilink.MEDIA_DIR, exist_ok=True)


class ReliabilityLocksTest(unittest.TestCase):
    def setUp(self):
        _pin()
        for name in os.listdir(DATA_DIR):
            p = os.path.join(DATA_DIR, name)
            if os.path.isfile(p):
                os.unlink(p)
        with open(ilink.SESSION_FILE, "w", encoding="utf-8") as f:
            json.dump({"bot_token": "tok"}, f)
        with open(os.path.join(DATA_DIR, "owner.json"), "w", encoding="utf-8") as f:
            json.dump({"owner_id": "u1", "owner_ids": ["u1"]}, f)

    def test_contacts_concurrent_merge_preserves_both_fields(self):
        # R-01: concurrent context_token and typing_ticket updates never clobber each other.
        ilink.save_contacts({"u1": {"context_token": "ctx-0"}})
        errors = []

        def w1():
            try:
                for i in range(15):
                    protocol._merge_contacts_locked(
                        {"u1": {"context_token": f"ctx-{i}", "updated_at": i}}
                    )
            except Exception as e:
                errors.append(e)

        def w2():
            try:
                for i in range(15):
                    protocol._merge_contacts_locked(
                        {"u1": {"typing_ticket": f"tk-{i}", "typing_ticket_at": i}}
                    )
            except Exception as e:
                errors.append(e)

        t1, t2 = threading.Thread(target=w1), threading.Thread(target=w2)
        t1.start()
        t2.start()
        t1.join(10)
        t2.join(10)
        self.assertEqual(errors, [])
        c = ilink.load_contacts()["u1"]
        self.assertEqual(c["context_token"], "ctx-14")
        self.assertEqual(c["typing_ticket"], "tk-14")

    def test_delivery_pending_concurrent_record_and_check(self):
        # R-02: concurrent _record_delivery_pending and _check_delivery_pending preserve entries.
        ilink._record_delivery_pending("m-old", "u1", "cid-old", "text")
        errors = []

        def recorder():
            try:
                for i in range(20):
                    ilink._record_delivery_pending(f"m-{i}", "u1", f"cid-{i}", "text")
            except Exception as e:
                errors.append(e)

        def checker():
            try:
                for _ in range(20):
                    ilink._check_delivery_pending({"m-old"})
            except Exception as e:
                errors.append(e)

        t1, t2 = threading.Thread(target=recorder), threading.Thread(target=checker)
        t1.start()
        t2.start()
        t1.join(10)
        t2.join(10)
        self.assertEqual(errors, [])
        pending = ilink._load_delivery_pending()
        self.assertNotIn("m-old", pending)
        for i in range(20):
            self.assertIn(f"m-{i}", pending)

    def test_subscribe_and_notify_share_lock(self):
        # R-03: cmd_subscribe and _version_notify_locked share VERSION_NOTIFY_LOCK_FILE.
        ilink.save_contacts({"u1": {"context_token": "ctx-1"}})
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            ilink.cmd_subscribe("u1")
        errors = []

        def sub_loop():
            try:
                for i in range(10):
                    with contextlib.redirect_stdout(io.StringIO()):
                        ilink.cmd_subscribe(f"u-extra-{i}")
            except Exception as e:
                errors.append(e)

        def notify_loop():
            try:
                with mock.patch.object(ilink, "cmd_proactive", return_value=0):
                    for _ in range(5):
                        with contextlib.redirect_stdout(io.StringIO()):
                            ilink._version_notify_locked(
                                "v9.9.9", {"tag_name": "v9.9.9", "body": ""}
                            )
            except Exception as e:
                errors.append(e)

        t1, t2 = threading.Thread(target=sub_loop), threading.Thread(target=notify_loop)
        t1.start()
        t2.start()
        t1.join(10)
        t2.join(10)
        self.assertEqual(errors, [])
        st = ilink._load_version_notify()
        self.assertIn("u1", st["subscribed"])
        for i in range(10):
            self.assertIn(f"u-extra-{i}", st["subscribed"])
        self.assertEqual(st["notified"].get("u1"), "v9.9.9")

    def test_proactive_media_retries_on_ret_minus_2(self):
        # R-05: cmd_proactive_media honors _proactive_needs_tokenless_retry (ret == -2).
        ilink.save_contacts({"u1": {"context_token": "stale-ctx"}})
        img = os.path.join(DATA_DIR, "t.jpg")
        with open(img, "wb") as f:
            f.write(b"jpeg-bytes")
        calls = []

        def fake_api(_method, _path, body=None, **_kw):
            calls.append(body["msg"].get("context_token"))
            if len(calls) == 1:
                return {"code": 0, "ret": -2, "message_id": "m-bad", "errmsg": "prepare failed"}
            return {"code": 0, "message_id": "m-good"}

        fake_up = {
            "media": {"encrypt_query_param": "p", "aes_key": "eQ==", "encrypt_type": 1},
            "md5": "abc",
            "rawsize": 10,
            "cipher_size": 16,
        }
        buf = io.StringIO()
        with mock.patch.object(ilink, "_upload_media", return_value=fake_up), \
                mock.patch.object(ilink, "api", side_effect=fake_api), \
                contextlib.redirect_stdout(buf):
            rc = ilink.cmd_proactive_media("u1", img, 2, key="k-pm-1")
        self.assertEqual(rc, 0)
        self.assertIn("PROACTIVE_OK", buf.getvalue())
        self.assertEqual(calls, ["stale-ctx", None])

    def test_media_validation_failure_does_not_pollute_ledger(self):
        # R-06: missing/oversize media or NO_CONTEXT_TOKEN must not leave dangling ledger intents.
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc1 = ilink.cmd_send_media("u1", "ctx", "/no/such/file.png", 2, key="k-missing")
        self.assertEqual(rc1, 1)
        self.assertIn("MEDIA_READ_ERROR", buf.getvalue())
        self.assertEqual(ilink._load_send_ledger(), {})

        buf2 = io.StringIO()
        with contextlib.redirect_stdout(buf2):
            rc2 = ilink.cmd_proactive_media("u1", "/no/such/file.png", 2, key="k-noctx")
        self.assertEqual(rc2, 1)
        self.assertIn("NO_CONTEXT_TOKEN", buf2.getvalue())
        self.assertEqual(ilink._load_send_ledger(), {})

    def test_streaming_aes_file_roundtrip(self):
        # R-10: multi-chunk streaming AES-128-ECB encryption & decryption round-trip.
        key = os.urandom(16)
        raw = os.urandom(256 * 1024 + 37)  # spans 4+ chunks, non-block-aligned
        src = os.path.join(DATA_DIR, "plain.bin")
        enc = os.path.join(DATA_DIR, "cipher.bin")
        dec = os.path.join(DATA_DIR, "restored.bin")
        with open(src, "wb") as f:
            f.write(raw)
        raw_size, raw_md5, cipher_size = media._aes_ecb_encrypt_file(src, enc, key)
        self.assertEqual(raw_size, len(raw))
        self.assertEqual(cipher_size, os.path.getsize(enc))
        self.assertEqual(cipher_size % 16, 0)
        media._aes_ecb_decrypt_file(enc, dec, key)
        with open(dec, "rb") as f:
            self.assertEqual(f.read(), raw)


class KeepAlivePoolTest(unittest.TestCase):
    def test_reuses_single_tcp_connection_and_recovers_on_stale_drop(self):
        # R-11: consecutive requests on one thread reuse the same TCP socket.
        conn_addrs = []
        drop_next = {"flag": False}

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                if drop_next["flag"]:
                    drop_next["flag"] = False
                    self.close_connection = True
                    self.connection.close()
                    return
                conn_addrs.append(self.client_address)
                body = json.dumps({"ok": True, "n": len(conn_addrs)}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(body)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        pool = transport.KeepAlivePool(max_idle_secs=30.0)
        try:
            url = f"http://127.0.0.1:{port}/ilink/bot/getupdates"
            r1 = pool.request_json("POST", url, body={"a": 1})
            r2 = pool.request_json("POST", url, body={"a": 2})
            self.assertTrue(r1["ok"] and r2["ok"])
            self.assertEqual(len(conn_addrs), 2)
            # Both requests rode the exact same TCP connection (identical ephemeral port).
            self.assertEqual(conn_addrs[0], conn_addrs[1])

            # Server drops idle connection: non-send endpoint auto-reconnects once.
            drop_next["flag"] = True
            r3 = pool.request_json("POST", url, body={"a": 3}, allow_stale_retry=True)
            self.assertTrue(r3["ok"])
            self.assertNotEqual(conn_addrs[2], conn_addrs[0])
        finally:
            pool.close_thread_connections()
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
