"""Send idempotency ledger, audit log, delivery echo tracker, quote cache, and inbound dedupe.

All RMW state files are protected by unified inter-process `flock` locks via
`store.py` while keeping exact fail-closed vs fail-open semantics:
  * `send_ledger.json`: FAIL-CLOSED (`LedgerCorrupt` / lock error aborts keyed sends).
  * `send_audit.jsonl`: best-effort locked append + cap trim (never alters send outcome).
  * `delivery_pending.json`: fail-open locked RMW (echo tracking signal only).
  * `quote_cache.json`: fail-open locked RMW (30d / 10k cap).
  * `seen_ids.json`: locked RMW, never overwrites a corrupt file.
"""
from __future__ import annotations

import contextlib
import functools
import inspect
import json
import os
import random
import sys

from .config import cfg, get_time, hook
from .store import (
    atomic_write,
    file_lock,
    json_file_readable,
    lock_path_for,
    locked_append_jsonl,
    locked_update_json,
    read_json,
)


class LedgerCorrupt(Exception):
    """Send ledger file exists but is unusable. Callers MUST fail closed."""


# ---------------------------------------------------------------------------
# Send audit log (send_audit.jsonl)
# ---------------------------------------------------------------------------

def _audit_send(
    direction,
    to_user_id,
    client_id,
    result,
    error=None,
    attempt=1,
    elapsed_ms=None,
):
    """Append one JSON line to the send audit log under flock. Never raises."""
    try:
        entry = {
            "ts": int(get_time().time()),
            "direction": direction,
            "to": to_user_id,
            "client_id": client_id,
            "result": result,
            "attempt": attempt,
        }
        if error:
            entry["error"] = error
        if elapsed_ms is not None:
            entry["elapsed_ms"] = elapsed_ms
        audit_path = cfg("SEND_AUDIT_FILE")
        locked_append_jsonl(
            audit_path,
            entry,
            cap=cfg("SEND_AUDIT_CAP"),
            mode=0o600,
        )
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Delivery echo tracking (delivery_pending.json)
# ---------------------------------------------------------------------------

def _load_delivery_pending():
    """Pending echo confirmations: {message_id: {to, client_id, at, kind}}."""
    return read_json(
        cfg("DELIVERY_PENDING_FILE"),
        default_factory=dict,
        expect_type=dict,
    )


def _record_delivery_pending(message_id, to_user_id, client_id, kind):
    """Record a sent message for async echo confirmation (locked RMW, never raises)."""
    try:
        path = cfg("DELIVERY_PENDING_FILE")
        cap = cfg("DELIVERY_PENDING_CAP")
        now = int(get_time().time())

        def _upd(pending):
            pending[str(message_id)] = {
                "to": to_user_id,
                "client_id": client_id,
                "at": now,
                "kind": kind,
            }
            if len(pending) > cap:
                oldest = sorted(
                    pending, key=lambda m: pending[m].get("at", 0)
                )[: len(pending) - cap]
                for mid in oldest:
                    del pending[mid]
            return pending

        locked_update_json(
            path,
            _upd,
            default_factory=dict,
            expect_type=dict,
            skip_if_corrupt=False,
        )
    except Exception:
        pass


def _check_delivery_pending(echo_ids, now=None):
    """Match bot echoes against pending sends under flock; emit `no_echo` audit lines."""
    now = int(now if now is not None else get_time().time())
    timeout = cfg("DELIVERY_ECHO_TIMEOUT")
    path = cfg("DELIVERY_PENDING_FILE")
    confirmed: list[str] = []
    unconfirmed: list[str] = []
    unconfirmed_entries: list[dict] = []

    try:
        with file_lock(lock_path_for(path), fail_closed=False):
            pending = _load_delivery_pending()
            if not pending:
                return [], []
            confirmed = [mid for mid in pending if mid in echo_ids]
            unconfirmed = [
                mid
                for mid, ent in pending.items()
                if mid not in echo_ids
                and now - int(ent.get("at", 0)) > timeout
            ]
            if not confirmed and not unconfirmed:
                return [], []
            for mid in unconfirmed:
                unconfirmed_entries.append(pending.get(mid) or {})
            for mid in confirmed + unconfirmed:
                pending.pop(mid, None)
            atomic_write(path, lambda f: json.dump(pending, f))
    except Exception:
        pass

    for ent in unconfirmed_entries:
        hook("_audit_send", _audit_send)(
            "delivery",
            ent.get("to") or "",
            ent.get("client_id") or "",
            "no_echo",
        )
    return confirmed, unconfirmed


# ---------------------------------------------------------------------------
# Send idempotency ledger (send_ledger.json — FAIL-CLOSED)
# ---------------------------------------------------------------------------

