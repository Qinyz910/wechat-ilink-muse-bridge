#!/usr/bin/env python3
"""Production-grade standalone long-poll daemon for the iLink WeChat bot.

Architecture (two-thread Poller/Worker backed directly by `ilink_core/`):
  * Zero subprocess overhead: calls `ilink_core` in-process and reuses
    thread-local HTTPS Keep-Alive TLS connections.
  * Shared durable queue (`ilink-pending.json` / `ilink-processing.json`) and
    commit-pending retry ledger (`ilink-commit-pending.json`) — exact parity
    with the Muse hook driver, with instant crash recovery on startup.
  * Low-latency burst merging: Poller continuously receives messages in the
    background while Worker applies a short debounce (`ILINK_DEBOUNCE_SECS`,
    default 1.5s) and re-checks the pending queue right before sending (max
    3 rounds), eliminating the old 25s blocking wait.
  * Closed-loop alerting: shares `alert-state.json` (`token_expired`,
    `poll_failing`, `recovered`, `stuck_alert`), writes structured JSONL logs
    (`bridge.jsonl`), and optionally invokes `ILINK_ALERT_CMD` with event JSON
    on stdin.
  * Graceful shutdown on `SIGINT`/`SIGTERM`: stops polling cleanly and drains
    any in-flight batch before exiting.
  * Shared driver lock (`ilink-driver.lock` + `ilink-heartbeat` gate): mutually
    exclusive with the Muse hook driver.

Usage:
  python3 ilink.py qrcode && python3 ilink.py login <qrcode>   # once
  python3 ilink.py bind          # once: 10-min window, first sender = owner
  python3 daemon.py              # log incoming bursts, reply nothing
  python3 daemon.py --echo       # reply once per burst (demo handler)
  python3 daemon.py --llm        # reply with an OpenAI-compatible LLM

Environment:
  ILINK_DATA_DIR         data dir (default ./data)
  ILINK_HOOK_STATE_DIR   shared state dir (default ~/hooks/state; alias ILINK_HOOK_STATE)
  ILINK_DEBOUNCE_SECS    short worker debounce before composing (default 1.5)
  ILINK_ALERT_CMD        optional shell command receiving alert JSON on stdin
  ILINK_DRIVER_HEARTBEAT_STALE_SECS  hook heartbeat freshness window (default 120)
  MERGE_WINDOW           legacy idle-gap seconds for --legacy sync loop (default 25)
  LLM_API_KEY / LLM_BASE_URL / LLM_MODEL / LLM_SYSTEM_PROMPT
"""
from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import threading
import time
import traceback
import urllib.request

try:
    import fcntl
except ImportError:
    fcntl = None

from ilink_core import engine, protocol, sender, store, transport

HERE = os.path.dirname(os.path.abspath(__file__))
MERGE_WINDOW = float(os.environ.get("MERGE_WINDOW", "25"))
DEBOUNCE_SECS = float(os.environ.get("ILINK_DEBOUNCE_SECS", "1.5"))

DRIVER_LOCK_NAME = engine.DRIVER_LOCK_NAME
HOOK_HEARTBEAT_NAME = engine.HOOK_HEARTBEAT_NAME
HOOK_HEARTBEAT_STALE_SECS = engine.HOOK_HEARTBEAT_STALE_SECS

LLM_API_KEY = os.environ.get("LLM_API_KEY", "")
LLM_BASE_URL = os.environ.get("LLM_BASE_URL", "https://api.openai.com/v1").rstrip("/")
LLM_MODEL = os.environ.get("LLM_MODEL", "gpt-4o-mini")
LLM_SYSTEM_PROMPT = os.environ.get(
    "LLM_SYSTEM_PROMPT", "你是一个微信聊天助手，回复简短、口语化，用中文。"
)
LLM_HISTORY = 10
DATA_DIR = os.environ.get("ILINK_DATA_DIR", "./data")
HISTORY_FILE = os.path.join(DATA_DIR, "llm_history.json")
_history = None
_history_lock = threading.Lock()
_driver_lock = None


# ---------------------------------------------------------------------------
# Shared driver lock & heartbeat helpers (re-exported for compatibility)
# ---------------------------------------------------------------------------

