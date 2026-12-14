"""iLink protocol operations: session, contacts, owner allowlist, QR login, bind, poll/commit, typing.

All shared JSON state updates (`session.json`, `contacts.json`, `unknown_senders.json`)
run under unified inter-process `flock` locks via `store.py`, closing the R-01/R-04
concurrent overwrite windows while preserving corrupt-file writeback protection.
"""
from __future__ import annotations

import base64
import json
import os
import random
import re
import sys
import urllib.request
from urllib.parse import quote

from .config import cfg, get_time, hook
from .ledger import (
    _check_delivery_pending,
    _load_quote_cache,
    _quote_cache_upsert,
    _quote_media_descriptor,
    _quote_resolve,
    filter_seen,
    mark_seen,
)
from .media import download_media_item
from .store import (
    atomic_write,
    file_lock,
    json_file_readable,
    lock_path_for,
    log_event,
    read_json,
    save_json_atomic,
)
from .transport import api


# ---------------------------------------------------------------------------
# Session & Contacts (locked RMW)
# ---------------------------------------------------------------------------

def load_session() -> dict:
    return read_json(
        cfg("SESSION_FILE"),
        default_factory=dict,
        expect_type=dict,
        warn_label="session file",
    )


def save_session(s: dict) -> None:
    os.makedirs(cfg("BRIDGE"), exist_ok=True)
    atomic_write(cfg("SESSION_FILE"), lambda f: json.dump(s, f), fsync=True)


def _update_session_locked(updater) -> bool:
    """Update `session.json` under flock without clobbering a corrupt file."""
    path = cfg("SESSION_FILE")
    with file_lock(lock_path_for(path), fail_closed=False):
        if not json_file_readable(path):
            return False
        s = hook("load_session", load_session)()
        changed = updater(s)
        if changed is False:
            return False
        hook("save_session", save_session)(s)
        return True


def load_contacts() -> dict:
    return read_json(
        cfg("CONTACTS_FILE"),
        default_factory=dict,
        expect_type=dict,
        warn_label="contacts file",
    )


def save_contacts(c: dict) -> None:
    os.makedirs(cfg("BRIDGE"), exist_ok=True)
    atomic_write(cfg("CONTACTS_FILE"), lambda f: json.dump(c, f))


def _merge_contacts_locked(updates: dict[str, dict]) -> None:
    """Merge per-user contact field updates under flock (fixes R-01 poll/typing race)."""
    if not updates:
        return
    path = cfg("CONTACTS_FILE")
    with file_lock(lock_path_for(path), fail_closed=False):
        if not json_file_readable(path):
            return
        contacts = hook("load_contacts", load_contacts)()
        for uid, fields in updates.items():
            contacts.setdefault(uid, {}).update(fields)
        hook("save_contacts", save_contacts)(contacts)


# ---------------------------------------------------------------------------
# Owner allowlist & unknown sender approval queue
# ---------------------------------------------------------------------------

def _owner_path() -> str:
    return os.path.join(cfg("BRIDGE"), "owner.json")


def _bind_state_path() -> str:
    return os.path.join(cfg("BRIDGE"), "bind_state.json")


def _bind_lock_path() -> str:
    return os.path.join(cfg("BRIDGE"), "bind.lock")


def load_owner_ids() -> set[str]:
    """Allowlisted owner account IDs (deny-by-default when missing/empty)."""
    data = read_json(_owner_path(), default_factory=dict, expect_type=dict)
    ids = list(data.get("owner_ids") or [])
    if data.get("owner_id"):
        ids.append(data["owner_id"])
    return {str(i) for i in ids if i}


def load_primary_owner() -> str | None:
    data = read_json(_owner_path(), default_factory=dict, expect_type=dict)
    owner = data.get("owner_id")
    if owner:
        return str(owner)
    owners = hook("load_owner_ids", load_owner_ids)()
    return sorted(owners)[0] if owners else None


def save_owner(owner_id: str) -> None:
    save_json_atomic(
        _owner_path(), {"owner_id": owner_id, "owner_ids": [owner_id]}, fsync=True
    )


