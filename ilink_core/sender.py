"""Unified outbound message pipeline (text, proactive, media, proactive-media).

Consolidates the 4 outbound paths into shared helpers while guaranteeing:
  * R-05: `cmd_proactive_media` uses `_proactive_needs_tokenless_retry`
    (catching `ret == -2` / `"prepare failed"` with `code == 0`), matching
    `cmd_proactive`.
  * R-06: input validation (empty/flag text, file size/readability, cached
    context_token) runs BEFORE persisting a new ledger intent, while a
    corrupt or already-sent ledger still short-circuits/aborts immediately.
  * R-10: streams media uploads from disk when `_upload_media` is not mocked.
  * Thread-safe in-process delivery (`send_text_inprocess`) for multi-threaded
    `daemon.py` without mutating global `sys.stdout`.
"""
from __future__ import annotations

import os
import random
import sys

from .config import cfg, get_time, hook
from .ledger import (
    LedgerCorrupt,
    _audit_send,
    _keyed_send_locked,
    _ledger_entry_is_fresh,
    _ledger_entry_is_sent,
    _load_send_ledger,
    _mark_send_ledger_sent,
    _quote_cache_upsert,
    _record_delivery_pending,
    _resolve_send_intent,
    _send_ledger_lock,
)
from .media import _media_item, _upload_media, _upload_media_file
from .protocol import (
    _clear_token_stale,
    _report_token_status,
    evaluate_token_stale,
    load_contacts,
    load_session,
)
from .transport import api


def _send_item_raw(
    to_user_id: str,
    context_token: str | None,
    item: dict,
    token: str,
    client_id: str | None = None,
) -> dict:
    """Low-level `sendmessage` call for any MessageItem."""
    if client_id is None:
        client_id = f"muse-wechat-{random.randint(0, 0xFFFFFFFF):08x}"
    body = {
        "msg": {
            "from_user_id": "",
            "to_user_id": to_user_id,
            "client_id": client_id,
            "message_type": 2,
            "message_state": 2,
            "item_list": [item],
        },
        "base_info": {"channel_version": cfg("CHANNEL_VERSION")},
    }
    if context_token:
        body["msg"]["context_token"] = context_token
    return hook("api", api)(
        "POST", "ilink/bot/sendmessage", body, token=token, timeout=40
    )


def _send_raw(
    to_user_id: str,
    context_token: str | None,
    text: str,
    token: str,
    client_id: str | None = None,
) -> dict:
    return _send_item_raw(
        to_user_id,
        context_token,
        {"type": 1, "text_item": {"text": text}},
        token,
        client_id=client_id,
    )


def _classify_send_response(data: dict, require_message_id: bool = False) -> str:
    """Shared outcome rule: 'ok' | 'token_expired' | 'app_error'."""
    code = data.get("code", 0)
    if code == -14:
        return "token_expired"
    if code != 0:
        return "app_error"
    if require_message_id and not data.get("message_id"):
        return "app_error"
    return "ok"


def _proactive_needs_tokenless_retry(
    data: dict, require_message_id: bool = False
) -> bool:
    """Retry-without-token predicate for proactive text and media sends."""
    if _classify_send_response(data, require_message_id) != "ok":
        return True
    if data.get("ret") == -2:
        return True
    return "prepare failed" in str(data.get("errmsg", ""))


def _validate_send_text(text) -> str | None:
    """Guard against empty or CLI-flag-like text (2026-10-27 `--key` incident)."""
    if text is None or text.strip() == "":
        return "SEND_TEXT_EMPTY"
    if text.strip().startswith("--"):
        return "SEND_TEXT_LOOKS_LIKE_FLAG"
    return None


def _emit_token_status(emit) -> int:
    if emit is print:
        return _report_token_status()
    marker = evaluate_token_stale()
    emit(marker)
    return 3 if marker == "TOKEN_STALE" else 2


