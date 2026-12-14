"""Operational diagnostics and maintenance commands with machine-readable `--json` output.

Covers: `health`, `smoke-test`, `watchdog`, `stats`, `preflight`, `rotate-chatlog`.
Fixes:
  * R-08: explicit UTF-8 across every file read/write.
  * R-09: `rotate-chatlog` acquires a lock and uses atomic writes for both
    monthly archive files and `chatlog.md` (eliminating fixed `.tmp-rotate`).
  * R-14: clarifies shared-context 6h worker window vs 12h health stall threshold.
  * Adds `--json` to `health`, `stats`, `watchdog`, `smoke-test`, `preflight`
    while keeping default human-readable stdout and exit codes 100% unchanged.
"""
from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import re
import sys
import tempfile
import urllib.error
import urllib.request
from datetime import datetime

from .config import cfg, get_time, hook, hook_state_dir
from .ledger import LedgerCorrupt, _load_quote_cache, _load_send_ledger, load_seen
from .protocol import load_contacts, load_owner_ids, load_session
from .sender import cmd_proactive, cmd_proactive_media
from .store import atomic_write, file_lock, lock_path_for
from .transport import api

_SMOKE_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk"
    "+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)
_SMOKE_TEXT = (
    "🔥 冒烟测试：这条是 ilink.py smoke-test 发出的测试消息，"
    "下一条是测试图片，收到请忽略。"
)