def note_unknown_sender(from_id: str) -> None:
    """Record a turned-away sender under flock, capped at 100 entries."""
    path = os.path.join(cfg("BRIDGE"), "unknown_senders.json")
    now = int(get_time().time())
    with file_lock(lock_path_for(path), fail_closed=False):
        if not json_file_readable(path):
            return
        book = read_json(path, default_factory=dict, expect_type=dict)
        ent = book.get(from_id) or {"first_seen": now, "count": 0}
        ent["last_seen"] = now
        ent["count"] = ent.get("count", 0) + 1
        book[from_id] = ent
        if len(book) > 100:
            book = dict(
                sorted(book.items(), key=lambda kv: kv[1].get("last_seen", 0))[-100:]
            )
        atomic_write(path, lambda f: json.dump(book, f))


# ---------------------------------------------------------------------------
# First-owner binding
# ---------------------------------------------------------------------------

def load_bind_state() -> dict:
    return read_json(_bind_state_path(), default_factory=dict, expect_type=dict)


def save_bind_state(state: dict) -> None:
    save_json_atomic(_bind_state_path(), state)


def clear_bind_state() -> None:
    try:
        os.remove(_bind_state_path())
    except FileNotFoundError:
        pass


def _bind_lock_token() -> str:
    return f"{os.getpid()}-{random.randint(0, 0xFFFFFFFF):08x}"