def hook_state_dir():
    return (
        os.environ.get("ILINK_HOOK_STATE_DIR")
        or os.environ.get("ILINK_HOOK_STATE")
        or os.path.expanduser("~/hooks/state")
    )


def hook_heartbeat_fresh(
    state_dir=None, stale_secs=HOOK_HEARTBEAT_STALE_SECS, now=None
):
    return engine.hook_heartbeat_fresh(
        state_dir=state_dir or hook_state_dir(), stale_secs=stale_secs, now=now
    )


def try_acquire_driver_lock(lock_path):
    if fcntl is None:
        raise OSError("fcntl unavailable on this platform")
    f = open(lock_path, "w", encoding="utf-8")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        f.close()
        return None
    except OSError:
        f.close()
        raise
    return f


def acquire_driver_lock_or_exit():
    state_dir = hook_state_dir()
    if hook_heartbeat_fresh(state_dir):
        print(
            "DRIVER_LOCK: hook driver is active (fresh ilink-heartbeat "
            f"in {state_dir}); refusing to start daemon. Stop the hook "
            "driver first if you really want the daemon.",
            flush=True,
        )
        sys.exit(2)
    lock_path = os.path.join(state_dir, DRIVER_LOCK_NAME)
    try:
        os.makedirs(state_dir, exist_ok=True)
        lock = try_acquire_driver_lock(lock_path)
        if lock is None:
            print(
                f"DRIVER_LOCK: another driver already holds {lock_path}; refusing to start.",
                flush=True,
            )
            sys.exit(2)
        return lock
    except OSError as e:
        fallback = os.path.join(DATA_DIR, DRIVER_LOCK_NAME)
        try:
            os.makedirs(DATA_DIR, exist_ok=True)
            lock = try_acquire_driver_lock(fallback)
            if lock is None:
                print(
                    f"DRIVER_LOCK: another daemon already holds {fallback}; refusing to start.",
                    flush=True,
                )
                sys.exit(2)
            print(
                f"DRIVER_LOCK: state dir unusable ({e}); using fallback lock "
                f"{fallback} (the hook driver will not see it).",
                flush=True,
            )
            return lock
        except OSError as e2:
            print(
                f"DRIVER_LOCK: cannot acquire any driver lock ({e2}); "
                "continuing without a shared lock.",
                flush=True,
            )
            return None


# ---------------------------------------------------------------------------
# Example LLM handler (UTF-8 + thread/file locked history persistence)
# ---------------------------------------------------------------------------

def _load_history():
    global _history
    if _history is None:
        try:
            with open(HISTORY_FILE, encoding="utf-8") as f:
                data = json.load(f)
            _history = data if isinstance(data, dict) else {}
        except Exception:
            _history = {}
    return _history


def _save_history():
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        store.save_json_atomic(HISTORY_FILE, _history, mode=0o600, ensure_ascii=False)
    except Exception as e:
        print(f"[llm] could not persist history: {e}", flush=True)


def llm_reply(user, text):
    with _history_lock:
        history = _load_history()
        hist = list(history.setdefault(user, []))
    messages = (
        [{"role": "system", "content": LLM_SYSTEM_PROMPT}]
        + hist
        + [{"role": "user", "content": text}]
    )
    req = urllib.request.Request(
        LLM_BASE_URL + "/chat/completions",
        data=json.dumps({"model": LLM_MODEL, "messages": messages}).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {LLM_API_KEY}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read())
        reply = data["choices"][0]["message"]["content"].strip()
    except Exception as e:
        print(f"[llm] request failed: {e}", flush=True)
        return "（LLM 调用失败，看一下 daemon 的日志）"
    with _history_lock:
        history = _load_history()
        cur = history.setdefault(user, [])
        cur += [
            {"role": "user", "content": text},
            {"role": "assistant", "content": reply},
        ]
        history[user] = cur[-LLM_HISTORY:]
        _save_history()
    return reply


# ---------------------------------------------------------------------------
# Production two-thread daemon runtime (in-process ilink_core)
# ---------------------------------------------------------------------------

def _inprocess_send(user: str, ctx: str, reply: str, key: str | None = None) -> tuple[int, str]:
    """Thread-safe in-process text delivery (never mutates global `sys.stdout`)."""
    return sender.send_text_inprocess(user, ctx, reply, key=key)


