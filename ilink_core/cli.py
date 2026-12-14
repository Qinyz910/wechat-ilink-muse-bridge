"""Declarative CLI dispatch for `ilink.py`.

Preserves every existing subcommand, argument order, stderr `usage:` message,
and exit code (including exit 2 on invalid/missing args), while adding:
  * `--version` / `-V` version query
  * Strict rejection of dangling value flags (e.g. `--key` without a value)
  * `--json` flag on `health`, `stats`, `watchdog`, `smoke-test`, `preflight`
  * `hook-tick [--format shell|json]` for the slimmed Muse hook wrapper
  * `warm-wait` for the low-latency warm waiter
"""
from __future__ import annotations

import sys

from .config import cfg, hook
from .engine import cmd_hook_tick, cmd_warm_wait
from .media import cmd_prune_media
from .ops import (
    cmd_health,
    cmd_preflight,
    cmd_rotate_chatlog,
    cmd_smoke_test,
    cmd_stats,
    cmd_watchdog,
)
from .protocol import cmd_bind, cmd_commit, cmd_login, cmd_poll, cmd_qrcode, cmd_typing
from .sender import cmd_proactive, cmd_proactive_media, cmd_send, cmd_send_media
from .updater import (
    cmd_rollback,
    cmd_subscribe,
    cmd_unsubscribe,
    cmd_update_to,
    cmd_version_check,
)


def _pop_key(args):
    """Backward-compatible helper exported by `ilink.py`."""
    rest = list(args)
    key = None
    if "--key" in rest:
        i = rest.index("--key")
        if i + 1 < len(rest):
            key = rest[i + 1]
            del rest[i : i + 2]
    return key, rest


def _pop_flag_strict(args, flag: str, usage: str) -> tuple[bool, str | None, list[str]]:
    """Pop `--flag <value>`, returning `(ok, value, rest)` and failing on dangling flag."""
    rest = list(args)
    if flag not in rest:
        return True, None, rest
    i = rest.index(flag)
    if i + 1 >= len(rest) or rest[i + 1] == "":
        print(f"usage: {usage}", file=sys.stderr)
        return False, None, rest
    value = rest[i + 1]
    del rest[i : i + 2]
    return True, value, rest


def _int_arg(value, usage: str):
    try:
        return int(value)
    except (TypeError, ValueError):
        print(f"usage: {usage}", file=sys.stderr)
        return None


def _need(argv, n: int, usage: str) -> bool:
    if len(argv) < n:
        print(f"usage: {usage}", file=sys.stderr)
        return False
    return True