def _precheck_ledger_read_only(
    key: str | None, direction: str, to_user_id: str, emit=print
) -> tuple[str | None, int | None]:
    """Read-only check under ledger lock: fail closed on corrupt ledger or short-circuit sent."""
    if not key:
        return None, None
    try:
        book = hook("_load_send_ledger", _load_send_ledger)()
    except LedgerCorrupt as e:
        hook("_audit_send", _audit_send)(
            direction, to_user_id, None, "ledger_error", error=type(e).__name__
        )
        emit(f"LEDGER_CORRUPT:{e}")
        return "error", 1
    except Exception as e:
        hook("_audit_send", _audit_send)(
            direction, to_user_id, None, "ledger_error", error=type(e).__name__
        )
        emit(f"LEDGER_ERROR:{e}")
        return "error", 1
    ent = book.get(key)
    if ent and _ledger_entry_is_fresh(ent) and _ledger_entry_is_sent(ent):
        emit("SEND_ALREADY_SENT")
        return "already_sent", 0
    return None, None


def _acquire_send_client_id(
    key: str | None, direction: str, to_user_id: str, emit=print
) -> tuple[str | None, int | None]:
    """Persist intent and obtain stable client_id (after inputs have been validated)."""
    if not key:
        return f"muse-wechat-{random.randint(0, 0xFFFFFFFF):08x}", None
    try:
        client_id, already_sent = _resolve_send_intent(key)
    except LedgerCorrupt as e:
        hook("_audit_send", _audit_send)(
            direction, to_user_id, None, "ledger_error", error=type(e).__name__
        )
        emit(f"LEDGER_CORRUPT:{e}")
        return None, 1
    except Exception as e:
        hook("_audit_send", _audit_send)(
            direction, to_user_id, None, "ledger_error", error=type(e).__name__
        )
        emit(f"LEDGER_ERROR:{e}")
        return None, 1
    if already_sent:
        emit("SEND_ALREADY_SENT")
        return None, 0
    return client_id, None


def _finalize_send_success(
    *,
    key: str | None,
    direction: str,
    to_user_id: str,
    client_id: str,
    data_resp: dict,
    quote_entry: dict,
    delivery_kind: str,
    ok_marker: str,
    attempt: int = 1,
    emit=print,
) -> int:
    if key:
        try:
            hook("_mark_send_ledger_sent", _mark_send_ledger_sent)(key, client_id)
        except Exception as e:
            hook("_audit_send", _audit_send)(
                direction,
                to_user_id,
                client_id,
                "ledger_error",
                error=type(e).__name__,
                attempt=attempt,
            )
            emit(f"LEDGER_WRITE_FAILED:{e}")
            return 1
    if data_resp.get("message_id"):
        hook("_quote_cache_upsert", _quote_cache_upsert)(
            {str(data_resp["message_id"]): quote_entry}
        )
        _record_delivery_pending(
            str(data_resp["message_id"]), to_user_id, client_id, delivery_kind
        )
    _clear_token_stale()
    emit(ok_marker)
    return 0


def _validate_media_file(path: str, emit=print) -> tuple[bool, int]:
    """Check file existence, MEDIA_MAX_BYTES cap, and readability before touching ledger."""
    max_bytes = cfg("MEDIA_MAX_BYTES")
    try:
        if os.path.getsize(path) > max_bytes:
            emit(
                f"MEDIA_TOO_LARGE:{os.path.basename(path)} exceeds "
                f"{max_bytes} bytes, refusing to read it fully into memory"
            )
            return False, 1
    except OSError as e:
        emit(f"MEDIA_READ_ERROR:{e}")
        return False, 1
    try:
        with open(path, "rb"):
            pass
    except Exception as e:
        emit(f"MEDIA_READ_ERROR:{e}")
        return False, 1
    return True, 0


def _upload_from_path(to_user_id: str, path: str, media_type: int, token: str) -> dict:
    """Stream-upload from disk when `_upload_media` is unpatched; honor test mocks otherwise."""
    upload_fn = hook("_upload_media", _upload_media)
    if upload_fn is _upload_media:
        return _upload_media_file(to_user_id, path, media_type, token)
    with open(path, "rb") as f:
        data = f.read()
    return upload_fn(to_user_id, data, media_type, token)