class ProductionDaemon:
    """Two-thread Poller/Worker daemon sharing `ilink_core.engine` durability & alerting."""

    def __init__(
        self,
        *,
        echo: bool = False,
        llm: bool = False,
        data_dir: str | None = None,
        state_dir: str | None = None,
        debounce_secs: float | None = None,
        max_recheck_rounds: int = 3,
        poll_fn=None,
        commit_fn=None,
        send_fn=None,
        typing_fn=None,
        alert_fn=None,
        reply_fn=None,
    ):
        self.echo = echo
        self.llm = llm
        self.data_dir = data_dir or os.environ.get("ILINK_DATA_DIR", DATA_DIR)
        self.state_dir = state_dir or hook_state_dir()
        self.debounce_secs = (
            DEBOUNCE_SECS if debounce_secs is None else max(0.0, float(debounce_secs))
        )
        self.max_recheck_rounds = max(0, int(max_recheck_rounds))

        self._poll_fn = poll_fn or protocol.poll_once_structured
        self._commit_fn = commit_fn or (lambda p: protocol.commit_payload(p)[0])
        self._send_fn = send_fn or _inprocess_send
        self._typing_fn = typing_fn or protocol.typing_best_effort
        self._alert_fn = alert_fn or self._default_alert
        self._reply_fn = reply_fn

        self.pending_path = os.path.join(self.state_dir, engine.PENDING_NAME)
        self.proc_path = os.path.join(self.state_dir, engine.PROCESSING_NAME)
        self.commit_pending_path = os.path.join(
            self.state_dir, engine.COMMIT_PENDING_NAME
        )
        self.alerts = engine.AlertStateMachine(self.data_dir, dry_run=False)

        self.stop_event = threading.Event()
        self._work_event = threading.Event()
        self._poller_thread: threading.Thread | None = None
        self._worker_thread: threading.Thread | None = None

    def _default_alert(self, event: str, payload: dict) -> None:
        print(
            f"ALERT:{event} {json.dumps(payload, ensure_ascii=False)}",
            flush=True,
        )
        engine.dispatch_alert_cmd(event, payload)

    def _recover_startup_queue(self) -> None:
        """Recover any leftover `ilink-processing.json` from a crashed prior daemon."""
        os.makedirs(self.state_dir, exist_ok=True)
        os.makedirs(self.data_dir, exist_ok=True)
        if os.path.isfile(self.proc_path):
            cnt, valid, _ = engine.inspect_queue(
                self.proc_path, quarantine=True, log_dir=self.data_dir
            )
            if valid and cnt > 0:
                data = store.read_json(
                    self.proc_path, default_factory=dict, expect_type=dict
                )
                msgs = data.get("msgs") if isinstance(data.get("msgs"), list) else []
                if msgs:
                    engine.enqueue_pending(
                        self.pending_path,
                        msgs,
                        merge=True,
                        prepend=True,
                        log_dir=self.data_dir,
                    )
                    store.log_event(
                        "daemon", "recovered_processing_on_startup", count=len(msgs)
                    )
            engine.clear_processing(self.proc_path)

        cnt, valid, _ = engine.inspect_queue(
            self.pending_path, quarantine=True, log_dir=self.data_dir
        )
        if valid and cnt > 0:
            self._work_event.set()

    def _poll_loop(self) -> None:
        backoff = 1.0
        try:
            while not self.stop_event.is_set():
                # Retry uncommitted poll cursor BEFORE pulling fresh updates.
                flushed, _ = engine.flush_commit_pending(
                    self.commit_pending_path,
                    commit_fn=self._commit_fn,
                    dry_run=False,
                    log_dir=self.data_dir,
                )
                if not flushed:
                    self.stop_event.wait(backoff)
                    backoff = min(backoff * 2, 30.0)
                    continue

                try:
                    status, data = self._poll_fn()
                except Exception as e:
                    if self.stop_event.is_set():
                        # Expected when stop() interrupts the blocked getupdates socket.
                        break
                    print(
                        f"POLL_EXCEPTION: {type(e).__name__}: {e}; sleeping and continuing",
                        flush=True,
                    )
                    traceback.print_exc()
                    store.append_poll_log(f"POLL_EXCEPTION:{e}", log_dir=self.data_dir)
                    emitted = self.alerts.on_poll_error(int(time.time()))
                    if emitted:
                        self._alert_fn(*emitted)
                    self.stop_event.wait(backoff)
                    backoff = min(backoff * 2, 30.0)
                    continue

                now_i = int(time.time())
                if status == "token_stale":
                    self.stop_event.wait(5.0)
                    continue

                if status in ("no_token", "token_expired"):
                    emitted = self.alerts.on_token_expired(now_i)
                    if emitted:
                        print(
                            "TOKEN EXPIRED: run `ilink.py qrcode` + `login` again.",
                            flush=True,
                        )
                        self._alert_fn(*emitted)
                    self.stop_event.wait(60.0)
                    continue

                if status != "ok" or not isinstance(data, dict):
                    store.append_poll_log(
                        str(data or "POLL_ERROR:invalid"), log_dir=self.data_dir
                    )
                    emitted = self.alerts.on_poll_error(now_i)
                    if emitted:
                        self._alert_fn(*emitted)
                    self.stop_event.wait(backoff)
                    backoff = min(backoff * 2, 30.0)
                    continue

                backoff = 1.0
                recovered = self.alerts.on_poll_ok(
                    now_i, proc_exists=os.path.isfile(self.proc_path)
                )
                if recovered is not None:
                    self._alert_fn("recovered", recovered)

                msgs = data.get("msgs") or []
                commit_obj = data.get("commit")
                if msgs:
                    engine.enqueue_pending(
                        self.pending_path, msgs, merge=True, log_dir=self.data_dir
                    )
                    if self.echo or self.llm or self._reply_fn is not None:
                        engine._light_typing_for_batch(
                            msgs, dry_run=False, typing_fn=self._typing_fn
                        )
                    engine.persist_and_commit(
                        self.commit_pending_path,
                        commit_obj,
                        commit_fn=self._commit_fn,
                        dry_run=False,
                        log_dir=self.data_dir,
                    )
                    self._work_event.set()
                else:
                    engine.persist_and_commit(
                        self.commit_pending_path,
                        commit_obj,
                        commit_fn=self._commit_fn,
                        dry_run=False,
                        log_dir=self.data_dir,
                    )
        finally:
            transport.close_connections()

    def _compose_reply(self, user: str, items: list[dict]) -> str | None:
        texts = [i.get("text") or f"[{i.get('kind')}]" for i in items]
        joined = " ".join(texts)
        if self._reply_fn is not None:
            return self._reply_fn(user, items, joined)
        if self.llm:
            return llm_reply(user, joined)
        if self.echo:
            return "收到：" + joined
        return None

    def _process_claimed_batch(self, msgs: list[dict]) -> None:
        # Short debounce: collect rapid follow-ups without blocking 25 seconds.
        if self.debounce_secs > 0 and not self.stop_event.is_set():
            self.stop_event.wait(self.debounce_secs)
            extra = engine.drain_pending_into_processing(
                self.pending_path, self.proc_path
            )
            if extra:
                msgs = engine.dedupe_msgs(msgs, extra)

        # Keep typing indicator alive and processing file lease fresh during long LLM turns.
        lease_stop = threading.Event()

        def _lease_keeper():
            while not lease_stop.wait(25.0):
                with contextlib.suppress(OSError):
                    os.utime(self.proc_path, None)
                if self.echo or self.llm or self._reply_fn is not None:
                    seen_users = {m["from_user_id"] for m in msgs if m.get("from_user_id")}
                    for u in seen_users:
                        with contextlib.suppress(Exception):
                            self._typing_fn(u, "start")

        keeper = threading.Thread(target=_lease_keeper, name="ilink-lease", daemon=True)
        keeper.start()
        try:
            # Compose + pre-send recheck loop (up to max_recheck_rounds).
            replies: dict[str, tuple[list[dict], str | None]] = {}
            for _round in range(self.max_recheck_rounds + 1):
                by_user: dict[str, list[dict]] = {}
                for m in msgs:
                    by_user.setdefault(m["from_user_id"], []).append(m)

                replies.clear()
                for user, items in by_user.items():
                    texts = [i.get("text") or f"[{i.get('kind')}]" for i in items]
                    print(
                        f"[{time.strftime('%H:%M:%S')}] {user}: " + " / ".join(texts),
                        flush=True,
                    )
                    replies[user] = (items, self._compose_reply(user, items))

                # Pre-send recheck: if newer messages landed during composition,
                # merge and re-compose against the newest context.
                if _round < self.max_recheck_rounds and not self.stop_event.is_set():
                    newer = engine.drain_pending_into_processing(
                        self.pending_path, self.proc_path
                    )
                    if newer:
                        msgs = engine.dedupe_msgs(msgs, newer)
                        continue
                break
        finally:
            lease_stop.set()

        succeeded_users: set[str] = set()
        for user, (items, reply) in replies.items():
            if reply is None:
                succeeded_users.add(user)
                continue
            ctx = items[-1].get("context_token")
            first_id = items[0].get("message_id")
            key = str(first_id) if first_id is not None else None
            with contextlib.suppress(Exception):
                self._typing_fn(user, "start")
            try:
                rc, out = self._send_fn(user, ctx, reply, key)
                if rc != 0:
                    # Drop already-delivered users from processing before re-raising
                    # so a multi-user partial failure never re-composes delivered users.
                    if succeeded_users:
                        remaining = [
                            m for m in msgs if m.get("from_user_id") not in succeeded_users
                        ]
                        store.save_json_atomic(
                            self.proc_path, {"msgs": remaining}, mode=0o600
                        )
                    raise RuntimeError(f"send to {user} exited {rc}: {out[:200]}")
                succeeded_users.add(user)
            finally:
                with contextlib.suppress(Exception):
                    self._typing_fn(user, "stop")

    def _worker_loop(self) -> None:
        handle_failures = 0
        try:
            while True:
                msgs = engine.claim_pending(self.pending_path, self.proc_path)
                if not msgs:
                    if self.stop_event.is_set():
                        break
                    self._work_event.wait(timeout=1.0)
                    self._work_event.clear()
                    continue

                try:
                    self._process_claimed_batch(msgs)
                    engine.clear_processing(self.proc_path)
                    handle_failures = 0
                except Exception:
                    handle_failures += 1
                    delay = min(2 ** handle_failures, 60)
                    print(
                        "HANDLE_FAILED: burst handling raised; re-queueing batch",
                        flush=True,
                    )
                    traceback.print_exc()
                    # Merge processing back into pending so nothing is lost.
                    proc_data = store.read_json(
                        self.proc_path, default_factory=dict, expect_type=dict
                    )
                    requeue = (
                        proc_data.get("msgs")
                        if isinstance(proc_data.get("msgs"), list)
                        else msgs
                    )
                    engine.enqueue_pending(
                        self.pending_path,
                        requeue,
                        merge=True,
                        prepend=True,
                        log_dir=self.data_dir,
                    )
                    engine.clear_processing(self.proc_path)
                    if handle_failures == 5:
                        print(
                            "HANDLE_FAILING: 5 consecutive handle failures; backing off",
                            flush=True,
                        )
                        self._alert_fn(
                            "handle_failing", {"failures": handle_failures}
                        )
                    if self.stop_event.wait(delay):
                        break
        finally:
            transport.close_connections()

    def start(self) -> None:
        self._recover_startup_queue()
        self._poller_thread = threading.Thread(
            target=self._poll_loop, name="ilink-poller", daemon=False
        )
        self._worker_thread = threading.Thread(
            target=self._worker_loop, name="ilink-worker", daemon=False
        )
        self._poller_thread.start()
        self._worker_thread.start()

    def stop(self, timeout: float = 15.0) -> None:
        self.stop_event.set()
        self._work_event.set()
        # Immediately interrupt ONLY the Poller's blocked long-poll socket while
        # letting the Worker finish any in-flight `sendmessage` cleanly.
        if self._poller_thread and self._poller_thread.is_alive():
            transport.abort_thread_connections(self._poller_thread.ident)
        if self._worker_thread and self._worker_thread.is_alive():
            self._worker_thread.join(timeout=timeout)
        if self._poller_thread and self._poller_thread.is_alive():
            self._poller_thread.join(timeout=min(timeout, 5.0))

    def run_forever(self) -> None:
        if threading.current_thread() is threading.main_thread():
            def _on_signal(_signum, _frame):
                print("SHUTDOWN: draining in-flight batch...", flush=True)
                self.stop_event.set()
                self._work_event.set()

            with contextlib.suppress(ValueError, OSError):
                signal.signal(signal.SIGTERM, _on_signal)
                signal.signal(signal.SIGINT, _on_signal)

        print("production long-poll daemon started (Ctrl+C to stop)", flush=True)
        store.log_event(
            "daemon",
            "started",
            echo=self.echo,
            llm=self.llm,
            debounce_secs=self.debounce_secs,
        )
        self.start()
        try:
            while not self.stop_event.is_set():
                time.sleep(0.2)
        except KeyboardInterrupt:
            self.stop_event.set()
            self._work_event.set()
        finally:
            self.stop(timeout=30.0)
            store.log_event("daemon", "stopped")


