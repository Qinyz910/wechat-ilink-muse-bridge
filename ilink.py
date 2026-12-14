#!/usr/bin/env python3
"""iLink WeChat bot client (official Tencent protocol, no OpenClaw needed).

Thin backward-compatible CLI entrypoint and module facade backed by `ilink_core/`.

Usage:
  ilink.py qrcode              # get login QR, save image, print QR_CODE:<id>
  ilink.py login <qrcode>      # poll until confirmed (up to 300s), save token
  ilink.py bind [seconds]      # one 10-min owner-binding window (first sender wins + welcome)
  ilink.py poll                # fetch new messages since cursor (JSON; two-phase: see commit)
  ilink.py commit              # commit a poll round (commit block via stdin): cursor + seen ids
  ilink.py hook-tick [--format shell|json]  # run one full Muse hook cycle in-process
  ilink.py warm-wait           # low-latency warm wait for follow-up messages
  ilink.py send <to> <ctx> <text> [--key <id>]  # send text reply (use - for stdin)
  ilink.py proactive <to> <text> [--key <id>]   # proactive push via cached context_token
  ilink.py typing <to> <start|stop>  # show/cancel the "typing..." indicator
  ilink.py send-image <to> <ctx> <path> [--key <id>]   # reply with an image
  ilink.py send-file <to> <ctx> <path> [--key <id>]    # reply with a file
  ilink.py send-video <to> <ctx> <path> [--key <id>]   # reply with a video
  ilink.py send-voice <to> <ctx> <path> [playtime_ms]  # voice msg (SILK@24k; dropped by channel)
  ilink.py proactive-image <to> <path> [--key <id>]    # proactive image via cached ctx
  ilink.py proactive-file <to> <path> [--key <id>]     # proactive file via cached ctx
  ilink.py proactive-video <to> <path> [--key <id>]    # proactive video via cached ctx
  ilink.py proactive-voice <to> <path> [playtime_ms]   # proactive voice (dropped by channel)
  ilink.py health [--offline] [--json]   # self-check (exit 0 ok / 1 warn / 2 bad)
  ilink.py smoke-test [--no-send] [--to <owner>] [--json]  # end-to-end chain check
  ilink.py watchdog [--max-age-mins N] [--json]  # dead-man's switch for hook heartbeat
  ilink.py rotate-chatlog                # archive past-month chatlog.md lines
  ilink.py rollback [--hook-dir <dir>]   # restore from newest .bak-* snapshot/backup
  ilink.py stats [--json]                # offline snapshot from local files
  ilink.py preflight [--json]            # pre-login environment check
  ilink.py prune-media [--dry-run] [--max-age-days N] [--max-total-mb N]
  ilink.py version-check [--notify]      # check latest upstream Release
  ilink.py subscribe <owner_id>          # opt owner into release reminders
  ilink.py unsubscribe <owner_id>        # opt owner out of release reminders
  ilink.py update-to <tag> [--hook-dir <dir>]  # atomic two-phase upgrade + rollback
"""
import os
import sys
import time

try:
    import fcntl
except ImportError:  # Windows has no fcntl
    fcntl = None

# Top-level VERSION and BRIDGE assignments are kept verbatim for AST-based
# `_extract_version()` and `_preserve_bridge()` compatibility across updates.
VERSION = "1.4.0"
CHANNEL_VERSION = "2.4.10"
BASE_URL = "https://ilinkai.weixin.qq.com"
CDN_BASE_URL = "https://novac2c.cdn.weixin.qq.com/c2c"

BRIDGE = os.environ.get(
    "ILINK_DATA_DIR",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "data"),
)
os.makedirs(BRIDGE, exist_ok=True)
os.makedirs(os.path.join(BRIDGE, "media"), exist_ok=True)

SESSION_FILE = os.path.join(BRIDGE, "session.json")
CONTACTS_FILE = os.path.join(BRIDGE, "contacts.json")
SEEN_FILE = os.path.join(BRIDGE, "seen_ids.json")
SEND_AUDIT_FILE = os.path.join(BRIDGE, "send_audit.jsonl")
SEND_LEDGER_FILE = os.path.join(BRIDGE, "send_ledger.json")
SEND_LEDGER_LOCK_FILE = os.path.join(BRIDGE, "send_ledger.lock")
DELIVERY_PENDING_FILE = os.path.join(BRIDGE, "delivery_pending.json")
QUOTE_CACHE_FILE = os.path.join(BRIDGE, "quote_cache.json")
QUOTE_CACHE_LOCK_FILE = os.path.join(BRIDGE, "quote_cache.lock")
MEDIA_DIR = os.path.join(BRIDGE, "media")
VERSION_NOTIFY_FILE = os.path.join(BRIDGE, "version_notify.json")
VERSION_NOTIFY_LOCK_FILE = os.path.join(BRIDGE, "version_notify.lock")
SUBSCRIBE_ASK_FILE = os.path.join(BRIDGE, "subscribe_ask.json")
UPDATE_OFFER_FILE = os.path.join(BRIDGE, "update_offer.json")
TOKEN_STALE_FILE = os.path.join(BRIDGE, "token_stale.json")