def main(argv, doc: str = "") -> int:
    """CLI dispatch. Returns an exit code (never calls sys.exit directly)."""
    cmd = argv[1] if len(argv) > 1 else ""
    flags = argv[2:]
    as_json = "--json" in flags

    if cmd in ("--version", "-V", "version"):
        print(
            f"wechat-ilink-muse-bridge {cfg('VERSION')} "
            f"(channel {cfg('CHANNEL_VERSION')})"
        )
        return 0

    if cmd == "qrcode":
        hook("cmd_qrcode", cmd_qrcode)()
        return 0

    if cmd == "login":
        if not _need(argv, 3, "ilink.py login <qrcode> [wait_secs]"):
            return 2
        if len(argv) > 3:
            wait = _int_arg(argv[3], "ilink.py login <qrcode> [wait_secs]")
            if wait is None:
                return 2
        else:
            wait = 300
        return hook("cmd_login", cmd_login)(argv[2], wait)

    if cmd == "bind":
        if len(argv) > 2:
            secs = _int_arg(argv[2], "ilink.py bind [seconds]")
            if secs is None:
                return 2
        else:
            secs = cfg("BIND_DEFAULT_SECONDS")
        return hook("cmd_bind", cmd_bind)(secs)

    if cmd == "poll":
        return hook("cmd_poll", cmd_poll)()

    if cmd == "commit":
        return hook("cmd_commit", cmd_commit)()

    if cmd == "hook-tick":
        ok, fmt, _ = _pop_flag_strict(
            flags, "--format", "ilink.py hook-tick [--format shell|json]"
        )
        if not ok:
            return 2
        fmt = fmt or "shell"
        if fmt not in ("shell", "json"):
            print("usage: ilink.py hook-tick [--format shell|json]", file=sys.stderr)
            return 2
        return cmd_hook_tick(fmt=fmt)

    if cmd == "warm-wait":
        return cmd_warm_wait()

    if cmd == "health":
        return hook("cmd_health", cmd_health)(
            offline="--offline" in flags, as_json=as_json
        )

    if cmd == "smoke-test":
        no_send = "--no-send" in flags
        args = [a for a in flags if a not in ("--no-send", "--json")]
        ok, to, _ = _pop_flag_strict(
            args, "--to", "ilink.py smoke-test [--no-send] [--to <owner>] [--json]"
        )
        if not ok:
            return 2
        return hook("cmd_smoke_test", cmd_smoke_test)(
            no_send=no_send, to_user_id=to, as_json=as_json
        )

    if cmd == "watchdog":
        age = cfg("WATCHDOG_MAX_AGE_MINS")
        args = [a for a in flags if a != "--json"]
        ok, val, _ = _pop_flag_strict(
            args, "--max-age-mins", "ilink.py watchdog [--max-age-mins N] [--json]"
        )
        if not ok:
            return 2
        if val is not None:
            parsed = _int_arg(val, "ilink.py watchdog [--max-age-mins N]")
            if parsed is None:
                return 2
            age = parsed
        return hook("cmd_watchdog", cmd_watchdog)(age, as_json=as_json)

    if cmd == "rotate-chatlog":
        return hook("cmd_rotate_chatlog", cmd_rotate_chatlog)()

    if cmd == "rollback":
        ok, hook_dir, _ = _pop_flag_strict(
            flags, "--hook-dir", "ilink.py rollback [--hook-dir <dir>]"
        )
        if not ok:
            return 2
        return hook("cmd_rollback", cmd_rollback)(hook_dir=hook_dir)

    if cmd == "stats":
        return hook("cmd_stats", cmd_stats)(as_json=as_json)

    if cmd == "preflight":
        return hook("cmd_preflight", cmd_preflight)(as_json=as_json)

    if cmd == "prune-media":
        dry_run = "--dry-run" in flags
        age = cfg("MEDIA_PRUNE_MAX_AGE_DAYS")
        total_mb = cfg("MEDIA_PRUNE_MAX_TOTAL_BYTES") // (1024 * 1024)
        args = [a for a in flags if a != "--dry-run"]
        ok, val_age, args = _pop_flag_strict(
            args, "--max-age-days", "ilink.py prune-media [--max-age-days N]"
        )
        if not ok:
            return 2
        if val_age is not None:
            parsed = _int_arg(val_age, "ilink.py prune-media [--max-age-days N]")
            if parsed is None:
                return 2
            age = parsed
        ok, val_mb, _ = _pop_flag_strict(
            args, "--max-total-mb", "ilink.py prune-media [--max-total-mb N]"
        )
        if not ok:
            return 2
        if val_mb is not None:
            parsed = _int_arg(val_mb, "ilink.py prune-media [--max-total-mb N]")
            if parsed is None:
                return 2
            total_mb = parsed
        return hook("cmd_prune_media", cmd_prune_media)(
            age, total_mb * 1024 * 1024, dry_run
        )

    if cmd == "version-check":
        return hook("cmd_version_check", cmd_version_check)(
            notify="--notify" in flags
        )

    if cmd == "update-to":
        if not _need(argv, 3, "ilink.py update-to <tag> [--hook-dir <dir>]"):
            return 2
        ok, hook_dir, _ = _pop_flag_strict(
            argv[3:], "--hook-dir", "ilink.py update-to <tag> [--hook-dir <dir>]"
        )
        if not ok:
            return 2
        return hook("cmd_update_to", cmd_update_to)(argv[2], hook_dir=hook_dir)

    if cmd == "subscribe":
        if not _need(argv, 3, "ilink.py subscribe <owner_id>"):
            return 2
        return hook("cmd_subscribe", cmd_subscribe)(argv[2])

    if cmd == "unsubscribe":
        if not _need(argv, 3, "ilink.py unsubscribe <owner_id>"):
            return 2
        return hook("cmd_unsubscribe", cmd_unsubscribe)(argv[2])

    if cmd == "send":
        usage = "ilink.py send <to> <ctx> <text> [--key <id>]"
        if not _need(argv, 5, usage):
            return 2
        ok, key, _ = _pop_flag_strict(argv[5:], "--key", usage)
        if not ok:
            return 2
        return hook("cmd_send", cmd_send)(argv[2], argv[3], argv[4], key=key)

    if cmd == "proactive":
        usage = "ilink.py proactive <to> <text> [--key <id>]"
        if not _need(argv, 4, usage):
            return 2
        ok, key, _ = _pop_flag_strict(argv[4:], "--key", usage)
        if not ok:
            return 2
        return hook("cmd_proactive", cmd_proactive)(argv[2], argv[3], key=key)

    if cmd == "typing":
        if not _need(argv, 4, "ilink.py typing <to> <start|stop>"):
            return 2
        return hook("cmd_typing", cmd_typing)(argv[2], argv[3])

    if cmd in ("send-image", "send-file", "send-video"):
        usage = f"ilink.py {cmd} <to> <ctx> <path> [--key <id>]"
        if not _need(argv, 5, usage):
            return 2
        ok, key, _ = _pop_flag_strict(argv[5:], "--key", usage)
        if not ok:
            return 2
        media_type = {"send-image": 2, "send-file": 4, "send-video": 5}[cmd]
        return hook("cmd_send_media", cmd_send_media)(
            argv[2], argv[3], argv[4], media_type, key=key
        )

    if cmd == "send-voice":
        usage = "ilink.py send-voice <to> <ctx> <path> [playtime_ms] [--key <id>]"
        if not _need(argv, 5, usage):
            return 2
        ok, key, rest = _pop_flag_strict(argv[5:], "--key", usage)
        if not ok:
            return 2
        if rest:
            playtime = _int_arg(
                rest[0], "ilink.py send-voice <to> <ctx> <path> [playtime_ms]"
            )
            if playtime is None:
                return 2
        else:
            playtime = 0
        return hook("cmd_send_media", cmd_send_media)(
            argv[2], argv[3], argv[4], 3, playtime, key=key
        )

    if cmd in ("proactive-image", "proactive-file", "proactive-video"):
        usage = f"ilink.py {cmd} <to> <path> [--key <id>]"
        if not _need(argv, 4, usage):
            return 2
        ok, key, _ = _pop_flag_strict(argv[4:], "--key", usage)
        if not ok:
            return 2
        media_type = {
            "proactive-image": 2,
            "proactive-file": 4,
            "proactive-video": 5,
        }[cmd]
        return hook("cmd_proactive_media", cmd_proactive_media)(
            argv[2], argv[3], media_type, key=key
        )

    if cmd == "proactive-voice":
        usage = "ilink.py proactive-voice <to> <path> [playtime_ms] [--key <id>]"
        if not _need(argv, 4, usage):
            return 2
        ok, key, rest = _pop_flag_strict(argv[4:], "--key", usage)
        if not ok:
            return 2
        if rest:
            playtime = _int_arg(
                rest[0], "ilink.py proactive-voice <to> <path> [playtime_ms]"
            )
            if playtime is None:
                return 2
        else:
            playtime = 0
        return hook("cmd_proactive_media", cmd_proactive_media)(
            argv[2], argv[3], 3, playtime, key=key
        )

    print(doc)
    return 2