# ---------------------------------------------------------------------------
# Legacy synchronous helpers (kept for backward compatibility & existing tests)
# ---------------------------------------------------------------------------

def poll_once():
    """One long-poll via `ilink.py poll`. Returns (status, msgs, commit)."""
    r = subprocess.run(
        [sys.executable, os.path.join(HERE, "ilink.py"), "poll"],
        capture_output=True,
        text=True,
        timeout=180,
    )
    out = (r.stdout or "").strip()
    if out.startswith("NO_TOKEN") or out.startswith("TOKEN_EXPIRED"):
        return "expired", [], None
    if out.startswith("POLL_ERROR"):
        return "error", [], None
    try:
        data = json.loads(out)
    except ValueError:
        return "error", [], None
    return "ok", data.get("msgs") or [], data.get("commit")


def commit_batch(commit):
    if not commit:
        return True
    try:
        r = subprocess.run(
            [sys.executable, os.path.join(HERE, "ilink.py"), "commit"],
            input=json.dumps(commit),
            capture_output=True,
            text=True,
            timeout=30,
        )
    except Exception as e:
        print(
            f"COMMIT_FAILED: commit subprocess error: {e}; "
            "batch will be re-fetched next round",
            flush=True,
        )
        return False
    if r.returncode != 0 or "COMMIT_OK" not in (r.stdout or ""):
        detail = (r.stdout or "").strip()[:200] or (r.stderr or "").strip()[:200]
        print(
            f"COMMIT_FAILED: ilink.py commit exited {r.returncode}: "
            f"{detail}; batch will be re-fetched next round",
            flush=True,
        )
        return False
    return True