def _load_send_ledger():
    """key -> {client_id, at, status, result}. Missing -> {}, corrupt -> LedgerCorrupt."""
    path = cfg("SEND_LEDGER_FILE")
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        raise LedgerCorrupt(f"send ledger unreadable: {e}") from e
    if not isinstance(data, dict):
        raise LedgerCorrupt("send ledger is not an object")
    return data


def _ledger_entry_is_sent(ent) -> bool:
    if not ent:
        return False
    if ent.get("status") == "sent":
        return True
    return ent.get("status") is None and ent.get("result") == "ok"


def _ledger_entry_is_fresh(ent) -> bool:
    try:
        return int(get_time().time()) - int(ent.get("at", 0)) < cfg("SEND_LEDGER_TTL")
    except (TypeError, ValueError):
        return False


def _check_send_ledger(key):
    if not key:
        return None
    ent = hook("_load_send_ledger", _load_send_ledger)().get(key)
    if not _ledger_entry_is_sent(ent) or not _ledger_entry_is_fresh(ent):
        return None
    return ent


def _write_send_ledger(book):
    """Atomic durable ledger write; raises on failure (correctness gate)."""
    atomic_write(cfg("SEND_LEDGER_FILE"), lambda f: json.dump(book, f), fsync=True)


def _prune_send_ledger(book, now):
    return {
        k: v
        for k, v in book.items()
        if isinstance(v, dict) and _ledger_entry_is_fresh(v)
    }


@contextlib.contextmanager
def _send_ledger_lock():
    """Fail-closed re-entrant inter-process lock for keyed sends."""
    with file_lock(
        cfg("SEND_LEDGER_LOCK_FILE"),
        fail_closed=True,
        reentrant_key="send_ledger",
    ):
        yield


def _keyed_send_locked(func):
    """Decorator: keyed sends run inside `_send_ledger_lock`; lock failures abort fail-closed."""

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        try:
            bound = inspect.signature(func).bind_partial(*args, **kwargs)
            key = bound.arguments.get("key")
        except Exception:
            key = kwargs.get("key")
        if not key:
            return func(*args, **kwargs)
        lock_fn = hook("_send_ledger_lock", _send_ledger_lock)
        lock = lock_fn()
        try:
            lock.__enter__()
        except Exception as e:
            direction = {
                "cmd_send": "send",
                "cmd_proactive": "proactive",
                "cmd_send_media": "media",
                "cmd_proactive_media": "media",
            }.get(func.__name__, "send")
            to_user_id = args[0] if args else None
            hook("_audit_send", _audit_send)(
                direction, to_user_id, None, "lock_error", error=type(e).__name__
            )
            print(f"LOCK_ERROR:{e}")
            return 1
        try:
            return func(*args, **kwargs)
        finally:
            try:
                lock.__exit__(None, None, None)
            except Exception:
                pass

    return wrapper


def _resolve_send_intent(key):
    """Under ledger lock: return (client_id, already_sent), persisting intent before API call."""
    now = int(get_time().time())
    book = hook("_load_send_ledger", _load_send_ledger)()
    ent = book.get(key)
    if ent and _ledger_entry_is_fresh(ent):
        if _ledger_entry_is_sent(ent):
            return ent.get("client_id"), True
        if ent.get("status") == "intent" and ent.get("client_id"):
            return ent["client_id"], False
    client_id = f"muse-wechat-{random.randint(0, 0xFFFFFFFF):08x}"
    book = _prune_send_ledger(book, now)
    book[key] = {"client_id": client_id, "at": now, "status": "intent"}
    hook("_write_send_ledger", _write_send_ledger)(book)
    return client_id, False


def _mark_send_ledger_sent(key, client_id):
    """Flip a key's intent to 'sent' after a confirmed success."""
    now = int(get_time().time())
    book = _prune_send_ledger(hook("_load_send_ledger", _load_send_ledger)(), now)
    book[key] = {
        "client_id": client_id,
        "at": now,
        "status": "sent",
        "result": "ok",
    }
    hook("_write_send_ledger", _write_send_ledger)(book)


def _record_send_ledger(key, client_id):
    """Backwards-compatible alias for `_mark_send_ledger_sent`."""
    hook("_mark_send_ledger_sent", _mark_send_ledger_sent)(key, client_id)


# ---------------------------------------------------------------------------
# Quote cache (quote_cache.json — fail-open)
# ---------------------------------------------------------------------------

