"""Unified atomic JSON/JSONL persistence, inter-process flock, and structured logging.

Fixes:
  * R-01/R-02/R-03/R-04: unified inter-process flock across all RMW state files
    (`contacts.json`, `session.json`, `seen_ids.json`, `unknown_senders.json`,
    `delivery_pending.json`, `version_notify.json`, `send_audit.jsonl`,
    `quote_cache.json`, `alert-state.json`, `chatlog.md`).
  * R-08: explicit `encoding="utf-8"` on every text read/write.
  * Structured operational logging (`bridge.jsonl`) with size-based rotation
    and strict secret scrubbing (never logs tokens or message contents).
"""
from __future__ import annotations

import contextlib
import json
import os
import sys
import threading
import time

from .config import (
    BRIDGE_LOG_BACKUPS,
    BRIDGE_LOG_MAX_BYTES,
    bridge_dir,
    get_fcntl,
)

_lock_depths = threading.local()
_REDACTED_KEYS = frozenset({
    "bot_token", "token", "context_token", "aes_key", "aeskey",
    "authorization", "api_key", "text", "content", "password",
})


def lock_path_for(target_path: str) -> str:
    """Derive a co-located `.lock` path next to a state file."""
    return f"{target_path}.lock"


def atomic_write(
    path: str,
    writer,
    mode: int | None = 0o600,
    *,
    fsync: bool = False,
) -> None:
    """Atomically replace `path` with UTF-8 content written by `writer(f)`.

    Creates the staging temp file directly with `mode` via `os.open` so
    `0o600` credential/state files are NEVER briefly world-readable, uses
    pid + thread id so concurrent writers never collide, optionally fsyncs
    before `os.replace`, and removes the temp file on failure.
    """
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = f"{path}.tmp-{os.getpid()}-{threading.get_ident()}"
    open_mode = mode if mode is not None else 0o666
    fd = None
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, open_mode)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            fd = None  # ownership transferred to file object
            writer(f)
            if fsync:
                f.flush()
                with contextlib.suppress(OSError):
                    os.fsync(f.fileno())
        if mode is not None:
            with contextlib.suppress(OSError):
                os.chmod(tmp, mode)
        os.replace(tmp, path)
    except Exception:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(OSError):
            os.remove(tmp)
        raise


def save_json_atomic(
    path: str,
    data,
    *,
    mode: int | None = 0o600,
    ensure_ascii: bool = False,
    fsync: bool = False,
) -> None:
    atomic_write(
        path,
        lambda f: json.dump(data, f, ensure_ascii=ensure_ascii),
        mode=mode,
        fsync=fsync,
    )


def json_file_readable(path: str) -> bool:
    """True when the file is missing (fresh deploy) or parses as valid JSON.

    A present-but-unparseable file is corrupt: callers must NOT overwrite it
    with a degraded empty merge, leaving it intact for operator inspection.
    """
    if not os.path.exists(path):
        return True
    try:
        with open(path, encoding="utf-8") as f:
            json.load(f)
        return True
    except (OSError, ValueError):
        return False