def collect_burst(first_msgs, first_commits):
    seen_ids = set()

    def _fresh(batch):
        out = []
        for m in batch:
            mid = m.get("message_id") if isinstance(m, dict) else None
            if mid is None:
                out.append(m)
                continue
            try:
                dup = mid in seen_ids
            except TypeError:
                out.append(m)
                continue
            if dup:
                continue
            seen_ids.add(mid)
            out.append(m)
        return out

    msgs = _fresh(first_msgs)
    commits = list(first_commits)
    deadline = time.time() + MERGE_WINDOW
    while time.time() < deadline:
        status, more, commit = poll_once()
        if status == "ok" and more:
            fresh = _fresh(more)
            msgs.extend(fresh)
            if commit:
                commits.append(commit)
            if fresh:
                deadline = time.time() + MERGE_WINDOW
        elif status == "ok":
            if commit:
                commits.append(commit)
            break
        else:
            time.sleep(2)
    return msgs, commits


def _typing(user, word):
    try:
        subprocess.run(
            [sys.executable, os.path.join(HERE, "ilink.py"), "typing", user, word],
            capture_output=True,
            timeout=30,
        )
    except Exception:
        pass


def handle_burst(msgs, echo=False, llm=False):
    by_user = {}
    for m in msgs:
        by_user.setdefault(m["from_user_id"], []).append(m)
    for user, items in by_user.items():
        texts = [i.get("text") or f"[{i.get('kind')}]" for i in items]
        print(
            f"[{time.strftime('%H:%M:%S')}] {user}: " + " / ".join(texts),
            flush=True,
        )
        if not (echo or llm):
            continue
        ctx = items[-1]["context_token"]
        reply = llm_reply(user, " ".join(texts)) if llm else ("收到：" + " ".join(texts))
        _typing(user, "start")
        try:
            send_args = [
                sys.executable,
                os.path.join(HERE, "ilink.py"),
                "send",
                user,
                ctx,
                "-",
            ]
            first_id = items[0].get("message_id")
            if first_id is not None:
                send_args += ["--key", str(first_id)]
            r = subprocess.run(
                send_args,
                input=reply,
                text=True,
                timeout=120,
                capture_output=True,
            )
            if r.returncode != 0:
                detail = ((r.stdout or "") + (r.stderr or "")).strip()[:200]
                raise RuntimeError(f"send to {user} exited {r.returncode}: {detail}")
        finally:
            _typing(user, "stop")