def _run_proactive_delivery(
    *,
    direction: str,
    to_user_id: str,
    client_id: str,
    key: str | None,
    first_call,
    fallback_call,
    quote_entry_factory,
    delivery_kind: str,
    announce_retry: bool = False,
    emit=print,
) -> int:
    """Shared proactive attempt + tokenless fallback retry engine (R-05)."""
    time_mod = get_time()
    try:
        t0 = time_mod.time()
        data_resp = first_call()
    except Exception as e:
        hook("_audit_send", _audit_send)(
            direction,
            to_user_id,
            client_id,
            "exception",
            error=type(e).__name__,
            attempt=1,
        )
        emit(f"SEND_ERROR:{e}")
        return 1

    retry = _proactive_needs_tokenless_retry(data_resp, require_message_id=True)
    hook("_audit_send", _audit_send)(
        direction,
        to_user_id,
        client_id,
        "app_error" if retry else "ok",
        elapsed_ms=int((time_mod.time() - t0) * 1000),
        attempt=1,
    )
    if _classify_send_response(data_resp, require_message_id=True) == "token_expired":
        return _emit_token_status(emit)

    if retry:
        if announce_retry:
            msg = f"RETRY_WITHOUT_TOKEN:{str(data_resp.get('errmsg', ''))[:80]}"
            if emit is print:
                print(msg, flush=True)
            else:
                emit(msg)
        try:
            t0 = time_mod.time()
            data_resp = fallback_call()
        except Exception as e:
            hook("_audit_send", _audit_send)(
                direction,
                to_user_id,
                client_id,
                "exception",
                error=type(e).__name__,
                attempt=2,
            )
            emit(f"SEND_ERROR:{e}")
            return 1
        outcome2 = _classify_send_response(data_resp, require_message_id=True)
        hook("_audit_send", _audit_send)(
            direction,
            to_user_id,
            client_id,
            "ok" if outcome2 == "ok" else "app_error",
            elapsed_ms=int((time_mod.time() - t0) * 1000),
            attempt=2,
        )
        if outcome2 == "token_expired":
            return _emit_token_status(emit)
        if outcome2 != "ok":
            emit(f"PROACTIVE_FAILED:{str(data_resp)[:200]}")
            return 1

    return _finalize_send_success(
        key=key,
        direction=direction,
        to_user_id=to_user_id,
        client_id=client_id,
        data_resp=data_resp,
        quote_entry=quote_entry_factory(int(time_mod.time())),
        delivery_kind=delivery_kind,
        ok_marker="PROACTIVE_OK",
        emit=emit,
    )


def _send_text_core(
    to_user_id,
    context_token,
    text,
    *,
    key=None,
    allow_stdin: bool = True,
    emit=print,
) -> int:
    s = hook("load_session", load_session)()
    token = s.get("bot_token")
    if not token:
        emit("NO_TOKEN")
        return 1
    if allow_stdin and text == "-":
        text = sys.stdin.read()
    text_err = _validate_send_text(text)
    if text_err:
        hook("_audit_send", _audit_send)(
            "send", to_user_id, None, "refused", error=text_err
        )
        emit(f"{text_err}: refusing to send empty or flag-like text")
        return 1

    client_id, early = _acquire_send_client_id(key, "send", to_user_id, emit=emit)
    if early is not None:
        return early

    time_mod = get_time()
    send_raw_fn = hook("_send_raw", _send_raw)
    for attempt in (1, 2):
        try:
            t0 = time_mod.time()
            data = send_raw_fn(
                to_user_id, context_token, text, token, client_id=client_id
            )
        except Exception as e:
            hook("_audit_send", _audit_send)(
                "send",
                to_user_id,
                client_id,
                "exception",
                error=type(e).__name__,
                attempt=attempt,
            )
            if attempt == 1:
                time_mod.sleep(5)
                continue
            emit(f"SEND_ERROR:{e}")
            return 1
        outcome = _classify_send_response(data, require_message_id=True)
        hook("_audit_send", _audit_send)(
            "send",
            to_user_id,
            client_id,
            "ok" if outcome == "ok" else "app_error",
            elapsed_ms=int((time_mod.time() - t0) * 1000),
            attempt=attempt,
        )
        if outcome == "token_expired":
            return _emit_token_status(emit)
        if outcome != "ok":
            emit(f"SEND_FAILED:{str(data)[:200]}")
            return 1
        return _finalize_send_success(
            key=key,
            direction="send",
            to_user_id=to_user_id,
            client_id=client_id,
            data_resp=data,
            quote_entry={
                "text": text,
                "kind": "text",
                "from": "bot",
                "at": int(time_mod.time()),
            },
            delivery_kind="text",
            ok_marker="SEND_OK",
            attempt=attempt,
            emit=emit,
        )
    return 1