def _fmt_age(seconds) -> str:
    seconds = max(0, int(seconds))
    if seconds < 90:
        return f"{seconds}s"
    if seconds < 5400:
        return f"{seconds // 60}m"
    if seconds < 172800:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def _queue_count(path: str) -> tuple[int, bool]:
    """(count, corrupt): strict shape check matching the queue engine."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return 0, False
    except Exception:
        return 0, True
    if not isinstance(data, dict) or not isinstance(data.get("msgs"), list):
        return 0, True
    return len(data["msgs"]), False


def _shared_context_snapshot_status(state_dir: str, now: int) -> tuple[str, str | None]:
    """Check `shared-context.md` header freshness.

    Note (R-14): the worker skips snapshots older than 6h (AGENTS.md), while
    health warns past 12h (`SNAPSHOT_STALE_SECONDS`) to flag a dead generator
    without noisy transient warnings.
    """
    path = os.path.join(state_dir, "shared-context.md")
    try:
        with open(path, encoding="utf-8") as f:
            header = f.read(4096)
    except FileNotFoundError:
        return ("snapshot: missing (shared-context.md not found)", None)
    except Exception:
        return (
            "snapshot: unreadable (shared-context.md could not be read)",
            "shared-context snapshot could not be read",
        )
    version = None
    updated_at = None
    for ln in header.splitlines():
        if ln.startswith("version:"):
            version = ln.split(":", 1)[1].strip()
        elif ln.startswith("updated_at:"):
            updated_at = ln.split(":", 1)[1].strip()
    if not updated_at:
        return (
            "snapshot: unreadable (no updated_at in header)",
            "shared-context snapshot header has no usable updated_at",
        )
    try:
        ts = datetime.fromisoformat(updated_at.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return (
            "snapshot: unreadable (updated_at is not ISO-8601)",
            "shared-context snapshot updated_at is not parseable: "
            f"{updated_at[:40]}",
        )
    age = max(0, now - int(ts))
    ver = f"v{version}" if version else "unversioned"
    line = f"snapshot: {ver}, {_fmt_age(age)} old"
    if age > cfg("SNAPSHOT_STALE_SECONDS"):
        return (
            line,
            "shared-context snapshot is stale: last updated "
            f"{_fmt_age(age)} ago (> 12h) — the generator may have stopped",
        )
    return (line, None)


def cmd_health(offline: bool = False, as_json: bool = False) -> int:
    """Self-check: auth, live token probe, queue, snapshot, ledger, last poll error.

    Exit code: 0 = OK, 1 = WARNINGS, 2 = BAD.
    """
    now = int(get_time().time())
    bridge = cfg("BRIDGE")
    lines, warnings, problems = [], [], []
    summary = {
        "auth": {"logged_in": False, "login_age_secs": None},
        "probe": {"status": "skipped", "detail": None},
        "queue": {"pending": 0, "pending_corrupt": False, "processing_age_secs": None},
        "snapshot": None,
        "dedupe_count": 0,
        "owners_count": 0,
        "unknown_senders_count": 0,
        "ledger_corrupt": False,
        "last_poll_error": None,
    }

    s = hook("load_session", load_session)()
    token = s.get("bot_token")
    if not token:
        problems.append("not logged in: no bot_token in session, QR login needed")
    elif s.get("login_at"):
        age = max(0, now - int(s["login_at"]))
        summary["auth"] = {"logged_in": True, "login_age_secs": age}
        lines.append(f"auth: logged in (QR scanned {_fmt_age(age)} ago)")
    else:
        summary["auth"] = {"logged_in": True, "login_age_secs": None}
        lines.append("auth: logged in (login time unknown)")

    owner = None
    try:
        with open(os.path.join(bridge, "owner.json"), encoding="utf-8") as f:
            owner = json.load(f).get("owner_id")
    except Exception:
        pass

    if token and not offline:
        ctx = (
            (hook("load_contacts", load_contacts)().get(owner) or {}).get("context_token")
            if owner
            else None
        )
        if not ctx:
            summary["probe"] = {"status": "skipped", "detail": "no cached owner context_token"}
            lines.append("probe: skipped (no cached owner context_token)")
        else:
            try:
                data = hook("api", api)(
                    "POST",
                    "ilink/bot/getconfig",
                    {
                        "ilink_user_id": owner,
                        "context_token": ctx,
                        "base_info": {"channel_version": cfg("CHANNEL_VERSION")},
                    },
                    token=token,
                    timeout=12,
                )
                if data.get("typing_ticket"):
                    summary["probe"] = {"status": "ok", "detail": "getconfig OK"}
                    lines.append("probe: token valid (getconfig OK)")
                elif data.get("code") == -14:
                    summary["probe"] = {"status": "expired", "detail": "code -14"}
                    problems.append("token expired (getconfig code -14), re-scan needed")
                else:
                    summary["probe"] = {"status": "unclear", "detail": str(data)[:80]}
                    warnings.append(f"probe result unclear: {str(data)[:80]}")
            except Exception as e:
                summary["probe"] = {"status": "error", "detail": type(e).__name__}
                warnings.append(f"probe failed (network?): {type(e).__name__}")
    elif token:
        summary["probe"] = {"status": "skipped", "detail": "--offline"}
        lines.append("probe: skipped (--offline)")

    state_dir = hook_state_dir()
    pend = os.path.join(state_dir, "ilink-pending.json")
    proc = os.path.join(state_dir, "ilink-processing.json")

    pend_n, pend_corrupt = _queue_count(pend)
    summary["queue"]["pending"] = pend_n
    summary["queue"]["pending_corrupt"] = pend_corrupt
    if pend_corrupt:
        warnings.append(
            f"pending queue is corrupt (unparseable JSON): {pend} — "
            "the hook quarantines it on its next run; inspect it there"
        )
    elif pend_n > 0:
        lines.append(f"queue: {pend_n} message(s) pending")
    else:
        lines.append("queue: nothing pending")

    if os.path.exists(proc):
        claimed_age = now - int(os.stat(proc).st_ctime)
        summary["queue"]["processing_age_secs"] = max(0, claimed_age)
        if claimed_age > 600:
            warnings.append(
                f"processing claimed {_fmt_age(claimed_age)} ago, still not done "
                "(worker may be stuck)"
            )
        else:
            lines.append(f"queue: processing in flight ({_fmt_age(claimed_age)})")
    else:
        lines.append("queue: nothing processing")

    snap_line, snap_warn = _shared_context_snapshot_status(state_dir, now)
    summary["snapshot"] = snap_line
    lines.append(snap_line)
    if snap_warn:
        warnings.append(snap_warn)

    try:
        dedupe_n = len(load_seen())
        summary["dedupe_count"] = dedupe_n
        lines.append(f"dedupe: {dedupe_n} message ids recorded")
    except Exception:
        pass

    owners_n = len(hook("load_owner_ids", load_owner_ids)())
    summary["owners_count"] = owners_n
    lines.append(f"owners: {owners_n} allowlisted")

    try:
        with open(os.path.join(bridge, "unknown_senders.json"), encoding="utf-8") as f:
            unknown = json.load(f)
        if unknown:
            summary["unknown_senders_count"] = len(unknown)
            lines.append(
                f"unknown senders: {len(unknown)} awaiting approval "
                "(unknown_senders.json)"
            )
    except Exception:
        pass

    try:
        hook("_load_send_ledger", _load_send_ledger)()
    except LedgerCorrupt:
        summary["ledger_corrupt"] = True
        warnings.append(
            "send ledger is corrupt (unparseable or not an object): "
            f"{cfg('SEND_LEDGER_FILE')} — keyed sends abort until it is "
            "inspected or moved away"
        )

    poll_log = os.path.join(bridge, "poll.log")
    if os.path.exists(poll_log):
        try:
            with open(poll_log, "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - 8192))
                tail = [
                    ln.strip()
                    for ln in f.read().decode("utf-8", "replace").splitlines()
                    if ln.strip()
                ]
            if tail:
                summary["last_poll_error"] = tail[-1][:90]
                lines.append(f"poll: last error {tail[-1][:90]}")
        except Exception:
            pass

    if problems:
        verdict, exit_code = "BAD", 2
    elif warnings:
        verdict, exit_code = "WARNINGS", 1
    else:
        verdict, exit_code = "OK", 0

    if as_json:
        print(
            json.dumps(
                {
                    "verdict": verdict,
                    "exit_code": exit_code,
                    "warnings": warnings,
                    "problems": problems,
                    **summary,
                },
                ensure_ascii=False,
            )
        )
        return exit_code

    for w in warnings:
        lines.append(f"WARN: {w}")
    for p in problems:
        lines.append(f"BAD: {p}")
    lines.append(f"verdict: {verdict}")
    print("\n".join(lines))
    return exit_code


def cmd_smoke_test(
    no_send: bool = False,
    to_user_id: str | None = None,
    as_json: bool = False,
) -> int:
    """End-to-end chain check: login probe, local receive readiness, real send/media, ledger."""
    results = []
    bridge = cfg("BRIDGE")
    media_dir = cfg("MEDIA_DIR")

    def _check(name, status, detail=""):
        results.append((name, status, detail))

    target = to_user_id
    if not target:
        try:
            with open(os.path.join(bridge, "owner.json"), encoding="utf-8") as f:
                target = json.load(f).get("owner_id")
        except Exception:
            target = None
        if not target:
            owners = hook("load_owner_ids", load_owner_ids)()
            target = sorted(owners)[0] if owners else None

    s = hook("load_session", load_session)()
    token = s.get("bot_token")
    if not token:
        _check("login", "FAIL", "not logged in: no bot_token in session")
    else:
        ctx = (
            (hook("load_contacts", load_contacts)().get(target) or {}).get("context_token")
            if target
            else None
        )
        if not ctx:
            _check("login", "SKIP", "no cached owner context_token for probe")
        else:
            try:
                data = hook("api", api)(
                    "POST",
                    "ilink/bot/getconfig",
                    {
                        "ilink_user_id": target,
                        "context_token": ctx,
                        "base_info": {"channel_version": cfg("CHANNEL_VERSION")},
                    },
                    token=token,
                    timeout=12,
                )
            except Exception as e:
                _check("login", "FAIL", f"probe failed: {type(e).__name__}")
            else:
                if data.get("typing_ticket"):
                    _check("login", "PASS", "getconfig OK")
                elif data.get("code") == -14:
                    _check("login", "FAIL", "token expired (getconfig code -14)")
                else:
                    _check("login", "FAIL", f"probe unclear: {str(data)[:80]}")

    recv_problems = []
    if not (os.path.isdir(bridge) and os.access(bridge, os.W_OK)):
        recv_problems.append("data dir not writable")
    if not (os.path.isdir(media_dir) and os.access(media_dir, os.W_OK)):
        recv_problems.append("media dir not writable")
    try:
        with open(cfg("SESSION_FILE"), encoding="utf-8") as f:
            sdata = json.load(f)
        if not isinstance(sdata, dict):
            recv_problems.append("session is not an object")
    except FileNotFoundError:
        recv_problems.append("no session file")
    except Exception as e:
        recv_problems.append(f"session unreadable: {type(e).__name__}")
    if recv_problems:
        _check("receive", "FAIL", "; ".join(recv_problems))
    else:
        _check("receive", "PASS", "dirs writable, session parses")

    def _run_leg(func, *args):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = func(*args)
        out = buf.getvalue().strip().splitlines()
        return code, (out[-1][:80] if out else f"exited {code}")

    if no_send:
        _check("send", "SKIP", "--no-send")
        _check("media", "SKIP", "--no-send")
    elif not target:
        _check("send", "FAIL", "no owner configured (bind first)")
        _check("media", "SKIP", "no target to send to")
    else:
        code, detail = _run_leg(
            hook("cmd_proactive", cmd_proactive),
            target,
            hook("_SMOKE_TEXT", _SMOKE_TEXT),
        )
        if code == 0:
            _check("send", "PASS", f"PROACTIVE_OK to {target}")
        else:
            _check("send", "FAIL", detail)
        tmp_path = None
        try:
            fd, tmp_path = tempfile.mkstemp(suffix=".png", prefix="ilink-smoke-")
            with os.fdopen(fd, "wb") as f:
                f.write(base64.b64decode(hook("_SMOKE_PNG_B64", _SMOKE_PNG_B64)))
            code, detail = _run_leg(
                hook("cmd_proactive_media", cmd_proactive_media), target, tmp_path, 2
            )
            if code == 0:
                _check("media", "PASS", "proactive image OK")
            else:
                _check("media", "FAIL", detail)
        except Exception as e:
            _check("media", "FAIL", f"media leg error: {type(e).__name__}")
        finally:
            if tmp_path:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_path)

    try:
        book = hook("_load_send_ledger", _load_send_ledger)()
    except LedgerCorrupt as e:
        _check("ledger", "FAIL", f"ledger corrupt: {e}")
    except Exception as e:
        _check("ledger", "FAIL", f"ledger unreadable: {type(e).__name__}")
    else:
        _check("ledger", "PASS", f"{len(book)} entries")

    failed = [n for n, st, _ in results if st == "FAIL"]
    if as_json:
        print(
            json.dumps(
                {
                    "ok": not failed,
                    "failed": failed,
                    "checks": [
                        {"name": n, "status": st, "detail": det}
                        for n, st, det in results
                    ],
                },
                ensure_ascii=False,
            )
        )
        return 1 if failed else 0

    for name, status, detail in results:
        print(f"SMOKE {name}: {status}" + (f" ({detail})" if detail else ""))
    if failed:
        print(f"SMOKE_FAILED: {', '.join(failed)}")
        return 1
    print("SMOKE_OK")
    return 0


def cmd_watchdog(max_age_mins=None, as_json: bool = False) -> int:
    """Dead-man's switch for the hook heartbeat."""
    if max_age_mins is None:
        max_age_mins = cfg("WATCHDOG_MAX_AGE_MINS")
    state_dir = hook_state_dir()
    if os.path.exists(os.path.join(state_dir, "ilink-watchdog-off")):
        if as_json:
            print(json.dumps({"status": "disabled", "age_secs": None}, ensure_ascii=False))
        else:
            print("WATCHDOG_DISABLED")
        return 0

    hb = os.path.join(state_dir, "ilink-heartbeat")
    now = int(get_time().time())
    try:
        age = now - int(os.stat(hb).st_mtime)
    except OSError:
        age = None
    state_path = os.path.join(state_dir, "ilink-watchdog-state.json")

    def _set_alerted(value: bool):
        try:
            atomic_write(
                state_path, lambda f: json.dump({"alerted": value}, f), mode=0o600
            )
        except Exception:
            pass

    with file_lock(lock_path_for(state_path), fail_closed=False):
        try:
            with open(state_path, encoding="utf-8") as f:
                alerted = bool(json.load(f).get("alerted"))
        except Exception:
            alerted = False

        if age is None or age > max_age_mins * 60:
            detail = "no heartbeat yet" if age is None else f"heartbeat {_fmt_age(age)} old"
            if not alerted:
                _set_alerted(True)
                status, marker = "alert", f"WATCHDOG_ALERT:{detail}"
            else:
                status, marker = "stale", f"WATCHDOG_STALE:{detail}"
            if as_json:
                print(
                    json.dumps(
                        {"status": status, "age_secs": age, "detail": detail},
                        ensure_ascii=False,
                    )
                )
            else:
                print(marker)
            return 1

        if alerted:
            _set_alerted(False)
            if as_json:
                print(json.dumps({"status": "recovered", "age_secs": age}, ensure_ascii=False))
            else:
                print("WATCHDOG_RECOVERED")
            return 0

        if as_json:
            print(json.dumps({"status": "ok", "age_secs": age}, ensure_ascii=False))
        else:
            print(f"WATCHDOG_OK:heartbeat {_fmt_age(age)} old")
        return 0