from ilink_core import config as _config  # noqa: E402
from ilink_core.config import (  # noqa: E402, F401
    BIND_DEFAULT_SECONDS,
    DELIVERY_ECHO_TIMEOUT,
    DELIVERY_PENDING_CAP,
    HOOK_SCRIPT_FILES,
    ITEM_KEY,
    ITEM_TYPE_NAMES,
    MEDIA_MAX_BYTES,
    MEDIA_PRUNE_MAX_AGE_DAYS,
    MEDIA_PRUNE_MAX_TOTAL_BYTES,
    QUOTE_CACHE_CAP,
    QUOTE_CACHE_TTL,
    SEEN_CAP,
    SEND_AUDIT_CAP,
    SEND_LEDGER_TTL,
    SNAPSHOT_STALE_SECONDS,
    SUBSCRIBE_ASK_TTL,
    TOKEN_STALE_WINDOW,
    UPDATE_ARCHIVE_URL,
    UPDATE_COMPARE_URL,
    UPDATE_OFFER_TTL,
    UPDATE_RAW_BASE,
    UPDATE_RELEASE_URL,
    UPDATE_REPO,
    VERSION_CHECK_URL,
    WATCHDOG_MAX_AGE_MINS,
    WELCOME_MESSAGES,
    hook_state_dir as _hook_state_dir,
)
from ilink_core.cli import (  # noqa: E402, F401
    _int_arg,
    _need,
    _pop_key,
    main as _cli_main,
)
from ilink_core.engine import (  # noqa: E402, F401
    cmd_hook_tick,
    cmd_warm_wait,
)
from ilink_core.ledger import (  # noqa: E402, F401
    LedgerCorrupt,
    _audit_send,
    _check_delivery_pending,
    _check_send_ledger,
    _keyed_send_locked,
    _ledger_entry_is_fresh,
    _ledger_entry_is_sent,
    _load_delivery_pending,
    _load_quote_cache,
    _load_send_ledger,
    _mark_send_ledger_sent,
    _prune_send_ledger,
    _quote_cache_upsert,
    _quote_media_descriptor,
    _quote_resolve,
    _record_delivery_pending,
    _record_send_ledger,
    _resolve_send_intent,
    _save_quote_cache,
    _send_ledger_lock,
    _trim_quote_cache,
    _write_send_ledger,
    filter_seen,
    load_seen,
    mark_seen,
    save_seen,
)
from ilink_core.media import (  # noqa: E402, F401
    _aes_ecb_decrypt,
    _aes_ecb_encrypt,
    _http_get_range,
    _media_item,
    _parse_aes_key,
    _quote_referenced_media_paths,
    _upload_media,
    cmd_prune_media,
    download_media_item,
)
from ilink_core.ops import (  # noqa: E402, F401
    _SMOKE_PNG_B64,
    _SMOKE_TEXT,
    _fmt_age,
    _queue_count,
    _shared_context_snapshot_status,
    cmd_health,
    cmd_preflight,
    cmd_rotate_chatlog,
    cmd_smoke_test,
    cmd_stats,
    cmd_watchdog,
)
from ilink_core.protocol import (  # noqa: E402, F401
    _acquire_bind_lock,
    _bind_lock_path,
    _bind_lock_token,
    _bind_state_path,
    _clear_token_stale,
    _deliver_pending_welcome,
    _fetch_qrcode,
    _follow_login_redirect,
    _note_token_stale,
    _owner_path,
    _print_qrcode,
    _release_bind_lock,
    _report_token_status,
    _save_login_session,
    _send_welcome_segment,
    _typing_ticket,
    clear_bind_state,
    cmd_bind,
    cmd_commit,
    cmd_login,
    cmd_poll,
    cmd_qrcode,
    cmd_typing,
    load_bind_state,
    load_contacts,
    load_owner_ids,
    load_session,
    note_unknown_sender,
    save_bind_state,
    save_contacts,
    save_owner,
    save_session,
)
from ilink_core.sender import (  # noqa: E402, F401
    _classify_send_response,
    _proactive_needs_tokenless_retry,
    _send_item_raw,
    _send_raw,
    _validate_send_text,
    cmd_proactive,
    cmd_proactive_media,
    cmd_send,
    cmd_send_media,
)
from ilink_core.store import (  # noqa: E402, F401
    atomic_write as _atomic_write,
    json_file_readable as _json_file_readable,
    save_json_atomic as _save_json_atomic,
)
from ilink_core.transport import (  # noqa: E402, F401
    api,
    headers,
)
from ilink_core.updater import (  # noqa: E402, F401
    _bridge_block,
    _clear_subscribe_ask,
    _clear_update_offer,
    _compare_versions,
    _copy_file,
    _do_version_notify,
    _extract_version,
    _fetch_latest_release,
    _github_get_bytes,
    _github_get_json,
    _github_get_text,
    _load_version_notify,
    _newest_backup,
    _parse_version,
    _preserve_bridge,
    _release_ilink_sha256,
    _save_version_notify,
    _update_notify_text,
    _verify_python_source,
    _verify_shell_source,
    _version_notify_locked,
    _write_subscribe_ask,
    _write_update_offer,
    cmd_rollback,
    cmd_subscribe,
    cmd_unsubscribe,
    cmd_update_to,
    cmd_version_check,
)

# Register this facade so `ilink_core` honors live attribute overrides on `ilink`.
_config.bind_facade(sys.modules[__name__])


def main(argv):
    return _cli_main(argv, doc=__doc__ or "")


if __name__ == "__main__":
    sys.exit(main(sys.argv))