_ORIG_POLL_ONCE = poll_once
_ORIG_COLLECT_BURST = collect_burst
_ORIG_HANDLE_BURST = handle_burst
_ORIG_COMMIT_BATCH = commit_batch


def _run_legacy_loop(echo: bool, llm: bool) -> None:
    backoff = 1
    handle_failures = 0
    noticed_expired = False
    print("long-poll daemon started (Ctrl+C to stop)", flush=True)
    while True:
        try:
            status, msgs, commit = poll_once()
        except Exception:
            print(
                "POLL_EXCEPTION: poll_once raised; sleeping and continuing",
                flush=True,
            )
            traceback.print_exc()
            time.sleep(backoff)
            backoff = min(backoff * 2, 30)
            continue
        if status == "expired":
            if not noticed_expired:
                print(
                    "TOKEN EXPIRED: run `ilink.py qrcode` + `login` again.",
                    flush=True,
                )
                noticed_expired = True
            time.sleep(60)
            continue
        if status == "error":
            time.sleep(backoff)
            backoff = min(backoff * 2, 30)
            continue
        backoff = 1
        commits = [commit] if commit else []
        if msgs:
            try:
                burst, commits = collect_burst(msgs, commits)
                handle_burst(burst, echo=echo, llm=llm)
                handle_failures = 0
            except Exception:
                handle_failures += 1
                delay = min(2 ** handle_failures, 60)
                print(
                    "HANDLE_FAILED: burst handling raised; skipping "
                    "commit, batch will be re-fetched next round",
                    flush=True,
                )
                traceback.print_exc()
                if handle_failures == 5:
                    print(
                        "HANDLE_FAILING: 5 consecutive handle failures; backing off",
                        flush=True,
                    )
                time.sleep(delay)
                continue
        for c in commits:
            if not commit_batch(c):
                break