def cmd_rotate_chatlog() -> int:
    """Archive past-month `chatlog.md` lines into `chatlog-YYYY-MM.md` atomically under lock."""
    bridge = cfg("BRIDGE")
    path = os.path.join(bridge, "chatlog.md")
    with file_lock(lock_path_for(path), fail_closed=False):
        try:
            with open(path, encoding="utf-8") as f:
                lines = f.readlines()
        except FileNotFoundError:
            print("ROTATE_NOTHING:no chatlog")
            return 0
        time_mod = get_time()
        cur_month = time_mod.strftime("%Y-%m", time_mod.localtime())
        keep = []
        archived: dict[str, list[str]] = {}
        for line in lines:
            m = re.match(r"\[(\d{4}-\d{2})-\d{2}", line)
            month = m.group(1) if m else None
            if month and month != cur_month:
                archived.setdefault(month, []).append(line)
            else:
                keep.append(line)
        if not archived:
            print("ROTATE_NOTHING:nothing from past months")
            return 0
        try:
            for month, mls in sorted(archived.items()):
                archive_path = os.path.join(bridge, f"chatlog-{month}.md")
                existing = []
                if os.path.exists(archive_path):
                    with open(archive_path, encoding="utf-8") as f:
                        existing = f.readlines()
                # Crash-retry idempotency: if a previous run died after writing
                # the archive and before truncating chatlog.md, avoid duplicating
                # the exact suffix already persisted to the monthly file.
                if len(existing) >= len(mls) and existing[-len(mls):] == mls:
                    merged = existing
                else:
                    merged = existing + mls
                atomic_write(
                    archive_path,
                    lambda f, data=merged: f.writelines(data),
                    mode=None,
                )
            atomic_write(path, lambda f: f.writelines(keep), mode=None)
        except OSError as e:
            print(f"ROTATE_FAILED:{type(e).__name__}")
            return 1
        total = sum(len(v) for v in archived.values())
        print(
            f"ROTATE_OK:archived {total} line(s) into "
            f"{len(archived)} month file(s)"
        )
        return 0


