"""Shared reliable orchestration engine for both Muse hook and standalone daemon.py.

Consolidates:
  * Shared driver lock (`ilink-driver.lock`) & single-instance hook lock (`ilink-watch.lock`)
  * Durable on-disk queue (`ilink-pending.json` / `ilink-processing.json`) strictly
    preserving the AGENTS.md worker file contract
  * Commit-pending retry ledger (`ilink-commit-pending.json`)
  * Closed-loop alert state machine (`alert-state.json`) + optional `ILINK_ALERT_CMD`
  * Single-process `hook-tick` (eliminating 3-4 Python + 15 jq forks per hook round)
  * Low-latency `warm-wait` (default 1.0s check + 10s heartbeat refresh)

Fixes:
  * R-07: instant typing now checks full `owner_ids` allowlist, not just primary `owner_id`.
  * R-11: single Python invocation per hook tick with Keep-Alive TLS reuse.
  * R-12: `warm-wait` latency reduced ~5x while halving disk writes.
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

from .config import bridge_dir, get_fcntl, get_time, hook, hook_state_dir
from .protocol import (
    commit_payload,
    load_owner_ids,
    poll_once_structured,
    typing_best_effort,
)
from .store import (
    append_poll_log,
    file_lock,
    lock_path_for,
    log_event,
    read_json,
    save_json_atomic,
)

DRIVER_LOCK_NAME = "ilink-driver.lock"
WATCH_LOCK_NAME = "ilink-watch.lock"
HOOK_HEARTBEAT_NAME = "ilink-heartbeat"
PENDING_NAME = "ilink-pending.json"
PROCESSING_NAME = "ilink-processing.json"
WARM_NAME = "ilink-warm.json"
COMMIT_PENDING_NAME = "ilink-commit-pending.json"
ALERT_STATE_NAME = "alert-state.json"

HOOK_HEARTBEAT_STALE_SECS = float(
    os.environ.get("ILINK_DRIVER_HEARTBEAT_STALE_SECS", "120")
)


# ---------------------------------------------------------------------------
# Shared Driver Lock & Heartbeat Gate
# ---------------------------------------------------------------------------

def hook_heartbeat_fresh(
    state_dir: str | None = None,
    stale_secs: float | None = None,
    now: float | None = None,
) -> bool:
    """True iff the hook driver touched `ilink-heartbeat` within `stale_secs`."""
    if state_dir is None:
        state_dir = hook_state_dir()
    if stale_secs is None:
        stale_secs = float(
            os.environ.get("ILINK_DRIVER_HEARTBEAT_STALE_SECS", str(HOOK_HEARTBEAT_STALE_SECS))
        )
    try:
        mtime = os.path.getmtime(os.path.join(state_dir, HOOK_HEARTBEAT_NAME))
    except OSError:
        return False
    if now is None:
        now = time.time()
    return (now - mtime) <= stale_secs


def try_acquire_nb_lock(lock_path: str):
    """Non-blocking exclusive flock. Returns open file object, None if busy, raises OSError."""
    fcntl_mod = get_fcntl()
    if fcntl_mod is None:
        raise OSError("fcntl unavailable on this platform")
    f = open(lock_path, "w", encoding="utf-8")
    try:
        fcntl_mod.flock(f, fcntl_mod.LOCK_EX | fcntl_mod.LOCK_NB)
    except BlockingIOError:
        f.close()
        return None
    except OSError:
        f.close()
        raise
    return f


def touch_file(path: str) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "a", encoding="utf-8"):
        pass
    os.utime(path, None)


# ---------------------------------------------------------------------------
# Durable Queue (AGENTS.md file contract: {"msgs": [...]})
# ---------------------------------------------------------------------------

def _quarantine_file(path: str, *, log_dir: str, tag: str) -> str | None:
    epoch = int(time.time())
    iso = f"{path}.corrupt-{epoch}-{os.getpid()}"
    idx = 0
    while os.path.exists(iso):
        idx += 1
        iso = f"{path}.corrupt-{epoch}-{os.getpid()}-{idx}"
    try:
        os.replace(path, iso)
        append_poll_log(f"{tag}: {path} unparseable, quarantined as {iso}", log_dir=log_dir)
        log_event("queue", tag.lower(), level="warning", path=path, quarantined=iso)
        return iso
    except OSError:
        return None


def inspect_queue(
    path: str,
    *,
    quarantine: bool = True,
    log_dir: str | None = None,
) -> tuple[int, bool, str | None]:
    """Inspect a queue file (`{"msgs": [...]}`).

    Returns `(count, valid_file_exists, quarantined_path_or_None)`.
    """
    try:
        if not os.path.exists(path) or os.path.getsize(path) == 0:
            return 0, False, None
    except OSError:
        return 0, False, None

    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        iso = (
            _quarantine_file(path, log_dir=log_dir or bridge_dir(), tag="PENDING_CORRUPT")
            if quarantine
            else None
        )
        return 0, False, iso

    if not isinstance(data, dict) or not isinstance(data.get("msgs"), list):
        iso = (
            _quarantine_file(path, log_dir=log_dir or bridge_dir(), tag="PENDING_CORRUPT")
            if quarantine
            else None
        )
        return 0, False, iso

    return len(data["msgs"]), True, None


def dedupe_msgs(existing: list[dict], incoming: list[dict]) -> list[dict]:
    """Merge two message lists, deduping by `message_id` while keeping id-less entries."""
    seen: set = set()
    out: list[dict] = []
    for m in list(existing) + list(incoming):
        mid = m.get("message_id") if isinstance(m, dict) else None
        if mid is None:
            out.append(m)
            continue
        try:
            if mid in seen:
                continue
            seen.add(mid)
        except TypeError:
            pass
        out.append(m)
    return out


def enqueue_pending(
    pending_path: str,
    msgs: list[dict],
    *,
    merge: bool = True,
    prepend: bool = False,
    log_dir: str | None = None,
) -> int:
    """Atomically write (or merge into) `ilink-pending.json`. Returns total queued count.

    When `prepend=True` (used by crash recovery and failure re-queueing), `msgs`
    are placed BEFORE any newer messages already sitting in `pending_path` so
    strict chronological order and latest `context_token` semantics hold.
    """
    with file_lock(lock_path_for(pending_path), fail_closed=False):
        existing: list[dict] = []
        if merge:
            cnt, valid, _ = inspect_queue(pending_path, quarantine=True, log_dir=log_dir)
            if valid and cnt > 0:
                data = read_json(pending_path, default_factory=dict, expect_type=dict)
                if isinstance(data.get("msgs"), list):
                    existing = data["msgs"]
        if existing:
            merged = dedupe_msgs(msgs, existing) if prepend else dedupe_msgs(existing, msgs)
        else:
            merged = dedupe_msgs([], msgs)
        save_json_atomic(pending_path, {"msgs": merged}, mode=0o600, fsync=True)
        return len(merged)


def claim_pending(pending_path: str, proc_path: str) -> list[dict] | None:
    """Atomically claim `ilink-pending.json` -> `ilink-processing.json` and touch it."""
    with file_lock(lock_path_for(pending_path), fail_closed=False):
        cnt, valid, _ = inspect_queue(pending_path, quarantine=True)
        if not valid or cnt == 0:
            return None
        os.replace(pending_path, proc_path)
        with contextlib.suppress(OSError):
            os.utime(proc_path, None)
        data = read_json(proc_path, default_factory=dict, expect_type=dict)
        msgs = data.get("msgs")
        return list(msgs) if isinstance(msgs, list) and msgs else None


def drain_pending_into_processing(pending_path: str, proc_path: str) -> list[dict]:
    """Pre-send recheck: atomically drain newer pending msgs into processing file."""
    with file_lock(lock_path_for(pending_path), fail_closed=False):
        cnt, valid, _ = inspect_queue(pending_path, quarantine=True)
        if not valid or cnt == 0:
            return []
        pend_data = read_json(pending_path, default_factory=dict, expect_type=dict)
        newer = pend_data.get("msgs") if isinstance(pend_data.get("msgs"), list) else []
        if not newer:
            return []
        proc_data = read_json(proc_path, default_factory=dict, expect_type=dict)
        cur = proc_data.get("msgs") if isinstance(proc_data.get("msgs"), list) else []
        before_len = len(cur)
        merged = dedupe_msgs(cur, newer)
        save_json_atomic(proc_path, {"msgs": merged}, mode=0o600)
        with contextlib.suppress(OSError):
            os.remove(pending_path)
        return merged[before_len:]


def clear_processing(proc_path: str) -> None:
    with contextlib.suppress(OSError):
        os.remove(proc_path)


def recycle_stale_processing(
    pending_path: str,
    proc_path: str,
    *,
    max_age_secs: int = 600,
    now: float | None = None,
    use_mtime: bool = False,
    log_dir: str | None = None,
) -> bool:
    """Recycle stale `ilink-processing.json` -> `ilink-pending.json` iff pending is empty."""
    with file_lock(lock_path_for(pending_path), fail_closed=False):
        cnt, _, _ = inspect_queue(pending_path, quarantine=True, log_dir=log_dir)
        if cnt > 0 or not os.path.isfile(proc_path):
            return False
        try:
            st = os.stat(proc_path)
        except OSError:
            return False
        ts = st.st_mtime if use_mtime else st.st_ctime
        now_val = time.time() if now is None else now
        if (now_val - ts) <= max_age_secs:
            return False
        os.replace(proc_path, pending_path)
        log_event("queue", "recycled_stale_processing", age_secs=int(now_val - ts))
        return True


# ---------------------------------------------------------------------------
# Commit-pending ledger
# ---------------------------------------------------------------------------

def flush_commit_pending(
    commit_pending_path: str,
    *,
    commit_fn=None,
    dry_run: bool = False,
    log_dir: str | None = None,
) -> tuple[bool, list[str]]:
    """Retry any uncommitted poll payload before issuing a new poll."""
    logs: list[str] = []
    if not os.path.isfile(commit_pending_path) or dry_run:
        return True, logs

    try:
        with open(commit_pending_path, encoding="utf-8") as f:
            payload = json.load(f)
        if not isinstance(payload, dict):
            raise ValueError("not an object")
    except Exception:
        iso = _quarantine_file(
            commit_pending_path,
            log_dir=log_dir or bridge_dir(),
            tag="COMMIT_PENDING_CORRUPT",
        )
        if iso:
            logs.append(f"COMMIT_PENDING_CORRUPT: quarantined {commit_pending_path} as {iso}")
        else:
            with contextlib.suppress(OSError):
                os.remove(commit_pending_path)
        return True, logs

    fn = commit_fn or (lambda p: commit_payload(p)[0])
    try:
        ok = bool(fn(payload))
    except Exception:
        ok = False
    if ok:
        with contextlib.suppress(OSError):
            os.remove(commit_pending_path)
        logs.append("retried pending commit OK")
        return True, logs

    append_poll_log(
        f"COMMIT_RETRY_FAILED: {commit_pending_path} still uncommitted, poll skipped this round",
        log_dir=log_dir,
    )
    logs.append("commit retry failed, poll skipped this round")
    return False, logs


def persist_and_commit(
    commit_pending_path: str,
    commit_obj: dict | None,
    *,
    commit_fn=None,
    dry_run: bool = False,
    log_dir: str | None = None,
) -> bool:
    """Persist commit block before submitting; clear on success, keep for retry on failure."""
    if dry_run or not commit_obj:
        return True
    save_json_atomic(commit_pending_path, commit_obj, mode=0o600, fsync=True)
    fn = commit_fn or (lambda p: commit_payload(p)[0])
    try:
        ok = bool(fn(commit_obj))
    except Exception:
        ok = False
    if ok:
        with contextlib.suppress(OSError):
            os.remove(commit_pending_path)
        return True
    append_poll_log(
        f"COMMIT_FAILED: payload kept in {commit_pending_path}, retried next round",
        log_dir=log_dir,
    )
    log_event("poll", "commit_failed", level="warning", ledger=commit_pending_path)
    return False


# ---------------------------------------------------------------------------
# Alert State Machine (alert-state.json under flock)
# ---------------------------------------------------------------------------

class AlertStateMachine:
    """Closed-loop alerting shared by Muse hook and standalone daemon.py.

    Every state transition executes atomically inside a single `file_lock`
    read-modify-write cycle, preventing check-then-act races and cutting disk
    I/O by 3-4x.
    """

    def __init__(self, data_dir: str | None = None, *, dry_run: bool = False):
        self.data_dir = data_dir or bridge_dir()
        self.dry_run = dry_run
        self.path = os.path.join(self.data_dir, ALERT_STATE_NAME)
        self.rescan_path = os.path.join(self.data_dir, "rescan_notified")

    def _read(self) -> dict:
        return read_json(self.path, default_factory=dict, expect_type=dict)

    @staticmethod
    def _int_field(state: dict, key: str) -> int:
        try:
            return int(state.get(key, 0))
        except (TypeError, ValueError):
            return 0

    def _write_locked(self, state: dict) -> None:
        if not self.dry_run:
            save_json_atomic(self.path, state, mode=0o600)

    def get(self, key: str) -> int:
        return self._int_field(self._read(), key)

    def update(self, **kwargs: int) -> None:
        if self.dry_run:
            return
        with file_lock(lock_path_for(self.path), fail_closed=False):
            state = self._read()
            for k, v in kwargs.items():
                state[k] = int(v)
            self._write_locked(state)

    def on_token_expired(self, now: int) -> tuple[str, dict] | None:
        """Return `(event, payload)` to emit, or None if throttled."""
        with file_lock(lock_path_for(self.path), fail_closed=False):
            state = self._read()
            exp_since = self._int_field(state, "exp_since")
            exp_last = self._int_field(state, "exp_last")
            if exp_since == 0:
                state["exp_since"] = int(now)
                state["exp_last"] = int(now)
                self._write_locked(state)
                if not self.dry_run:
                    touch_file(self.rescan_path)
                log_event("alert", "token_expired", level="error", repeat=False)
                return ("token_expired", {})
            if (now - exp_last) >= 3600:
                state["exp_last"] = int(now)
                self._write_locked(state)
                hours = (now - exp_since) // 3600
                log_event("alert", "token_expired", level="error", repeat=True, hours=hours)
                return ("token_expired", {"repeat": True, "hours": hours})
            return None

    def on_poll_error(self, now: int) -> tuple[str, dict] | None:
        with file_lock(lock_path_for(self.path), fail_closed=False):
            state = self._read()
            changed = False
            err_since = self._int_field(state, "err_since")
            if err_since == 0:
                err_since = int(now)
                state["err_since"] = err_since
                changed = True
            err_last = self._int_field(state, "err_last")
            err_dur = now - err_since
            if err_dur >= 600 and (err_last == 0 or (now - err_last) >= 3600):
                state["err_last"] = int(now)
                self._write_locked(state)
                mins = err_dur // 60
                log_event("alert", "poll_failing", level="error", minutes=mins)
                return ("poll_failing", {"minutes": mins})
            if changed:
                self._write_locked(state)
            return None

    def on_poll_ok(self, now: int, *, proc_exists: bool) -> dict | None:
        """Clear resolved fault states; return recovery payload iff previously alerted."""
        with file_lock(lock_path_for(self.path), fail_closed=False):
            state = self._read()
            changed = False
            if not proc_exists and self._int_field(state, "stuck_since") > 0:
                state["stuck_since"] = 0
                state["stuck_last"] = 0
                changed = True

            exp_since = self._int_field(state, "exp_since")
            err_since = self._int_field(state, "err_since")
            if exp_since > 0:
                recovered = {"kind": "token", "minutes": (now - exp_since) // 60}
                state["exp_since"] = 0
                state["exp_last"] = 0
                self._write_locked(state)
                if not self.dry_run:
                    with contextlib.suppress(OSError):
                        os.remove(self.rescan_path)
                log_event("alert", "recovered", **recovered)
                return recovered
            if err_since > 0:
                recovered = None
                if self._int_field(state, "err_last") > 0:
                    recovered = {"kind": "poll_error", "minutes": (now - err_since) // 60}
                    log_event("alert", "recovered", **recovered)
                state["err_since"] = 0
                state["err_last"] = 0
                self._write_locked(state)
                return recovered
            if changed:
                self._write_locked(state)
            return None

    def note_recycled_stuck(self, now: int) -> None:
        with file_lock(lock_path_for(self.path), fail_closed=False):
            state = self._read()
            if self._int_field(state, "stuck_since") == 0:
                state["stuck_since"] = int(now) - 600
                self._write_locked(state)

    def check_stuck_alert(self, now: int) -> dict | None:
        with file_lock(lock_path_for(self.path), fail_closed=False):
            state = self._read()
            stuck_since = self._int_field(state, "stuck_since")
            stuck_last = self._int_field(state, "stuck_last")
            if (
                stuck_since > 0
                and (now - stuck_since) >= 600
                and (now - stuck_last) >= 3600
            ):
                state["stuck_last"] = int(now)
                self._write_locked(state)
                mins = (now - stuck_since) // 60
                log_event("alert", "stuck_alert", level="warning", stuck_minutes=mins)
                return {"stuck_alert": True, "stuck_minutes": mins}
            return None


def dispatch_alert_cmd(event: str, payload: dict) -> None:
    """Optional external alert hook (`ILINK_ALERT_CMD`) for standalone daemon.py."""
    cmd = os.environ.get("ILINK_ALERT_CMD", "").strip()
    if not cmd:
        return
    body = json.dumps(
        {"event": event, "payload": payload, "ts": int(time.time())},
        ensure_ascii=False,
    )

    def _run():
        try:
            subprocess.run(
                cmd,
                shell=True,
                input=body,
                text=True,
                capture_output=True,
                timeout=30,
            )
        except Exception as e:
            log_event("alert", "alert_cmd_failed", level="warning", error=type(e).__name__)

    t = threading.Thread(target=_run, daemon=True)
    t.start()


# ---------------------------------------------------------------------------
# Warm worker marker & low-latency warm-wait
# ---------------------------------------------------------------------------

def warm_alive(state_dir: str | None = None, now: int | None = None) -> bool:
    if state_dir is None:
        state_dir = hook_state_dir()
    warm_path = os.path.join(state_dir, WARM_NAME)
    if not os.path.isfile(warm_path):
        return False
    data = read_json(warm_path, default_factory=dict, expect_type=dict)
    try:
        hb = int(data.get("heartbeat", 0))
        until_n = int(data.get("until", 0))
    except (TypeError, ValueError):
        return False
    if now is None:
        now = int(time.time())
    return (now - hb) <= 45 and until_n > now


def cmd_warm_wait(
    state_dir: str | None = None,
    idle_secs: float | None = None,
    total_secs: float | None = None,
    poll_secs: float | None = None,
    heartbeat_interval: float | None = None,
) -> int:
    """Wait warmly for follow-up messages with low pickup latency & low disk churn.

    Prints exactly one line: `NEW_MESSAGES`, `IDLE_TIMEOUT`, or `TOTAL_CAP`.
    """
    state_dir = state_dir or hook_state_dir()
    os.makedirs(state_dir, exist_ok=True)
    warm_path = os.path.join(state_dir, WARM_NAME)
    pending_path = os.path.join(state_dir, PENDING_NAME)

    idle = float(os.environ.get("ILINK_WARM_IDLE", "180")) if idle_secs is None else float(idle_secs)
    total = float(os.environ.get("ILINK_WARM_TOTAL", "1800")) if total_secs is None else float(total_secs)
    poll = float(os.environ.get("ILINK_WARM_POLL", "1.0")) if poll_secs is None else float(poll_secs)
    hb_interval = (
        float(os.environ.get("ILINK_WARM_HEARTBEAT_INTERVAL", "10"))
        if heartbeat_interval is None
        else float(heartbeat_interval)
    )
    poll = max(0.05, poll)
    hb_interval = max(1.0, min(hb_interval, 20.0))

    now_s = int(time.time())
    since = now_s
    if os.path.isfile(warm_path):
        prev = read_json(warm_path, default_factory=dict, expect_type=dict).get("since")
        if prev is not None:
            try:
                since = int(prev)
            except (TypeError, ValueError):
                pass

    activity = now_s
    cap = since + int(total)
    deadline = min(activity + int(idle), cap)

    def _write_marker(ts: int) -> None:
        with contextlib.suppress(Exception):
            save_json_atomic(
                warm_path,
                {"since": since, "activity": activity, "heartbeat": ts, "until": cap},
                mode=0o600,
            )

    last_hb = now_s
    _write_marker(now_s)

    terminated = False
    prev_handlers: dict[int, object] = {}
    if threading.current_thread() is threading.main_thread():
        def _on_term(_signum, _frame):
            nonlocal terminated
            terminated = True
            with contextlib.suppress(OSError):
                os.remove(warm_path)

        for sig in (signal.SIGTERM, signal.SIGINT):
            with contextlib.suppress(ValueError, OSError):
                prev_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, _on_term)

    empty_stat_sig: tuple[int, int] | None = None
    try:
        while not terminated:
            now_f = time.time()
            now_i = int(now_f)
            try:
                st = os.stat(pending_path)
                sig = (st.st_mtime_ns, st.st_size)
            except OSError:
                sig = None
                empty_stat_sig = None

            if sig is not None and sig != empty_stat_sig:
                cnt, valid, _ = inspect_queue(pending_path, quarantine=False)
                if valid and cnt > 0:
                    # Keep marker so a dead worker's stale heartbeat re-arms the hook.
                    print("NEW_MESSAGES", flush=True)
                    return 0
                empty_stat_sig = sig

            if now_i >= deadline:
                with contextlib.suppress(OSError):
                    os.remove(warm_path)
                print("TOTAL_CAP" if now_i >= cap else "IDLE_TIMEOUT", flush=True)
                return 0
            if (now_f - last_hb) >= hb_interval:
                last_hb = now_f
                _write_marker(now_i)
            sleep_for = min(poll, max(0.05, deadline - now_f))
            time.sleep(sleep_for)
        return 0
    finally:
        for sig, old_h in prev_handlers.items():
            with contextlib.suppress(ValueError, OSError):
                signal.signal(sig, old_h)


# ---------------------------------------------------------------------------
# Single-process Muse hook tick (`ilink.py hook-tick`)
# ---------------------------------------------------------------------------

def _light_typing_for_batch(msgs: list[dict], *, dry_run: bool, typing_fn=None) -> None:
    """Light typing indicator for ANY allowlisted owner account (fixes R-07)."""
    if dry_run or not msgs:
        return
    sender = msgs[0].get("from_user_id")
    if not sender:
        return
    sender = str(sender)
    owners = hook("load_owner_ids", load_owner_ids)()
    if sender not in owners:
        return
    fn = typing_fn or typing_best_effort
    with contextlib.suppress(Exception):
        fn(sender, "start")


def _trigger_hourly_version_check(
    alerts: AlertStateMachine, now: int, *, dry_run: bool, script_path: str | None = None
) -> str | None:
    vc_last = alerts.get("vc_last")
    if vc_last == 0 or (now - vc_last) >= 3600:
        alerts.update(vc_last=now)
        if dry_run:
            return "dry-run: would run version-check --notify"
        client = script_path or os.environ.get("ILINK_CLIENT") or os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "ilink.py"
        )
        with contextlib.suppress(Exception):
            subprocess.Popen(
                [sys.executable, client, "version-check", "--notify"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
    return None


def run_hook_tick(
    *,
    data_dir: str | None = None,
    state_dir: str | None = None,
    dry_run: bool | None = None,
    poll_fn=None,
    commit_fn=None,
    typing_fn=None,
    now: int | None = None,
) -> dict:
    """Execute one complete Muse hook tick in-process.

    Returns a structured action dict:
      {
        "locked_out": bool,
        "logs": [str, ...],
        "action": "wake" | "silent" | "noop",
        "event": str | None,
        "payload": dict | None,
        "message": str | None,
      }
    """
    data_dir = data_dir or bridge_dir()
    state_dir = state_dir or hook_state_dir()
    if dry_run is None:
        dry_run = os.environ.get("HATCH_HOOK_DRY_RUN", "0") == "1"
    os.makedirs(state_dir, exist_ok=True)
    os.makedirs(data_dir, exist_ok=True)

    result: dict = {
        "locked_out": False,
        "logs": [],
        "action": "noop",
        "event": None,
        "payload": None,
        "message": None,
    }

    # Lock order invariant:
    #   1. ilink-watch.lock (single hook instance)
    #   2. ilink-driver.lock (shared hook vs daemon mutex)
    #   3. ONLY AFTER BOTH locks succeed -> touch ilink-heartbeat!
    watch_lock = None
    driver_lock = None
    try:
        try:
            watch_lock = try_acquire_nb_lock(os.path.join(state_dir, WATCH_LOCK_NAME))
            if watch_lock is None:
                result["locked_out"] = True
                return result
            driver_lock = try_acquire_nb_lock(os.path.join(state_dir, DRIVER_LOCK_NAME))
            if driver_lock is None:
                result["locked_out"] = True
                return result
        except OSError:
            # Non-POSIX fallback where flock is unavailable
            pass

        touch_file(os.path.join(state_dir, HOOK_HEARTBEAT_NAME))
        now_i = int(get_time().time()) if now is None else int(now)

        pending_path = os.path.join(state_dir, PENDING_NAME)
        proc_path = os.path.join(state_dir, PROCESSING_NAME)
        commit_pending_path = os.path.join(state_dir, COMMIT_PENDING_NAME)
        alerts = AlertStateMachine(data_dir, dry_run=dry_run)

        vc_dry_msg = _trigger_hourly_version_check(alerts, now_i, dry_run=dry_run)
        if vc_dry_msg:
            result["logs"].append(vc_dry_msg)

        # Inspect & quarantine any corrupt pending queue FIRST so PENDING_CORRUPT
        # is always surfaced to the hook runtime log, then recycle stale processing
        # iff pending is empty.
        cnt, valid_pending, iso = inspect_queue(
            pending_path, quarantine=True, log_dir=data_dir
        )
        if iso:
            result["logs"].append(f"PENDING_CORRUPT: quarantined {pending_path} as {iso}")

        use_mtime = os.environ.get("ILINK_STALE_USE_MTIME", "0") == "1"
        if cnt == 0 and recycle_stale_processing(
            pending_path,
            proc_path,
            max_age_secs=600,
            now=now_i,
            use_mtime=use_mtime,
            log_dir=data_dir,
        ):
            result["logs"].append("recovered stale processing file to pending")
            alerts.note_recycled_stuck(now_i)
            cnt, valid_pending, _ = inspect_queue(
                pending_path, quarantine=False, log_dir=data_dir
            )

        # Branch 1: Pending queue already has messages (or valid empty file).
        if valid_pending:
            if cnt > 0:
                result["logs"].append(f"pending {cnt} messages waiting")
                pend_data = read_json(pending_path, default_factory=dict, expect_type=dict)
                _light_typing_for_batch(
                    pend_data.get("msgs") or [], dry_run=dry_run, typing_fn=typing_fn
                )
                payload = {"count": cnt, "pending_file": pending_path}
                stuck = alerts.check_stuck_alert(now_i)
                if stuck:
                    payload.update(stuck)
                if warm_alive(state_dir, now=now_i):
                    result["logs"].append(
                        f"warm worker on duty, {cnt} pending left to it"
                    )
                    result["action"] = "silent"
                    result["message"] = "warm worker on duty"
                else:
                    result["action"] = "wake"
                    result["event"] = "pending_wechat_messages"
                    result["payload"] = payload
                return result
            result["action"] = "silent"
            result["message"] = "pending file empty"
            return result

        # Branch 2: Retry any uncommitted commit block BEFORE polling again.
        flushed, flush_logs = flush_commit_pending(
            commit_pending_path,
            commit_fn=commit_fn,
            dry_run=dry_run,
            log_dir=data_dir,
        )
        result["logs"].extend(flush_logs)
        if not flushed:
            result["action"] = "silent"
            result["message"] = "commit retry pending, poll skipped"
            return result

        # Branch 3: Execute one long-poll in-process.
        pfn = poll_fn or poll_once_structured
        try:
            status, data = pfn()
        except Exception as e:
            status, data = "error", f"POLL_CRASH:{type(e).__name__}:{e}"

        if status == "token_stale":
            result["action"] = "silent"
            result["message"] = "token stale, backoff in progress"
            return result

        if status in ("no_token", "token_expired"):
            emitted = alerts.on_token_expired(now_i)
            if emitted:
                ev, pl = emitted
                if dry_run:
                    result["action"] = "silent"
                    result["message"] = f"dry-run: would wake {ev}"
                else:
                    result["action"] = "wake"
                    result["event"] = ev
                    result["payload"] = pl
            else:
                result["action"] = "silent"
                result["message"] = "token expired, repeat alert throttled"
            return result

        if status != "ok" or not isinstance(data, dict) or not isinstance(data.get("msgs"), list):
            err_line = str(data or "POLL_CRASH:empty-or-invalid-output")[:200]
            if not dry_run:
                append_poll_log(err_line, log_dir=data_dir)
                log_event("poll", "poll_failed", level="warning", detail=err_line[:120])
            emitted = alerts.on_poll_error(now_i)
            if emitted:
                ev, pl = emitted
                if dry_run:
                    result["action"] = "silent"
                    result["message"] = f"dry-run: would wake {ev}"
                else:
                    result["action"] = "wake"
                    result["event"] = ev
                    result["payload"] = pl
            else:
                result["action"] = "silent"
                result["message"] = "poll error"
            return result

        # Poll succeeded: resolve recovery state, queue batch, commit, wake/silent.
        recovered = alerts.on_poll_ok(now_i, proc_exists=os.path.isfile(proc_path))
        msgs = data.get("msgs") or []
        commit_obj = data.get("commit")

        if msgs:
            if dry_run:
                result["action"] = "silent"
                result["message"] = (
                    f"dry-run: {len(msgs)} messages fetched, left uncommitted for live poll"
                )
                return result
            enqueue_pending(pending_path, msgs, merge=True, log_dir=data_dir)
            result["logs"].append(f"received {len(msgs)} messages")
            _light_typing_for_batch(msgs, dry_run=False, typing_fn=typing_fn)
            persist_and_commit(
                commit_pending_path,
                commit_obj,
                commit_fn=commit_fn,
                dry_run=False,
                log_dir=data_dir,
            )
            if recovered is None and warm_alive(state_dir, now=now_i):
                result["logs"].append("warm worker on duty, batch left to it")
                result["action"] = "silent"
                result["message"] = "warm worker on duty"
                return result
            payload = {"count": len(msgs), "pending_file": pending_path}
            if recovered is not None:
                payload["recovered"] = recovered
            result["action"] = "wake"
            result["event"] = "new_wechat_messages"
            result["payload"] = payload
            return result

        if recovered is not None:
            persist_and_commit(
                commit_pending_path,
                commit_obj,
                commit_fn=commit_fn,
                dry_run=dry_run,
                log_dir=data_dir,
            )
            if dry_run:
                result["action"] = "silent"
                result["message"] = "dry-run: would wake recovered"
            else:
                result["action"] = "wake"
                result["event"] = "recovered"
                result["payload"] = recovered
            return result

        persist_and_commit(
            commit_pending_path,
            commit_obj,
            commit_fn=commit_fn,
            dry_run=dry_run,
            log_dir=data_dir,
        )
        result["action"] = "silent"
        result["message"] = "no new messages"
        return result
    finally:
        if driver_lock is not None:
            with contextlib.suppress(OSError):
                driver_lock.close()
        if watch_lock is not None:
            with contextlib.suppress(OSError):
                watch_lock.close()


def _sanitize_tsv(text: str) -> str:
    return str(text).replace("\t", " ").replace("\r", " ").replace("\n", " ")


def cmd_hook_tick(fmt: str = "shell") -> int:
    """CLI entrypoint invoked by thin `examples/muse-hook/ilink-watch.sh`."""
    res = run_hook_tick()
    if res["locked_out"]:
        return 0
    if fmt == "json":
        print(json.dumps(res, ensure_ascii=False))
        return 0
    for msg in res["logs"]:
        print(f"LOG\t{_sanitize_tsv(msg)}")
    if res["action"] == "wake" and res["event"]:
        payload_str = json.dumps(
            res["payload"] or {}, ensure_ascii=False, separators=(",", ":")
        )
        print(f"WAKE\t{_sanitize_tsv(res['event'])}\t{_sanitize_tsv(payload_str)}")
    elif res["action"] == "silent":
        print(f"SILENT\t{_sanitize_tsv(res['message'] or '')}")
    return 0
