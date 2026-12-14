"""Configuration, path resolution, and optional facade binding for ilink_core.

`ilink_core` can be used standalone (resolving paths from `ILINK_DATA_DIR` /
`ILINK_HOOK_STATE_DIR`) or through the backward-compatible root facade
`ilink.py`, which binds itself via `bind_facade()` so legacy callers and test
suites that monkeypatch module-level attributes on `ilink` keep working
transparently across every submodule.
"""
from __future__ import annotations

import os
import sys
import time as _time

try:
    import fcntl as _fcntl
except ImportError:  # non-POSIX platforms
    _fcntl = None

VERSION = "1.4.0"
CHANNEL_VERSION = "2.4.10"

BASE_URL = "https://ilinkai.weixin.qq.com"
CDN_BASE_URL = "https://novac2c.cdn.weixin.qq.com/c2c"

_PKG_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BRIDGE = os.environ.get("ILINK_DATA_DIR", os.path.join(_PKG_ROOT, "data"))

# MessageItemType: TEXT=1, IMAGE=2, VOICE=3, FILE=4, VIDEO=5
ITEM_TYPE_NAMES = {1: "text", 2: "image", 3: "voice", 4: "file", 5: "video"}
ITEM_KEY = {2: "image_item", 3: "voice_item", 4: "file_item", 5: "video_item"}

MEDIA_MAX_BYTES = 100 * 1024 * 1024
MEDIA_PRUNE_MAX_AGE_DAYS = 30
MEDIA_PRUNE_MAX_TOTAL_BYTES = 500 * 1024 * 1024

SEND_AUDIT_CAP = 1000
SEND_LEDGER_TTL = 86400
DELIVERY_ECHO_TIMEOUT = 120
DELIVERY_PENDING_CAP = 200

QUOTE_CACHE_TTL = 30 * 86400
QUOTE_CACHE_CAP = 10000

SEEN_CAP = 500

BIND_DEFAULT_SECONDS = 600
WELCOME_MESSAGES = [
    "欢迎使用 WeChat iLink Muse Bridge！",
    "绑定成功，当前微信账号已设为 Owner。今后只有 Owner 以及你手动批准的账号可以与我聊天。",
    "现在可以直接给我发送消息了。",
    "顺便问一句：要不要订阅本项目的更新提醒？有新版时我会在微信上告诉你。回复「订阅」就开通，随时回「取消订阅」就能关。",
]

TOKEN_STALE_WINDOW = 3600
SUBSCRIBE_ASK_TTL = 86400
UPDATE_OFFER_TTL = 86400

# Shared-context snapshot freshness: worker uses <6h, health warns >12h so a
# stalled hourly generator surfaces loudly without noisy transient warnings.
SNAPSHOT_STALE_SECONDS = 12 * 3600
WATCHDOG_MAX_AGE_MINS = 30

UPDATE_REPO = os.environ.get(
    "ILINK_UPDATE_REPO", "Qinyz910/wechat-ilink-muse-bridge"
).strip("/")
VERSION_CHECK_URL = f"https://api.github.com/repos/{UPDATE_REPO}/releases/latest"
UPDATE_RAW_BASE = f"https://raw.githubusercontent.com/{UPDATE_REPO}"
UPDATE_COMPARE_URL = f"https://api.github.com/repos/{UPDATE_REPO}/compare"
UPDATE_RELEASE_URL = f"https://api.github.com/repos/{UPDATE_REPO}/releases/tags"
UPDATE_ARCHIVE_URL = f"https://github.com/{UPDATE_REPO}/archive/refs/tags"
HOOK_SCRIPT_FILES = ("ilink-watch.sh", "ilink-warm-wait.sh")

BRIDGE_LOG_MAX_BYTES = 2 * 1024 * 1024
BRIDGE_LOG_BACKUPS = 3

# Default path mappings derived from BRIDGE when ilink_core runs standalone.
_BRIDGE_FILES = {
    "SESSION_FILE": "session.json",
    "CONTACTS_FILE": "contacts.json",
    "SEEN_FILE": "seen_ids.json",
    "SEND_AUDIT_FILE": "send_audit.jsonl",
    "SEND_LEDGER_FILE": "send_ledger.json",
    "SEND_LEDGER_LOCK_FILE": "send_ledger.lock",
    "DELIVERY_PENDING_FILE": "delivery_pending.json",
    "QUOTE_CACHE_FILE": "quote_cache.json",
    "QUOTE_CACHE_LOCK_FILE": "quote_cache.lock",
    "MEDIA_DIR": "media",
    "VERSION_NOTIFY_FILE": "version_notify.json",
    "VERSION_NOTIFY_LOCK_FILE": "version_notify.lock",
    "SUBSCRIBE_ASK_FILE": "subscribe_ask.json",
    "UPDATE_OFFER_FILE": "update_offer.json",
    "TOKEN_STALE_FILE": "token_stale.json",
}

_facade = None


def bind_facade(module) -> None:
    """Register the root `ilink` facade module for dynamic attribute resolution."""
    global _facade
    _facade = module


def get_facade():
    return _facade


def cfg(name: str):
    """Read a config constant or path, honoring any live override on `ilink`."""
    if _facade is not None and hasattr(_facade, name):
        return getattr(_facade, name)
    if name == "BRIDGE":
        return os.environ.get("ILINK_DATA_DIR", BRIDGE)
    if name in _BRIDGE_FILES:
        return os.path.join(cfg("BRIDGE"), _BRIDGE_FILES[name])
    return getattr(sys.modules[__name__], name)


def hook(name: str, default):
    """Resolve a callable/object through the `ilink` facade if bound."""
    if _facade is not None and hasattr(_facade, name):
        return getattr(_facade, name)
    return default


def get_fcntl():
    if _facade is not None and hasattr(_facade, "fcntl"):
        return getattr(_facade, "fcntl")
    return _fcntl


def get_time():
    if _facade is not None and hasattr(_facade, "time"):
        return getattr(_facade, "time")
    return _time


def bridge_dir() -> str:
    return cfg("BRIDGE")


def hook_state_dir() -> str:
    """Canonical hook state dir (ILINK_HOOK_STATE is the legacy alias)."""
    return (
        os.environ.get("ILINK_HOOK_STATE_DIR")
        or os.environ.get("ILINK_HOOK_STATE")
        or os.path.expanduser("~/hooks/state")
    )


def ensure_data_dirs() -> None:
    os.makedirs(bridge_dir(), exist_ok=True)
    os.makedirs(cfg("MEDIA_DIR"), exist_ok=True)