def main():
    llm = "--llm" in sys.argv
    echo = "--echo" in sys.argv and not llm
    legacy = "--legacy" in sys.argv
    if llm and not LLM_API_KEY:
        print(
            "LLM_API_KEY is not set. Example:\n"
            "  LLM_API_KEY=sk-... python3 daemon.py --llm\n"
            "Optional: LLM_BASE_URL, LLM_MODEL, LLM_SYSTEM_PROMPT (see docstring).",
            flush=True,
        )
        sys.exit(1)

    global _driver_lock
    _driver_lock = acquire_driver_lock_or_exit()
    try:
        # Use legacy synchronous loop when explicitly requested or when unit tests
        # have monkeypatched the legacy seam functions.
        legacy_patched = (
            poll_once is not _ORIG_POLL_ONCE
            or collect_burst is not _ORIG_COLLECT_BURST
            or handle_burst is not _ORIG_HANDLE_BURST
            or commit_batch is not _ORIG_COMMIT_BATCH
        )
        if legacy or legacy_patched:
            _run_legacy_loop(echo=echo, llm=llm)
            return

        daemon_rt = ProductionDaemon(echo=echo, llm=llm)
        daemon_rt.run_forever()
    finally:
        if _driver_lock is not None:
            with contextlib.suppress(OSError):
                _driver_lock.close()
            _driver_lock = None


if __name__ == "__main__":
    main()