def cmd_stats(as_json: bool = False) -> int:
    """Offline snapshot from local files only (always exits 0)."""
    time_mod = get_time()
    bridge = cfg("BRIDGE")
    today = time_mod.strftime("%Y-%m-%d", time_mod.localtime())
    try:
        today_start = int(time_mod.mktime(time_mod.strptime(today, "%Y-%m-%d")))
    except Exception:
        today_start = 0

    user_n = bot_n = 0
    try:
        with open(os.path.join(bridge, "chatlog.md"), encoding="utf-8") as f:
            for line in f:
                if line.startswith(f"[{today}"):
                    if "] 用户：" in line:
                        user_n += 1
                    elif "] 我：" in line:
                        bot_n += 1
    except OSError:
        pass

    ok_n = fail_n = 0
    try:
        with open(cfg("SEND_AUDIT_FILE"), encoding="utf-8") as f:
            for line in f:
                try:
                    entry = json.loads(line)
                    if int(entry.get("ts", 0) or 0) < today_start:
                        continue
                    if entry.get("result") == "ok":
                        ok_n += 1
                    else:
                        fail_n += 1
                except (ValueError, AttributeError, TypeError):
                    continue
    except OSError:
        pass

    ledger_entries = None
    ledger_status = "ok"
    ledger_line = "ledger: unreadable"
    try:
        ledger_entries = len(hook("_load_send_ledger", _load_send_ledger)())
        ledger_line = f"ledger: {ledger_entries} entries"
    except LedgerCorrupt:
        ledger_status = "corrupt"
        ledger_line = "ledger: CORRUPT (fail-closed, see health)"
    except Exception:
        ledger_status = "unreadable"

    qc_entries = qc_svr = None
    qc_line = "quote cache: unreadable"
    try:
        cache = hook("_load_quote_cache", _load_quote_cache)()
        qc_entries = len(cache["by_id"])
        qc_svr = len(cache["by_svr"])
        qc_line = f"quote cache: {qc_entries} entries, {qc_svr} svr mappings"
    except Exception:
        pass

    media_files = None
    media_bytes = 0
    media_line = "media: no dir yet"
    try:
        media_dir = cfg("MEDIA_DIR")
        count = 0
        for name in os.listdir(media_dir):
            if name.startswith("."):
                continue
            full = os.path.join(media_dir, name)
            try:
                if os.path.isfile(full):
                    media_bytes += os.path.getsize(full)
                    count += 1
            except OSError:
                pass
        media_files = count
        media_line = f"media: {media_files} file(s), {media_bytes / (1024 * 1024):.1f} MB"
    except OSError:
        pass

    session_age = None
    session_state = "none"
    session_line = "session: none"
    try:
        sess = hook("load_session", load_session)()
        if sess and sess.get("login_at"):
            session_age = max(0, int(time_mod.time()) - int(sess["login_at"]))
            session_state = "logged_in"
            session_line = f"session: logged in ({_fmt_age(session_age)} ago)"
        elif sess:
            session_state = "present"
            session_line = "session: present (no login_at)"
    except Exception:
        session_state = "unreadable"
        session_line = "session: unreadable"

    pend_n, pend_corrupt = _queue_count(
        os.path.join(hook_state_dir(), "ilink-pending.json")
    )
    queue_line = (
        "queue: pending CORRUPT (hook quarantines it)"
        if pend_corrupt
        else f"queue: {pend_n} pending"
    )

    if as_json:
        print(
            json.dumps(
                {
                    "date": today,
                    "chatlog_today": {"user": user_n, "bot": bot_n},
                    "sends_today": {"ok": ok_n, "failed": fail_n},
                    "ledger": {"status": ledger_status, "entries": ledger_entries},
                    "quote_cache": {"entries": qc_entries, "svr_mappings": qc_svr},
                    "media": {"files": media_files, "bytes": media_bytes},
                    "session": {"state": session_state, "login_age_secs": session_age},
                    "queue": {"pending": pend_n, "corrupt": pend_corrupt},
                },
                ensure_ascii=False,
            )
        )
        return 0

    out = [
        "STATS",
        f"chatlog today: {user_n} user / {bot_n} bot lines",
        f"sends today: {ok_n} ok / {fail_n} failed",
        ledger_line,
        qc_line,
        media_line,
        session_line,
        queue_line,
    ]
    for line in out:
        print(line if line == "STATS" else f"STATS {line}")
    return 0