def _acquire_bind_lock():
    path = hook("_bind_lock_path", _bind_lock_path)()
    time_mod = get_time()
    for _ in range(2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            try:
                if time_mod.time() - os.path.getmtime(path) > 900:
                    try:
                        with open(path, encoding="utf-8") as f:
                            old = json.load(f)
                        pid = old.get("pid")
                    except Exception:
                        pid = None
                    alive = False
                    if pid:
                        try:
                            os.kill(pid, 0)
                            alive = True
                        except OSError:
                            alive = False
                    if not alive:
                        os.remove(path)
                        continue
            except FileNotFoundError:
                continue
            return None
        token = _bind_lock_token()
        os.write(
            fd,
            json.dumps(
                {"pid": os.getpid(), "token": token, "started_at": int(time_mod.time())}
            ).encode("utf-8"),
        )
        return (fd, token)
    return None


def _release_bind_lock(lock) -> None:
    if isinstance(lock, tuple):
        fd, token = lock
    else:
        fd, token = lock, None
    try:
        os.close(fd)
    except Exception:
        pass
    try:
        path = hook("_bind_lock_path", _bind_lock_path)()
        if token is not None:
            with open(path, encoding="utf-8") as f:
                current = json.load(f)
            if current.get("token") != token:
                return
        os.remove(path)
    except (FileNotFoundError, ValueError, OSError):
        pass


def _send_welcome_segment(to_user_id, context_token, text, token, client_id):
    from .sender import _classify_send_response, _send_raw

    send_raw = hook("_send_raw", _send_raw)
    time_mod = get_time()
    for attempt in (1, 2):
        try:
            data = send_raw(to_user_id, context_token, text, token, client_id=client_id)
        except Exception as e:
            if attempt == 1:
                time_mod.sleep(1)
                continue
            print(f"BIND_SEND_ERROR:{e}", file=sys.stderr, flush=True)
            return False, None
        outcome = _classify_send_response(data, require_message_id=True)
        if outcome == "ok":
            return True, 0
        if outcome == "token_expired":
            return False, -14
        return False, data.get("code", 0)
    return False, None


def _deliver_pending_welcome(token: str) -> int:
    from .updater import _write_subscribe_ask

    state = load_bind_state()
    owner_id = state.get("owner_id")
    if not owner_id:
        print("BIND_STATE_INVALID")
        return 1
    ctx = state.get("context_token")
    if not ctx:
        print("BIND_NO_CONTEXT_TOKEN")
        return 1
    claim = str(state.get("claim_id") or state.get("claimed_at") or "bind")
    sent = int(state.get("welcome_sent") or 0)
    welcome_messages = cfg("WELCOME_MESSAGES")
    send_seg = hook("_send_welcome_segment", _send_welcome_segment)
    while sent < len(welcome_messages):
        client_id = f"muse-wechat-bind-{claim}-{sent}"
        ok, code = send_seg(owner_id, ctx, welcome_messages[sent], token, client_id)
        if code == -14:
            print("TOKEN_EXPIRED")
            return 2
        if not ok:
            print(f"BIND_WELCOME_FAILED:{sent + 1}")
            return 1
        sent += 1
        state["welcome_sent"] = sent
        save_bind_state(state)
    commit = state.get("commit") or {}
    if commit.get("cursor"):
        _update_session_locked(lambda s: s.__setitem__("cursor", commit["cursor"]))
    mark_seen(commit.get("ids") or [])
    hook("_write_subscribe_ask", _write_subscribe_ask)(owner_id)
    clear_bind_state()
    log_event("bind", "bound", owner_id=owner_id)
    print(f"BIND_OK:{owner_id}")
    return 0


def cmd_bind(wait_secs=None) -> int:
    if wait_secs is None:
        wait_secs = cfg("BIND_DEFAULT_SECONDS")
    owners = hook("load_owner_ids", load_owner_ids)()
    if owners and not load_bind_state():
        print(f"ALREADY_BOUND:{sorted(owners)[0]}")
        return 0
    lock = hook("_acquire_bind_lock", _acquire_bind_lock)()
    if lock is None:
        print("BIND_IN_PROGRESS")
        return 4
    try:
        owners = hook("load_owner_ids", load_owner_ids)()
        state = load_bind_state()
        s = hook("load_session", load_session)()
        token = s.get("bot_token")
        if not token:
            print("NO_TOKEN")
            return 1
        if state and state.get("owner_id") in owners:
            return _deliver_pending_welcome(token)
        if owners:
            clear_bind_state()
            print(f"ALREADY_BOUND:{sorted(owners)[0]}")
            return 0
        if state:
            clear_bind_state()

        time_mod = get_time()
        wait_secs = max(0, int(wait_secs))
        print(f"BIND_WAITING:{wait_secs}", flush=True)
        deadline = time_mod.time() + wait_secs
        buf = s.get("cursor", "")
        api_fn = hook("api", api)
        while time_mod.time() < deadline:
            try:
                data = api_fn(
                    "POST",
                    "ilink/bot/getupdates",
                    {
                        "get_updates_buf": buf,
                        "base_info": {"channel_version": cfg("CHANNEL_VERSION")},
                    },
                    token=token,
                    timeout=40,
                )
            except Exception as e:
                print(f"BIND_ERROR:{e}", file=sys.stderr, flush=True)
                time_mod.sleep(min(2, max(0, deadline - time_mod.time())))
                continue
            if data.get("code") == -14:
                print("TOKEN_EXPIRED")
                return 2
            new_buf = data.get("get_updates_buf") or buf
            fresh, new_ids = filter_seen(data.get("msgs") or [])
            winner = None
            winner_ctx = None
            for m in fresh:
                if m.get("message_type") != 1:
                    continue
                sender = m.get("from_user_id")
                if not sender:
                    continue
                if winner is None:
                    winner = sender
                    winner_ctx = m.get("context_token")
                elif sender == winner:
                    winner_ctx = m.get("context_token") or winner_ctx
                else:
                    note_unknown_sender(sender)
            if winner is None:
                if new_buf != buf or new_ids:
                    if new_buf:
                        _update_session_locked(
                            lambda sess: sess.__setitem__("cursor", new_buf)
                        )
                    mark_seen(new_ids)
                    buf = new_buf
                continue
            save_owner(winner)
            if winner_ctx:
                _merge_contacts_locked(
                    {
                        winner: {
                            "context_token": winner_ctx,
                            "updated_at": int(time_mod.time()),
                        }
                    }
                )
            source_id = next(
                (
                    str(m.get("message_id"))
                    for m in fresh
                    if m.get("from_user_id") == winner
                    and m.get("message_id") is not None
                ),
                str(int(time_mod.time())),
            )
            save_bind_state(
                {
                    "owner_id": winner,
                    "context_token": winner_ctx,
                    "claim_id": source_id,
                    "claimed_at": int(time_mod.time()),
                    "welcome_sent": 0,
                    "commit": {"cursor": new_buf, "ids": new_ids},
                }
            )
            return _deliver_pending_welcome(token)
        print("BIND_TIMEOUT")
        return 3
    finally:
        hook("_release_bind_lock", _release_bind_lock)(lock)


# ---------------------------------------------------------------------------
# QR Login
# ---------------------------------------------------------------------------

def _fetch_qrcode() -> dict:
    return hook("api", api)("GET", "ilink/bot/get_bot_qrcode?bot_type=3")


def _print_qrcode(data: dict) -> str:
    qrcode = data["qrcode"]
    img = data.get("qrcode_img_content", "")
    if img.startswith("data:image/"):
        header, b64 = img.split(",", 1)
        m = re.search(r"data:image/(\w+)", header)
        ext = m.group(1) if m else "png"
        bridge = cfg("BRIDGE")
        path = os.path.join(bridge, f"qrcode.{ext}")
        os.makedirs(bridge, exist_ok=True)
        with open(path, "wb") as f:
            f.write(base64.b64decode(b64))
        print(f"QR_IMAGE:{path}")
    elif img.startswith("http"):
        print(f"QR_URL:{img}")
    print(f"QR_CODE:{qrcode}")
    return qrcode


def cmd_qrcode() -> None:
    hook("_print_qrcode", _print_qrcode)(hook("_fetch_qrcode", _fetch_qrcode)())


def _save_login_session(st: dict) -> None:
    now = int(get_time().time())
    path = cfg("SESSION_FILE")
    with file_lock(lock_path_for(path), fail_closed=False):
        s = hook("load_session", load_session)()
        s["bot_token"] = st["bot_token"]
        s["baseurl"] = st.get("baseurl", "")
        s["login_at"] = now
        hook("save_session", save_session)(s)
    log_event("auth", "login_ok")


def _follow_login_redirect(redirect: str) -> dict:
    try:
        if redirect.startswith("http"):
            req = urllib.request.Request(redirect, method="GET")
            with urllib.request.urlopen(req, timeout=35) as resp:
                return json.loads(resp.read().decode("utf-8"))
        return hook("api", api)("GET", redirect, timeout=35)
    except Exception:
        return {}


def cmd_login(qrcode: str, wait_secs: int = 300) -> int:
    time_mod = get_time()
    deadline = time_mod.time() + wait_secs
    refreshes = 0
    verify_code = None
    api_fn = hook("api", api)
    while time_mod.time() < deadline:
        try:
            url = f"ilink/bot/get_qrcode_status?qrcode={quote(str(qrcode), safe='')}"
            if verify_code:
                url += f"&verify_code={quote(str(verify_code), safe='')}"
            st = api_fn("GET", url, timeout=35)
        except Exception as e:
            print(f"STATUS_ERROR:{e}", flush=True)
            time_mod.sleep(3)
            continue
        status = st.get("status")
        print(f"SCAN_STATUS:{status}", flush=True)
        if status == "confirmed":
            _save_login_session(st)
            print("LOGIN_OK")
            return 0
        if status == "binded" or st.get("binded_redirect"):
            if st.get("bot_token"):
                _save_login_session(st)
                print("LOGIN_OK")
                return 0
            print("LOGIN_FAILED:binded_no_token")
            return 1
        redirect = st.get("redirect") or st.get("redirect_url")
        if redirect:
            print(f"LOGIN_REDIRECT:{redirect}", flush=True)
            followed = _follow_login_redirect(redirect)
            if (
                isinstance(followed, dict)
                and followed.get("status") == "confirmed"
                and followed.get("bot_token")
            ):
                _save_login_session(followed)
                print("LOGIN_OK")
                return 0
            time_mod.sleep(2)
            continue
        if (
            status in ("need_verify", "verify", "verify_code")
            or st.get("verify_url")
            or st.get("need_verify_code")
        ):
            if st.get("verify_url"):
                print(f"VERIFY_URL:{st['verify_url']}", flush=True)
            if st.get("need_verify_code") or status == "verify_code":
                try:
                    print(
                        "VERIFY_CODE_REQUIRED: type the code and press Enter",
                        flush=True,
                    )
                    code = sys.stdin.readline().strip()
                except Exception:
                    code = ""
                verify_code = code or None
            time_mod.sleep(2)
            continue
        if status == "expired":
            if refreshes >= 3:
                print("LOGIN_FAILED:expired")
                return 1
            refreshes += 1
            try:
                data = hook("_fetch_qrcode", _fetch_qrcode)()
            except Exception as e:
                print(f"QR_REFRESH_ERROR:{e}", flush=True)
                return 1
            qrcode = hook("_print_qrcode", _print_qrcode)(data)
            continue
        if status == "canceled":
            print(f"LOGIN_FAILED:{status}")
            return 1
        time_mod.sleep(2)
    print("LOGIN_TIMEOUT")
    return 1


# ---------------------------------------------------------------------------
# Token stale backoff
# ---------------------------------------------------------------------------

def _note_token_stale() -> int:
    now = int(get_time().time())
    stale_file = cfg("TOKEN_STALE_FILE")
    with file_lock(lock_path_for(stale_file), fail_closed=False):
        try:
            with open(stale_file, encoding="utf-8") as f:
                first = int(json.load(f).get("first_seen", now))
        except Exception:
            first = now
        try:
            atomic_write(stale_file, lambda f: json.dump({"first_seen": first}, f))
        except Exception:
            pass
    return now - first


def _clear_token_stale() -> None:
    try:
        os.remove(cfg("TOKEN_STALE_FILE"))
    except OSError:
        pass


def _report_token_status() -> int:
    if _note_token_stale() < cfg("TOKEN_STALE_WINDOW"):
        print("TOKEN_STALE")
        return 3
    _clear_token_stale()
    log_event("auth", "token_expired", level="error")
    print("TOKEN_EXPIRED")
    return 2


def evaluate_token_stale() -> str:
    """In-process variant of `_report_token_status`: returns 'TOKEN_STALE' or 'TOKEN_EXPIRED'."""
    if _note_token_stale() < cfg("TOKEN_STALE_WINDOW"):
        return "TOKEN_STALE"
    _clear_token_stale()
    log_event("auth", "token_expired", level="error")
    return "TOKEN_EXPIRED"


# ---------------------------------------------------------------------------
# Two-phase Poll & Commit
# ---------------------------------------------------------------------------

def poll_once_structured() -> tuple[str, dict | str]:
    """Perform one long-poll in-process without printing to stdout.

    Returns:
      - ("ok", {"msgs": [...], "filtered": {...}, "commit": {...}})
      - ("no_token", "NO_TOKEN")
      - ("token_stale", "TOKEN_STALE")
      - ("token_expired", "TOKEN_EXPIRED")
      - ("error", "POLL_ERROR:<detail>")
    """
    s = hook("load_session", load_session)()
    token = s.get("bot_token")
    if not token:
        return "no_token", "NO_TOKEN"
    buf = s.get("cursor", "")
    try:
        data = hook("api", api)(
            "POST",
            "ilink/bot/getupdates",
            {
                "get_updates_buf": buf,
                "base_info": {"channel_version": cfg("CHANNEL_VERSION")},
            },
            token=token,
            timeout=40,
        )
    except Exception as e:
        log_event("poll", "poll_error", level="warning", error=type(e).__name__)
        return "error", f"POLL_ERROR:{e}"

    code = data.get("code", 0)
    if code == -14:
        marker = evaluate_token_stale()
        return (
            ("token_stale", marker)
            if marker == "TOKEN_STALE"
            else ("token_expired", marker)
        )
    if code != 0:
        errmsg = str(data.get("errmsg", ""))[:100]
        log_event("poll", "poll_app_error", level="warning", code=code)
        return "error", f"POLL_ERROR:code={code}:{errmsg}"
    _clear_token_stale()

    new_buf = data.get("get_updates_buf") or buf
    fresh, new_ids = filter_seen(data.get("msgs") or [])
    owners = hook("load_owner_ids", load_owner_ids)()
    filtered_senders: list[str] = []
    msgs: list[dict] = []
    contact_updates: dict[str, dict] = {}
    quote_cache = None
    pending_entries: dict[str, dict] = {}
    pending_svr: dict[str, str] = {}
    echo_ids: set[str] = set()
    now_ts = int(get_time().time())
    item_type_names = cfg("ITEM_TYPE_NAMES")
    dl_fn = hook("download_media_item", download_media_item)

    for m in fresh:
        if m.get("message_type") == 2:
            parts = []
            kinds = []
            for item in m.get("item_list") or []:
                t = item.get("type") or 0
                if t == 1:
                    tx = (item.get("text_item") or {}).get("text", "")
                    if tx:
                        parts.append(tx)
                        kinds.append("text")
                elif t in (2, 4, 5):
                    parts.append(_quote_media_descriptor(t, item))
                    kinds.append(item_type_names.get(t, "text"))
            if parts and m.get("message_id") is not None:
                pending_entries[str(m["message_id"])] = {
                    "text": "\n".join(parts),
                    "kind": kinds[0],
                    "from": "bot",
                    "at": now_ts,
                }
            if m.get("message_id") is not None:
                echo_ids.add(str(m["message_id"]))
            continue

        if m.get("message_type") != 1:
            continue

        from_id = m.get("from_user_id")
        if from_id is not None:
            from_id = str(from_id)
        if from_id not in owners:
            if from_id:
                note_unknown_sender(from_id)
                filtered_senders.append(from_id)
            continue

        ctx = m.get("context_token")
        if from_id and ctx:
            contact_updates[from_id] = {
                "context_token": ctx,
                "updated_at": now_ts,
            }

        cache_parts = []
        cache_kinds = []
        cache_media_path = None
        for item in m.get("item_list") or []:
            t = item.get("type") or 0
            kind = item_type_names.get(t, f"unknown_{t}")
            entry = {
                "from_user_id": from_id,
                "context_token": ctx,
                "kind": kind,
                "message_id": m.get("message_id"),
            }
            if t == 1:
                entry["text"] = (item.get("text_item") or {}).get("text", "")
                if entry["text"]:
                    cache_parts.append(entry["text"])
                    cache_kinds.append("text")
            elif t == 3:
                entry["text"] = (item.get("voice_item") or {}).get("text", "")
                entry["voice_duration_ms"] = (item.get("voice_item") or {}).get(
                    "playtime", 0
                )
                if entry["text"]:
                    cache_parts.append(entry["text"])
                    cache_kinds.append("voice")
                try:
                    p = dl_fn(item, t)
                    if p:
                        entry["media_path"] = p
                        cache_media_path = p
                except Exception as e:
                    entry["media_error"] = str(e)[:100]
            elif t in (2, 4, 5):
                if t == 4:
                    entry["file_name"] = (item.get("file_item") or {}).get(
                        "file_name", ""
                    )
                cache_parts.append(_quote_media_descriptor(t, item))
                cache_kinds.append(item_type_names.get(t, "text"))
                try:
                    p = dl_fn(item, t)
                    if p:
                        entry["media_path"] = p
                        cache_media_path = p
                    else:
                        entry["media_error"] = "download failed"
                except Exception as e:
                    entry["media_error"] = str(e)[:100]
            else:
                entry["text"] = f"[未知消息类型 {t}]"

            ref_msg = item.get("ref_msg")
            if isinstance(ref_msg, dict) and ref_msg:
                ref_item = ref_msg.get("message_item") or {}
                if ref_item.get("msg_id"):
                    entry["ref_msg_id"] = str(ref_item["msg_id"])
                if ref_msg.get("svr_id"):
                    entry["ref_svr_id"] = str(ref_msg["svr_id"])
                    if ref_item.get("msg_id"):
                        pending_svr[str(ref_msg["svr_id"])] = str(ref_item["msg_id"])
                if ref_msg.get("title"):
                    entry["quoted_title"] = ref_msg["title"]
                if quote_cache is None:
                    quote_cache = hook("_load_quote_cache", _load_quote_cache)()
                resolved, fragment = _quote_resolve(
                    quote_cache, pending_entries, pending_svr, ref_msg
                )
                if resolved:
                    if resolved.get("text"):
                        entry["quoted_text"] = resolved["text"]
                    entry["quoted_kind"] = resolved.get("kind", "text")
                    if resolved.get("media_path"):
                        entry["quoted_media_path"] = resolved["media_path"]
                if fragment:
                    entry["quoted_fragment"] = fragment
            msgs.append(entry)

        if (cache_parts or cache_media_path) and m.get("message_id") is not None:
            cache_entry = {
                "text": "\n".join(cache_parts),
                "kind": cache_kinds[0] if cache_kinds else "text",
                "from": "user",
                "at": now_ts,
            }
            if cache_media_path:
                cache_entry["media_path"] = cache_media_path
            pending_entries[str(m["message_id"])] = cache_entry

    if pending_entries or pending_svr:
        hook("_quote_cache_upsert", _quote_cache_upsert)(pending_entries, pending_svr)
    if contact_updates:
        _merge_contacts_locked(contact_updates)
    _check_delivery_pending(echo_ids)

    return "ok", {
        "msgs": msgs,
        "filtered": {
            "dropped": len(filtered_senders),
            "senders": sorted(set(filtered_senders)),
        },
        "commit": {"cursor": new_buf, "ids": new_ids},
    }


def cmd_poll() -> int:
    status, payload = poll_once_structured()
    if status == "no_token":
        print("NO_TOKEN")
        return 1
    if status == "token_stale":
        print("TOKEN_STALE")
        return 3
    if status == "token_expired":
        print("TOKEN_EXPIRED")
        return 2
    if status == "error":
        print(payload)
        return 1
    print(json.dumps(payload, ensure_ascii=False))
    return 0


def commit_payload(payload) -> tuple[bool, str]:
    """Validate and apply one poll commit block (seen_ids first, then cursor under flock)."""
    if not isinstance(payload, dict):
        return False, "COMMIT_ERROR:payload must be an object"
    ids = payload.get("ids") or []
    if not isinstance(ids, list):
        return False, "COMMIT_ERROR:ids must be a list"
    cursor = payload.get("cursor")
    if cursor is not None and not isinstance(cursor, str):
        return False, "COMMIT_ERROR:cursor must be a string"
    mark_seen(ids)
    if cursor:
        _update_session_locked(lambda s: s.__setitem__("cursor", cursor))
    return True, "COMMIT_OK"


def cmd_commit() -> int:
    try:
        payload = json.load(sys.stdin)
    except Exception as e:
        print(f"COMMIT_ERROR:bad stdin: {e}")
        return 1
    ok, msg = commit_payload(payload)
    print(msg)
    return 0 if ok else 1


# ---------------------------------------------------------------------------
# Typing indicator
# ---------------------------------------------------------------------------

def _typing_ticket(to_user_id: str, token: str, force: bool = False):
    contacts = hook("load_contacts", load_contacts)()
    entry = contacts.get(to_user_id) or {}
    now = int(get_time().time())
    if (
        not force
        and entry.get("typing_ticket")
        and now - entry.get("typing_ticket_at", 0) < 540
    ):
        return entry["typing_ticket"]
    ctx = entry.get("context_token")
    if not ctx:
        return None
    data = hook("api", api)(
        "POST",
        "ilink/bot/getconfig",
        {
            "ilink_user_id": to_user_id,
            "context_token": ctx,
            "base_info": {"channel_version": cfg("CHANNEL_VERSION")},
        },
        token=token,
        timeout=20,
    )
    ticket = data.get("typing_ticket")
    if ticket:
        _merge_contacts_locked(
            {to_user_id: {"typing_ticket": ticket, "typing_ticket_at": now}}
        )
    return ticket


def _send_typing_core(to_user_id: str, status_word: str) -> tuple[bool, int, str]:
    """Shared typing indicator implementation for CLI and in-process drivers."""
    status = {"start": 1, "stop": 2}.get(status_word)
    if status is None:
        return False, 2, "TYPING_BAD_STATUS"
    s = hook("load_session", load_session)()
    token = s.get("bot_token")
    if not token:
        return False, 1, "NO_TOKEN"
    try:
        ticket_fn = hook("_typing_ticket", _typing_ticket)
        api_fn = hook("api", api)
        ticket = ticket_fn(to_user_id, token)
        if not ticket:
            return False, 1, "NO_TYPING_TICKET"
        body = {
            "ilink_user_id": to_user_id,
            "typing_ticket": ticket,
            "status": status,
            "base_info": {"channel_version": cfg("CHANNEL_VERSION")},
        }
        data = api_fn("POST", "ilink/bot/sendtyping", body, token=token, timeout=20)
        if data.get("ret", 0) != 0:
            ticket = ticket_fn(to_user_id, token, force=True)
            if not ticket:
                return False, 1, "NO_TYPING_TICKET"
            body["typing_ticket"] = ticket
            data = api_fn("POST", "ilink/bot/sendtyping", body, token=token, timeout=20)
            if data.get("ret", 0) != 0:
                return False, 1, f"TYPING_FAILED:{str(data)[:200]}"
    except Exception as e:
        return False, 1, f"TYPING_ERROR:{e}"
    return True, 0, "TYPING_OK"


def cmd_typing(to_user_id: str, status_word: str) -> int:
    _ok, rc, marker = _send_typing_core(to_user_id, status_word)
    print(marker)
    return rc


def typing_best_effort(to_user_id: str, status_word: str) -> bool:
    """In-process typing indicator without noisy stdout; returns True on success."""
    ok, _rc, _marker = _send_typing_core(to_user_id, status_word)
    return ok