def send_text_inprocess(
    to_user_id: str,
    context_token: str | None,
    text: str,
    *,
    key: str | None = None,
) -> tuple[int, str]:
    """Thread-safe in-process text send (never mutates global `sys.stdout`)."""
    lines: list[str] = []
    if not key:
        rc = _send_text_core(
            to_user_id,
            context_token,
            text,
            key=None,
            allow_stdin=False,
            emit=lines.append,
        )
        return rc, "\n".join(lines)

    lock_fn = hook("_send_ledger_lock", _send_ledger_lock)
    lock = lock_fn()
    try:
        lock.__enter__()
    except Exception as e:
        hook("_audit_send", _audit_send)(
            "send", to_user_id, None, "lock_error", error=type(e).__name__
        )
        return 1, f"LOCK_ERROR:{e}"
    try:
        rc = _send_text_core(
            to_user_id,
            context_token,
            text,
            key=key,
            allow_stdin=False,
            emit=lines.append,
        )
        return rc, "\n".join(lines)
    finally:
        try:
            lock.__exit__(None, None, None)
        except Exception:
            pass


@_keyed_send_locked
def cmd_send(to_user_id, context_token, text, key=None) -> int:
    """Send text reply; network exceptions retry once with the same client_id."""
    return _send_text_core(
        to_user_id, context_token, text, key=key, allow_stdin=True, emit=print
    )


@_keyed_send_locked
def cmd_proactive(to_user_id, text, key=None) -> int:
    """Proactive text push using cached context_token with tokenless retry fallback."""
    s = hook("load_session", load_session)()
    token = s.get("bot_token")
    if not token:
        print("NO_TOKEN")
        return 1
    if text == "-":
        text = sys.stdin.read()
    text_err = _validate_send_text(text)
    if text_err:
        hook("_audit_send", _audit_send)(
            "proactive", to_user_id, None, "refused", error=text_err
        )
        print(f"{text_err}: refusing to send empty or flag-like text")
        return 1

    _, early = _precheck_ledger_read_only(key, "proactive", to_user_id)
    if early is not None:
        return early

    contacts = hook("load_contacts", load_contacts)()
    ctx = (contacts.get(to_user_id) or {}).get("context_token")
    if not ctx:
        print("NO_CONTEXT_TOKEN")
        return 1

    client_id, early = _acquire_send_client_id(key, "proactive", to_user_id)
    if early is not None:
        return early

    send_raw_fn = hook("_send_raw", _send_raw)
    return _run_proactive_delivery(
        direction="proactive",
        to_user_id=to_user_id,
        client_id=client_id,
        key=key,
        first_call=lambda: send_raw_fn(to_user_id, ctx, text, token, client_id=client_id),
        fallback_call=lambda: send_raw_fn(to_user_id, None, text, token, client_id=client_id),
        quote_entry_factory=lambda now_ts: {
            "text": text,
            "kind": "text",
            "from": "bot",
            "at": now_ts,
        },
        delivery_kind="text",
        announce_retry=True,
    )