def read_json(
    path: str,
    *,
    default_factory=dict,
    expect_type=dict,
    warn_label: str | None = None,
):
    """Read a JSON file with explicit UTF-8; degrade to default on error."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return default_factory()
    except (OSError, ValueError) as e:
        if warn_label:
            print(
                f"WARNING: corrupt {warn_label} {path}: {e}; treating as empty",
                file=sys.stderr,
                flush=True,
            )
        return default_factory()
    if expect_type is not None and not isinstance(data, expect_type):
        if warn_label:
            print(
                f"WARNING: {warn_label} {path} has unexpected type; treating as empty",
                file=sys.stderr,
                flush=True,
            )
        return default_factory()
    return data


@contextlib.contextmanager
def file_lock(
    lock_path: str,
    *,
    fail_closed: bool = False,
    reentrant_key: str | None = None,
):
    """Inter-process exclusive flock with optional thread-local re-entrancy.

    When `fcntl` is unavailable (non-POSIX), behaves as a documented no-op.
    When `fcntl` IS available and acquiring fails:
      - `fail_closed=True`: raises so callers abort critical sections (ledger).
      - `fail_closed=False`: proceeds unlocked (best-effort caches/logs).
    """
    depths = getattr(_lock_depths, "map", None)
    if depths is None:
        depths = {}
        _lock_depths.map = depths

    key = reentrant_key or os.path.realpath(lock_path)
    if depths.get(key, 0) > 0:
        depths[key] += 1
        try:
            yield
        finally:
            depths[key] -= 1
        return

    fcntl_mod = get_fcntl()
    fd = None
    if fcntl_mod is not None:
        try:
            parent = os.path.dirname(os.path.abspath(lock_path))
            if parent:
                os.makedirs(parent, exist_ok=True)
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            fcntl_mod.flock(fd, fcntl_mod.LOCK_EX)
        except Exception:
            if fd is not None:
                with contextlib.suppress(OSError):
                    os.close(fd)
                fd = None
            if fail_closed:
                raise

    depths[key] = 1
    try:
        yield
    finally:
        depths[key] = 0
        if fd is not None:
            try:
                if fcntl_mod is not None:
                    fcntl_mod.flock(fd, fcntl_mod.LOCK_UN)
            finally:
                with contextlib.suppress(OSError):
                    os.close(fd)


def locked_update_json(
    path: str,
    updater,
    *,
    lock_path: str | None = None,
    default_factory=dict,
    expect_type=dict,
    mode: int | None = 0o600,
    ensure_ascii: bool = False,
    skip_if_corrupt: bool = True,
    warn_label: str | None = None,
    fail_closed_lock: bool = False,
):
    """Atomically read-modify-write a JSON state file under an exclusive flock.

    `updater(data)` receives the loaded object and returns either the new
    object to persist or `None` to indicate no write is needed.
    When `skip_if_corrupt=True` and the existing file is unreadable/corrupt,
    the updater is not persisted so the damaged file stays intact for inspection.
    """
    lpath = lock_path or lock_path_for(path)
    with file_lock(lpath, fail_closed=fail_closed_lock):
        if skip_if_corrupt and not json_file_readable(path):
            if warn_label:
                print(
                    f"WARNING: skipping write to corrupt {warn_label} {path}",
                    file=sys.stderr,
                    flush=True,
                )
            return None
        current = read_json(
            path,
            default_factory=default_factory,
            expect_type=expect_type,
            warn_label=warn_label,
        )
        updated = updater(current)
        if updated is None:
            return current
        save_json_atomic(path, updated, mode=mode, ensure_ascii=ensure_ascii)
        return updated


def locked_append_jsonl(
    path: str,
    entry: dict,
    *,
    cap: int | None = None,
    lock_path: str | None = None,
    mode: int | None = 0o600,
) -> None:
    """Append one JSON line under flock and trim to `cap` lines inside the lock."""
    lpath = lock_path or lock_path_for(path)
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with file_lock(lpath, fail_closed=False):
        open_mode = mode if mode is not None else 0o666
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, open_mode)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        if mode is not None:
            with contextlib.suppress(OSError):
                os.chmod(path, mode)
        if cap is not None:
            try:
                with open(path, encoding="utf-8") as f:
                    lines = f.readlines()
            except OSError:
                return
            if len(lines) > cap:
                atomic_write(
                    path,
                    lambda f: f.writelines(lines[-cap:]),
                    mode=mode,
                )


def _sanitize_fields(fields: dict) -> dict:
    clean = {}
    for k, v in fields.items():
        if k.lower() in _REDACTED_KEYS:
            continue
        if isinstance(v, dict):
            clean[k] = _sanitize_fields(v)
        elif isinstance(v, (str, int, float, bool)) or v is None:
            clean[k] = v
        elif isinstance(v, (list, tuple)):
            clean[k] = [
                _sanitize_fields(x) if isinstance(x, dict) else x for x in v
            ]
        else:
            clean[k] = str(v)[:200]
    return clean


def _rotate_if_needed(path: str, max_bytes: int, backups: int) -> None:
    try:
        if os.path.getsize(path) < max_bytes:
            return
    except OSError:
        return
    for idx in range(backups, 0, -1):
        src = f"{path}.{idx - 1}" if idx > 1 else path
        dst = f"{path}.{idx}"
        if os.path.exists(src):
            with contextlib.suppress(OSError):
                os.replace(src, dst)


def log_event(
    component: str,
    event: str,
    *,
    level: str = "info",
    log_dir: str | None = None,
    **fields,
) -> None:
    """Append a structured JSONL event to `bridge.jsonl` with rotation.

    Best-effort: never raises and never logs tokens or message contents.
    """
    try:
        base = log_dir or bridge_dir()
        if not os.path.isdir(base):
            os.makedirs(base, exist_ok=True)
        path = os.path.join(base, "bridge.jsonl")
        record = {
            "ts": int(time.time()),
            "level": level,
            "component": component,
            "event": event,
        }
        if fields:
            record.update(_sanitize_fields(fields))
        with file_lock(lock_path_for(path), fail_closed=False):
            _rotate_if_needed(path, BRIDGE_LOG_MAX_BYTES, BRIDGE_LOG_BACKUPS)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
            with contextlib.suppress(OSError):
                os.chmod(path, 0o600)
    except Exception:
        pass


def append_poll_log(line: str, *, log_dir: str | None = None, max_lines: int = 500) -> None:
    """Append one timestamped line to `poll.log` and trim to `max_lines` under flock."""
    try:
        base = log_dir or bridge_dir()
        os.makedirs(base, exist_ok=True)
        path = os.path.join(base, "poll.log")
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
        formatted = f"[{stamp}] {line[:200]}\n"
        with file_lock(lock_path_for(path), fail_closed=False):
            with open(path, "a", encoding="utf-8") as f:
                f.write(formatted)
            with open(path, encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
            if len(lines) > max_lines:
                atomic_write(
                    path,
                    lambda f: f.writelines(lines[-max_lines:]),
                    mode=None,
                )
    except Exception:
        pass