def _load_quote_cache():
    path = cfg("QUOTE_CACHE_FILE")
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {"by_id": {}, "by_svr": {}}
    except (OSError, ValueError) as e:
        print(
            f"WARNING: corrupt quote cache {path}: {e}; treating as empty",
            file=sys.stderr,
            flush=True,
        )
        return {"by_id": {}, "by_svr": {}}
    if not isinstance(data, dict):
        print(
            f"WARNING: quote cache {path} is not an object; treating as empty",
            file=sys.stderr,
            flush=True,
        )
        return {"by_id": {}, "by_svr": {}}
    by_id = data.get("by_id") if isinstance(data.get("by_id"), dict) else {}
    by_svr = data.get("by_svr") if isinstance(data.get("by_svr"), dict) else {}
    return {"by_id": by_id, "by_svr": by_svr}


def _trim_quote_cache(cache):
    now = int(get_time().time())
    ttl = cfg("QUOTE_CACHE_TTL")
    cap = cfg("QUOTE_CACHE_CAP")
    by_id = cache["by_id"]
    for mid in [
        m for m, e in by_id.items() if now - int(e.get("at", 0) or 0) > ttl
    ]:
        del by_id[mid]
    if len(by_id) > cap:
        ordered = sorted(by_id.items(), key=lambda kv: kv[1].get("at", 0))
        for mid, _ in ordered[: len(by_id) - cap]:
            del by_id[mid]
    cache["by_svr"] = {s: m for s, m in cache["by_svr"].items() if m in by_id}


def _save_quote_cache(cache):
    _trim_quote_cache(cache)
    atomic_write(
        cfg("QUOTE_CACHE_FILE"),
        lambda f: json.dump(cache, f, ensure_ascii=False),
    )


def _quote_cache_upsert(entries, svr_map=None):
    """Best-effort locked merge into quote_cache.json; never raises."""
    if not entries and not svr_map:
        return
    try:
        with file_lock(cfg("QUOTE_CACHE_LOCK_FILE"), fail_closed=False):
            cache = hook("_load_quote_cache", _load_quote_cache)()
            cache["by_id"].update(entries)
            if svr_map:
                cache["by_svr"].update(svr_map)
            _save_quote_cache(cache)
    except Exception as e:
        print(
            f"WARNING: quote cache upsert failed: {e}",
            file=sys.stderr,
            flush=True,
        )


def _quote_media_descriptor(t, item):
    if t == 2:
        return "[图片]"
    if t == 4:
        name = (item.get("file_item") or {}).get("file_name", "")
        return f"[文件：{name}]" if name else "[文件]"
    if t == 5:
        return "[视频]"
    return ""


def _quote_resolve(loaded, pending_entries, pending_svr, ref_msg):
    if not isinstance(ref_msg, dict):
        return None, None
    ref_item = ref_msg.get("message_item") or {}
    target = ref_item.get("msg_id") or ref_msg.get("msg_id")
    if not target and ref_msg.get("svr_id"):
        svr = str(ref_msg["svr_id"])
        target = (pending_svr or {}).get(svr) or (loaded.get("by_svr") or {}).get(svr)
    entry = None
    if target:
        entry = (pending_entries or {}).get(str(target)) or (
            loaded.get("by_id") or {}
        ).get(str(target))
    fragment = None
    partial = ref_msg.get("partial_text") or {}
    start, end = partial.get("start"), partial.get("end")
    if start or end:
        fragment = {"start": start, "end": end}
    return entry, fragment


# ---------------------------------------------------------------------------
# Inbound dedupe (seen_ids.json — locked RMW)
# ---------------------------------------------------------------------------

def load_seen():
    return read_json(
        cfg("SEEN_FILE"), default_factory=list, expect_type=list
    )


def save_seen(ids, keep=None):
    if keep is None:
        keep = cfg("SEEN_CAP")
    os.makedirs(cfg("BRIDGE"), exist_ok=True)
    atomic_write(cfg("SEEN_FILE"), lambda f: json.dump(ids[-keep:], f))


def filter_seen(raw_msgs):
    seen_set = set(hook("load_seen", load_seen)())
    kept, new_ids = [], []
    for m in raw_msgs:
        mid = m.get("message_id")
        if mid is not None:
            mid = str(mid)
            if mid in seen_set:
                continue
            seen_set.add(mid)
            new_ids.append(mid)
        kept.append(m)
    return kept, new_ids


def mark_seen(ids):
    """Persist message ids as delivered under flock without overwriting corrupt files."""
    if not ids:
        return
    seen_path = cfg("SEEN_FILE")
    with file_lock(lock_path_for(seen_path), fail_closed=False):
        seen = hook("load_seen", load_seen)()
        have = set(seen)
        merged = seen + [i for i in (str(x) for x in ids) if i not in have]
        if len(merged) != len(seen) and json_file_readable(seen_path):
            hook("save_seen", save_seen)(
                merged, keep=max(cfg("SEEN_CAP"), len(ids))
            )