@_keyed_send_locked
def cmd_send_media(
    to_user_id, context_token, path, media_type, playtime_ms=0, key=None
) -> int:
    """Send image/video/file/voice reply (requires context_token)."""
    s = hook("load_session", load_session)()
    token = s.get("bot_token")
    if not token:
        print("NO_TOKEN")
        return 1

    # Fail closed on corrupt/already-sent ledger BEFORE file access,
    # then validate media BEFORE persisting any new ledger intent (R-06).
    _, early = _precheck_ledger_read_only(key, "media", to_user_id)
    if early is not None:
        return early

    ok_file, err_code = _validate_media_file(path)
    if not ok_file:
        return err_code

    client_id, early = _acquire_send_client_id(key, "media", to_user_id)
    if early is not None:
        return early

    time_mod = get_time()
    try:
        up = _upload_from_path(to_user_id, path, media_type, token)
        item = _media_item(path, up, media_type, playtime_ms)
        t0 = time_mod.time()
        data_resp = _send_item_raw(
            to_user_id, context_token, item, token, client_id=client_id
        )
    except Exception as e:
        hook("_audit_send", _audit_send)(
            "media", to_user_id, client_id, "exception", error=type(e).__name__
        )
        print(f"SEND_ERROR:{e}")
        return 1

    outcome = _classify_send_response(data_resp, require_message_id=True)
    hook("_audit_send", _audit_send)(
        "media",
        to_user_id,
        client_id,
        "ok" if outcome == "ok" else "app_error",
        elapsed_ms=int((time_mod.time() - t0) * 1000),
    )
    if outcome == "token_expired":
        return _report_token_status()
    if outcome != "ok":
        print(f"SEND_FAILED:{str(data_resp)[:200]}")
        return 1

    return _finalize_send_success(
        key=key,
        direction="media",
        to_user_id=to_user_id,
        client_id=client_id,
        data_resp=data_resp,
        quote_entry={
            "text": os.path.basename(path),
            "kind": cfg("ITEM_TYPE_NAMES").get(media_type, "file"),
            "from": "bot",
            "at": int(time_mod.time()),
            "media_path": path,
        },
        delivery_kind="media",
        ok_marker="SEND_OK",
    )


@_keyed_send_locked
def cmd_proactive_media(
    to_user_id, path, media_type, playtime_ms=0, key=None
) -> int:
    """Proactive image/video/file/voice push with full tokenless retry parity (R-05)."""
    s = hook("load_session", load_session)()
    token = s.get("bot_token")
    if not token:
        print("NO_TOKEN")
        return 1

    _, early = _precheck_ledger_read_only(key, "media", to_user_id)
    if early is not None:
        return early

    contacts = hook("load_contacts", load_contacts)()
    ctx = (contacts.get(to_user_id) or {}).get("context_token")
    if not ctx:
        print("NO_CONTEXT_TOKEN")
        return 1

    ok_file, err_code = _validate_media_file(path)
    if not ok_file:
        return err_code

    client_id, early = _acquire_send_client_id(key, "media", to_user_id)
    if early is not None:
        return early

    holder: dict[str, dict] = {}

    def _first():
        up = _upload_from_path(to_user_id, path, media_type, token)
        item = _media_item(path, up, media_type, playtime_ms)
        holder["item"] = item
        return _send_item_raw(to_user_id, ctx, item, token, client_id=client_id)

    def _fallback():
        return _send_item_raw(to_user_id, None, holder["item"], token, client_id=client_id)

    return _run_proactive_delivery(
        direction="media",
        to_user_id=to_user_id,
        client_id=client_id,
        key=key,
        first_call=_first,
        fallback_call=_fallback,
        quote_entry_factory=lambda now_ts: {
            "text": os.path.basename(path),
            "kind": cfg("ITEM_TYPE_NAMES").get(media_type, "file"),
            "from": "bot",
            "at": now_ts,
            "media_path": path,
        },
        delivery_kind="media",
        announce_retry=False,
    )