def cmd_preflight(as_json: bool = False) -> int:
    """Pre-login environment check (Python >= 3.10, cryptography, network, writable dirs)."""
    results = []

    def _check(name, ok, detail):
        results.append((name, ok, detail))

    if sys.version_info >= (3, 10):
        _check("python", True, ".".join(map(str, sys.version_info[:3])))
    else:
        _check("python", False, f"{'.'.join(map(str, sys.version_info[:3]))} < 3.10")
    try:
        import cryptography  # noqa: F401
        _check("cryptography", True, "importable")
    except ImportError:
        _check("cryptography", False, "not installed (pip install cryptography)")
    try:
        urllib.request.urlopen(cfg("BASE_URL"), timeout=8)
        _check("network", True, "ilinkai reachable")
    except urllib.error.HTTPError:
        _check("network", True, "ilinkai answered (HTTP error status)")
    except Exception as e:
        _check("network", False, f"unreachable: {type(e).__name__}")

    for name, path in (("data dir", cfg("BRIDGE")), ("media dir", cfg("MEDIA_DIR"))):
        if os.path.isdir(path) and os.access(path, os.W_OK):
            _check(name, True, path)
        else:
            _check(name, False, f"{path} not writable")

    failed = [n for n, ok, _ in results if not ok]
    if as_json:
        print(
            json.dumps(
                {
                    "ok": not failed,
                    "failed": failed,
                    "checks": [
                        {"name": n, "ok": ok, "detail": det}
                        for n, ok, det in results
                    ],
                },
                ensure_ascii=False,
            )
        )
        return 1 if failed else 0

    for name, ok, detail in results:
        print(f"PREFLIGHT {name}: {'PASS' if ok else 'FAIL'} ({detail})")
    if failed:
        print(f"PREFLIGHT_FAILED: {', '.join(failed)}")
        return 1
    print("PREFLIGHT_OK")
    return 0
