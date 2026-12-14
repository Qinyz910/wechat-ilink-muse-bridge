"""Version checking, owner update subscriptions, archive-based self-update, and rollback.

Upgrades & fixes:
  * R-03: `cmd_subscribe` and `cmd_unsubscribe` share `VERSION_NOTIFY_LOCK_FILE`
    with `_version_notify_locked`, eliminating concurrent overwrite races.
  * Archive self-update (`update-to`): packaged deployments (where `ilink_core/`
    lives beside `ilink.py`) download the release `.tar.gz` archive, verify the
    single archive SHA-256 (`archive sha256: <hex>`), safely extract (blocking
    path traversal & symlinks), compile-check every `.py` and `bash -n` every
    hook script, preserve custom `BRIDGE` overrides, snapshot the old release
    into `.bak-<tag>/`, and swap atomically with full rollback on failure.
  * Legacy single-file deployments (and existing single-file tests) remain 100%
    compatible via the raw single-file fallback path.
  * `rollback` restores either the newest `.bak-<tag>/` snapshot directory or
    legacy single-file `.bak-*` backups, preserving `.bak-pre-rollback-<epoch>`
    so every rollback is itself reversible.
"""
from __future__ import annotations

import ast
import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request

from .config import cfg, get_time, hook
from .protocol import load_contacts
from .sender import cmd_proactive
from .store import atomic_write, file_lock, log_event, read_json, save_json_atomic


# ---------------------------------------------------------------------------
# Version comparison & release discovery
# ---------------------------------------------------------------------------

def _parse_version(s) -> tuple[int, int, int]:
    s = (s or "").strip().lstrip("vV")
    parts = []
    for seg in s.split(".")[:3]:
        try:
            parts.append(int(seg))
        except ValueError:
            parts.append(0)
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)  # type: ignore[return-value]


def _compare_versions(a, b) -> int:
    pa, pb = _parse_version(a), _parse_version(b)
    return (pa > pb) - (pa < pb)


def _github_headers(extra: dict[str, str] | None = None) -> dict[str, str]:
    hdrs = {"User-Agent": "wechat-ilink-muse-bridge"}
    token = (
        os.environ.get("ILINK_GITHUB_TOKEN")
        or os.environ.get("GITHUB_TOKEN")
        or ""
    ).strip()
    if token:
        hdrs["Authorization"] = f"Bearer {token}"
    if extra:
        hdrs.update(extra)
    return hdrs


def _fetch_latest_release():
    try:
        req = urllib.request.Request(
            cfg("VERSION_CHECK_URL"),
            headers=_github_headers({"Accept": "application/vnd.github+json"}),
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.load(resp)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _update_notify_text(tag: str, rel: dict) -> str:
    body = (rel.get("body") or "").strip()
    excerpt = body[:800]
    if len(body) > 800:
        excerpt += "……"
    lines = [f"微信桥有新版了：{tag}（当前 {cfg('VERSION')}）。"]
    if excerpt:
        lines.append(f"【更新内容】{excerpt}")
    else:
        lines.append("【更新内容】（本次无更新说明）")
    url = rel.get("html_url") or (
        f"https://github.com/{cfg('UPDATE_REPO')}/releases/tag/{tag}"
    )
    lines.append(f"详情：{url}")
    lines.append("回「安装更新」我就在后台装好告诉你，回「暂时别了」就先不装。")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Subscriptions & markers (unified lock with version-notify — fixes R-03)
# ---------------------------------------------------------------------------

def _load_version_notify() -> dict:
    return read_json(
        cfg("VERSION_NOTIFY_FILE"), default_factory=dict, expect_type=dict
    )


def _save_version_notify(state: dict) -> None:
    try:
        atomic_write(cfg("VERSION_NOTIFY_FILE"), lambda f: json.dump(state, f))
    except Exception:
        pass


def _write_subscribe_ask(owner_id: str) -> None:
    try:
        save_json_atomic(
            cfg("SUBSCRIBE_ASK_FILE"),
            {"owner_id": owner_id, "asked_at": int(get_time().time())},
        )
    except Exception:
        pass


def _clear_subscribe_ask() -> None:
    with contextlib.suppress(OSError):
        os.remove(cfg("SUBSCRIBE_ASK_FILE"))


def _write_update_offer(tag: str, owners) -> None:
    try:
        save_json_atomic(
            cfg("UPDATE_OFFER_FILE"),
            {
                "tag": tag,
                "owners": list(owners),
                "offered_at": int(get_time().time()),
            },
        )
    except Exception:
        pass


def _clear_update_offer() -> None:
    with contextlib.suppress(OSError):
        os.remove(cfg("UPDATE_OFFER_FILE"))


def cmd_subscribe(owner_id: str) -> int:
    with file_lock(cfg("VERSION_NOTIFY_LOCK_FILE"), fail_closed=False):
        state = _load_version_notify()
        subscribed = list(state.get("subscribed") or [])
        if owner_id not in subscribed:
            subscribed.append(owner_id)
        state["subscribed"] = subscribed
        _save_version_notify(state)
    _clear_subscribe_ask()
    print(f"SUBSCRIBED:{owner_id}")
    return 0


def cmd_unsubscribe(owner_id: str) -> int:
    with file_lock(cfg("VERSION_NOTIFY_LOCK_FILE"), fail_closed=False):
        state = _load_version_notify()
        state["subscribed"] = [
            o for o in (state.get("subscribed") or []) if o != owner_id
        ]
        _save_version_notify(state)
    _clear_subscribe_ask()
    print(f"UNSUBSCRIBED:{owner_id}")
    return 0


def _do_version_notify(tag: str, rel: dict) -> int:
    state = _load_version_notify()
    subscribed = state.get("subscribed") or []
    notified = state.get("notified") or {}
    if not subscribed:
        print("NO_SUBSCRIBERS")
        return 0
    pending = [o for o in subscribed if notified.get(o) != tag]
    if not pending:
        return 0
    contacts = hook("load_contacts", load_contacts)()
    reachable = [
        o for o in pending if (contacts.get(o) or {}).get("context_token")
    ]
    if not reachable:
        print("NO_CONTEXT_TOKEN")
        return 1
    sent_any = False
    last_code = 0
    sent_owners = []
    text = _update_notify_text(tag, rel)
    proactive_fn = hook("cmd_proactive", cmd_proactive)
    for owner in reachable:
        code = proactive_fn(owner, text)
        if code == 0:
            notified[owner] = tag
            sent_any = True
            sent_owners.append(owner)
        else:
            last_code = code
    state["subscribed"] = subscribed
    state["notified"] = notified
    state["checked_at"] = int(get_time().time())
    _save_version_notify(state)
    if sent_any:
        _write_update_offer(tag, sent_owners)
    if not sent_any:
        return last_code or 1
    return 0


def _version_notify_locked(tag: str, rel: dict) -> int:
    with file_lock(cfg("VERSION_NOTIFY_LOCK_FILE"), fail_closed=False):
        return _do_version_notify(tag, rel)


def cmd_version_check(notify: bool = False) -> int:
    rel = _fetch_latest_release()
    tag = (rel or {}).get("tag_name")
    if not tag:
        print("VERSION_CHECK_FAILED")
        return 1
    if _compare_versions(cfg("VERSION"), tag) >= 0:
        print("UP_TO_DATE")
        return 0
    print(f"UPDATE_AVAILABLE:{tag}")
    if not notify:
        return 0
    return hook("_version_notify_locked", _version_notify_locked)(tag, rel)


# ---------------------------------------------------------------------------
# GitHub fetchers & source verification helpers
# ---------------------------------------------------------------------------

def _github_get_json(url: str):
    try:
        req = urllib.request.Request(
            url, headers=_github_headers({"Accept": "application/vnd.github+json"})
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.load(resp)
    except Exception:
        return None


def _github_get_text(url: str):
    try:
        req = urllib.request.Request(url, headers=_github_headers())
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.read().decode("utf-8")
    except Exception:
        return None


def _github_get_bytes(url: str):
    try:
        req = urllib.request.Request(url, headers=_github_headers())
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.read()
    except Exception:
        return None


def _extract_version(source: str):
    m = re.search(r'^VERSION\s*=\s*"([^"]+)"', source, re.MULTILINE)
    return m.group(1) if m else None


def _verify_python_source(source: str):
    try:
        compile(source, "<downloaded>", "exec")
    except Exception as e:
        return str(e)
    return None


def _verify_shell_source(source: str):
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", suffix=".sh", delete=False, encoding="utf-8", newline="\n"
        ) as f:
            f.write(source)
            tmp = f.name
        r = subprocess.run(["bash", "-n", tmp], capture_output=True, timeout=30)
        if r.returncode != 0:
            return r.stderr.decode("utf-8", "replace").strip() or "bash -n failed"
    except Exception as e:
        return str(e)
    finally:
        if tmp:
            with contextlib.suppress(OSError):
                os.remove(tmp)
    return None


def _bridge_block(source: str):
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return None
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name) and t.id == "BRIDGE":
                    lines = source.splitlines(keepends=True)
                    start = node.lineno
                    end = (node.end_lineno or node.lineno) + 1
                    return (start, end, "".join(lines[start - 1 : end - 1]))
    return None


def _preserve_bridge(old_source: str, new_source: str) -> tuple[str, bool]:
    old = _bridge_block(old_source)
    new = _bridge_block(new_source)
    if old is None or new is None:
        return new_source, False
    if old[2] == new[2]:
        return new_source, False
    old_text = old[2]
    if not old_text.endswith("\n"):
        old_text += "\n"
    lines = new_source.splitlines(keepends=True)
    start, end = new[0], new[1]
    return (
        "".join(lines[: start - 1]) + old_text + "".join(lines[end - 1 :]),
        True,
    )


def _copy_file(src: str, dst: str) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(dst)), exist_ok=True)
    with open(src, "rb") as f_in, open(dst, "wb") as f_out:
        f_out.write(f_in.read())
    with contextlib.suppress(OSError):
        shutil.copymode(src, dst)


def _release_ilink_sha256(head: str):
    rel = hook("_github_get_json", _github_get_json)(
        f"{cfg('UPDATE_RELEASE_URL')}/{head}"
    )
    body = (rel or {}).get("body") or ""
    m = re.search(r"ilink\.py\s+sha256:\s*([0-9a-fA-F]{64})", body)
    return m.group(1).lower() if m else None


def _release_archive_meta(head: str, raw_tag: str | None = None) -> tuple[str, str | None]:
    """Return (tarball_url, expected_sha256_or_None) from release metadata."""
    get_json = hook("_github_get_json", _github_get_json)
    rel = get_json(f"{cfg('UPDATE_RELEASE_URL')}/{head}")
    if not rel and raw_tag and raw_tag != head:
        rel = get_json(f"{cfg('UPDATE_RELEASE_URL')}/{raw_tag}")
    body = (rel or {}).get("body") or ""
    m = re.search(r"(?:archive|tarball)\s+sha256:\s*([0-9a-fA-F]{64})", body, re.IGNORECASE)
    sha = m.group(1).lower() if m else None

    tar_url = None
    for asset in (rel or {}).get("assets") or []:
        name = str(asset.get("name") or "")
        url = asset.get("browser_download_url")
        if url and (name.endswith(".tar.gz") or name.endswith(".tgz")):
            tar_url = url
            break
    if not tar_url:
        tar_url = (rel or {}).get("tarball_url") or f"{cfg('UPDATE_ARCHIVE_URL')}/{head}.tar.gz"
    return tar_url, sha


MAX_ARCHIVE_MEMBERS = 1000
MAX_ARCHIVE_UNPACK_BYTES = 50 * 1024 * 1024
_TAR_COPY_CHUNK = 64 * 1024


def _safe_extract_tar_gz(archive_bytes: bytes, dest_dir: str) -> str:
    """Safely extract a `.tar.gz` archive into `dest_dir`, blocking traversal, links, and tar bombs.

    Returns the extracted repository root directory (stripping GitHub's single
    top-level folder wrapper if present).
    """
    real_dest = os.path.realpath(dest_dir)
    total_bytes = 0
    with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as tf:
        members = tf.getmembers()
        if not members:
            raise ValueError("empty archive")
        if len(members) > MAX_ARCHIVE_MEMBERS:
            raise ValueError(f"too many archive entries: {len(members)}")
        for member in members:
            name = member.name
            if not name or name.startswith("/") or "\\" in name:
                raise ValueError(f"unsafe path: {name}")
            norm = os.path.normpath(name)
            if norm == ".." or norm.startswith("../") or os.path.isabs(norm):
                raise ValueError(f"path traversal: {name}")
            if not (member.isdir() or member.isfile()):
                raise ValueError(f"unsupported link/device entry: {name}")
            if member.size < 0 or member.size > MAX_ARCHIVE_UNPACK_BYTES:
                raise ValueError(f"member exceeds size cap: {name}")
            target = os.path.realpath(os.path.join(real_dest, norm))
            if target != real_dest and not target.startswith(real_dest + os.sep):
                raise ValueError(f"escape outside staging dir: {name}")
            if member.isdir():
                os.makedirs(target, exist_ok=True)
            elif member.isfile():
                os.makedirs(os.path.dirname(target), exist_ok=True)
                src = tf.extractfile(member)
                if src is None:
                    raise ValueError(f"unreadable member: {name}")
                with src, open(target, "wb") as out:
                    while True:
                        chunk = src.read(_TAR_COPY_CHUNK)
                        if not chunk:
                            break
                        total_bytes += len(chunk)
                        if total_bytes > MAX_ARCHIVE_UNPACK_BYTES:
                            raise ValueError("archive exceeds max unpacked size")
                        out.write(chunk)
                if member.mode:
                    with contextlib.suppress(OSError):
                        os.chmod(target, member.mode & 0o755)

    entries = [e for e in os.listdir(real_dest) if not e.startswith(".")]
    if len(entries) == 1 and os.path.isdir(os.path.join(real_dest, entries[0])):
        candidate = os.path.join(real_dest, entries[0])
        if os.path.isfile(os.path.join(candidate, "ilink.py")):
            return candidate
    return real_dest


# ---------------------------------------------------------------------------
# Archive-based update (packaged ilink_core/ deployments)
# ---------------------------------------------------------------------------

def _update_from_archive(
    tag: str,
    head: str,
    script_path: str,
    hook_dir: str | None,
) -> int:
    install_dir = os.path.dirname(os.path.abspath(script_path))
    tar_url, expected_sha = _release_archive_meta(head, raw_tag=tag)
    raw_bytes = hook("_github_get_bytes", _github_get_bytes)(tar_url)
    if not raw_bytes:
        print("UPDATE_FAILED:download")
        return 1

    if expected_sha:
        actual_sha = hashlib.sha256(raw_bytes).hexdigest()
        if actual_sha != expected_sha:
            print("UPDATE_FAILED:verify:hash_mismatch")
            return 1
    else:
        print(
            f"WARNING: no archive sha256 in release notes for {head}; "
            "installing without hash check",
            file=sys.stderr,
            flush=True,
        )

    staging = tempfile.mkdtemp(prefix=f".ilink-stage-{head}-", dir=install_dir)
    try:
        try:
            root = _safe_extract_tar_gz(raw_bytes, staging)
        except Exception as e:
            print(f"UPDATE_FAILED:verify:archive:{str(e)[:160]}")
            return 1

        new_ilink_path = os.path.join(root, "ilink.py")
        new_core_dir = os.path.join(root, "ilink_core")
        if not os.path.isfile(new_ilink_path) or not os.path.isdir(new_core_dir):
            print("UPDATE_FAILED:verify:missing_package_files")
            return 1

        with open(new_ilink_path, encoding="utf-8") as f:
            new_ilink_src = f.read()

        # Check version against ilink_core/config.py (authoritative) or ilink.py
        ver_candidates = []
        cfg_py = os.path.join(new_core_dir, "config.py")
        if os.path.isfile(cfg_py):
            with open(cfg_py, encoding="utf-8") as f:
                v = _extract_version(f.read())
                if v:
                    ver_candidates.append(v)
        v_root = _extract_version(new_ilink_src)
        if v_root:
            ver_candidates.append(v_root)
        if not ver_candidates or any(_compare_versions(v, tag) != 0 for v in ver_candidates):
            print("UPDATE_FAILED:verify:version_mismatch")
            return 1

        # Preserve local BRIDGE override on ilink.py if present.
        preserved_bridge = False
        try:
            with open(script_path, encoding="utf-8") as f:
                old_src = f.read()
        except OSError:
            old_src = None
        if old_src is not None:
            new_ilink_src, preserved_bridge = _preserve_bridge(old_src, new_ilink_src)
            if preserved_bridge:
                with open(new_ilink_path, "w", encoding="utf-8") as f:
                    f.write(new_ilink_src)

        # Verify every Python source in archive before touching live files.
        py_files = [("ilink.py", new_ilink_path)]
        new_daemon_path = os.path.join(root, "daemon.py")
        if os.path.isfile(new_daemon_path):
            py_files.append(("daemon.py", new_daemon_path))
        for dirpath, _, filenames in os.walk(new_core_dir):
            for fn in sorted(filenames):
                if fn.endswith(".py"):
                    full = os.path.join(dirpath, fn)
                    rel_name = os.path.relpath(full, root)
                    py_files.append((rel_name, full))
        for rel_name, full in py_files:
            with open(full, encoding="utf-8") as f:
                err = _verify_python_source(f.read())
            if err:
                print(f"UPDATE_FAILED:verify:{rel_name}:{err[:200]}")
                return 1

        # Verify hook scripts if hook_dir provided.
        hook_plan: list[tuple[str, str, str]] = []
        script_lines: list[str] = []
        hook_scripts = cfg("HOOK_SCRIPT_FILES")
        if hook_dir:
            for name in hook_scripts:
                src_sh = os.path.join(root, "examples", "muse-hook", name)
                dst_sh = os.path.join(hook_dir, name)
                if not os.path.isfile(src_sh):
                    script_lines.append(f"SKIPPED:{name}:missing-in-archive")
                    continue
                if not os.path.isfile(dst_sh):
                    script_lines.append(f"SKIPPED:{name}:missing")
                    continue
                with open(src_sh, encoding="utf-8") as f:
                    sh_content = f.read()
                err = _verify_shell_source(sh_content)
                if err:
                    print(f"UPDATE_FAILED:verify:{name}:{err[:200]}")
                    return 1
                hook_plan.append((name, dst_sh, sh_content))
        else:
            if any(
                os.path.isfile(os.path.join(root, "examples", "muse-hook", n))
                for n in hook_scripts
            ):
                script_lines.append("SKIPPED:hook-scripts:no-hook-dir")

        # Check AGENTS.md diff (never auto-apply; stage to BRIDGE/AGENTS.md.new).
        contract_line = None
        new_agents = os.path.join(root, "AGENTS.md")
        old_agents = os.path.join(install_dir, "AGENTS.md")
        if os.path.isfile(new_agents):
            with open(new_agents, encoding="utf-8") as f:
                new_agents_txt = f.read()
            old_agents_txt = None
            if os.path.isfile(old_agents):
                with open(old_agents, encoding="utf-8") as f:
                    old_agents_txt = f.read()
            if old_agents_txt is None or old_agents_txt != new_agents_txt:
                contract_dest = os.path.join(cfg("BRIDGE"), "AGENTS.md.new")
                os.makedirs(cfg("BRIDGE"), exist_ok=True)
                atomic_write(
                    contract_dest,
                    lambda f, content=new_agents_txt: f.write(content),
                    mode=0o644,
                )
                contract_line = "CONTRACT:AGENTS.md.new"

        # Phase 2: directory snapshot backup + atomic swap + full rollback on error.
        backup_dir = os.path.join(install_dir, f".bak-{head}")
        if os.path.exists(backup_dir):
            shutil.rmtree(backup_dir)
        os.makedirs(backup_dir, exist_ok=True)

        live_core_dir = os.path.join(install_dir, "ilink_core")
        live_daemon = os.path.join(install_dir, "daemon.py")
        swapped_core = False
        swapped_files: list[tuple[str, str | None]] = []
        manifest = {
            "tag": head,
            "kind": "archive",
            "install_dir": install_dir,
            "hook_dir": hook_dir,
            "files": [],
            "hooks": [],
        }

        try:
            # Backup current live assets into .bak-<head>/
            if os.path.isdir(live_core_dir):
                shutil.copytree(live_core_dir, os.path.join(backup_dir, "ilink_core"))
            if os.path.isfile(script_path):
                _copy_file(script_path, os.path.join(backup_dir, "ilink.py"))
                manifest["files"].append("ilink.py")
            if os.path.isfile(live_daemon) and os.path.isfile(new_daemon_path):
                _copy_file(live_daemon, os.path.join(backup_dir, "daemon.py"))
                manifest["files"].append("daemon.py")
            if hook_plan:
                hooks_bak = os.path.join(backup_dir, "hooks")
                os.makedirs(hooks_bak, exist_ok=True)
                for name, dst_sh, _ in hook_plan:
                    _copy_file(dst_sh, os.path.join(hooks_bak, name))
                    manifest["hooks"].append(name)
            save_json_atomic(
                os.path.join(backup_dir, "manifest.json"), manifest, mode=0o644
            )

            # Swap ilink_core/ cleanly via staging rename.
            core_next = os.path.join(install_dir, f".ilink_core.new-{os.getpid()}")
            core_old = os.path.join(install_dir, f".ilink_core.old-{os.getpid()}")
            if os.path.exists(core_next):
                shutil.rmtree(core_next)
            if os.path.exists(core_old):
                shutil.rmtree(core_old)
            shutil.copytree(new_core_dir, core_next)
            if os.path.exists(live_core_dir):
                os.replace(live_core_dir, core_old)
            try:
                os.replace(core_next, live_core_dir)
                swapped_core = True
            except Exception:
                if os.path.exists(core_old) and not os.path.exists(live_core_dir):
                    os.replace(core_old, live_core_dir)
                raise
            finally:
                if os.path.exists(core_old):
                    shutil.rmtree(core_old, ignore_errors=True)

            # Swap ilink.py, daemon.py, and hook scripts.
            for fname, src_path, dst_path in [
                ("ilink.py", new_ilink_path, script_path),
                *(
                    [("daemon.py", new_daemon_path, live_daemon)]
                    if os.path.isfile(new_daemon_path)
                    else []
                ),
            ]:
                with open(src_path, encoding="utf-8") as f:
                    content = f.read()
                try:
                    mode = os.stat(dst_path).st_mode & 0o777
                except OSError:
                    mode = 0o644
                tmp = f"{dst_path}.tmp-update-{os.getpid()}"
                with open(tmp, "w", encoding="utf-8") as f:
                    f.write(content)
                os.chmod(tmp, mode)
                os.replace(tmp, dst_path)
                bak_file = os.path.join(backup_dir, fname)
                swapped_files.append(
                    (dst_path, bak_file if os.path.isfile(bak_file) else None)
                )

            for name, dst_sh, sh_content in hook_plan:
                try:
                    mode = os.stat(dst_sh).st_mode & 0o777
                except OSError:
                    mode = 0o755
                tmp = f"{dst_sh}.tmp-update-{os.getpid()}"
                with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                    f.write(sh_content)
                os.chmod(tmp, mode)
                os.replace(tmp, dst_sh)
                swapped_files.append((dst_sh, os.path.join(backup_dir, "hooks", name)))

            # Post-swap verification from disk: syntax + real isolated import/smoke check.
            with open(script_path, encoding="utf-8") as f:
                err = _verify_python_source(f.read())
            if err:
                raise RuntimeError(f"post-verify ilink.py: {err}")
            for name, dst_sh, _ in hook_plan:
                with open(dst_sh, encoding="utf-8") as f:
                    err = _verify_shell_source(f.read())
                if err:
                    raise RuntimeError(f"post-verify {name}: {err}")
            imp = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import sys; sys.path.insert(0, sys.argv[1]); import ilink_core",
                    install_dir,
                ],
                capture_output=True,
                text=True,
                timeout=20,
            )
            if imp.returncode != 0:
                detail = (imp.stderr or imp.stdout or "import failed").strip()[:160]
                raise RuntimeError(f"post-verify import ilink_core: {detail}")
            if os.path.isfile(os.path.join(live_core_dir, "cli.py")):
                smoke = subprocess.run(
                    [sys.executable, script_path, "health", "--offline"],
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                if smoke.returncode not in (0, 1, 2) or "verdict:" not in (smoke.stdout or ""):
                    detail = (smoke.stderr or smoke.stdout or f"exit {smoke.returncode}").strip()[:160]
                    raise RuntimeError(f"post-verify health --offline: {detail}")
        except Exception as e:
            # Rollback everything from backup_dir
            if swapped_core:
                bak_core = os.path.join(backup_dir, "ilink_core")
                if os.path.isdir(bak_core):
                    restore_tmp = os.path.join(
                        install_dir, f".ilink_core.rb-{os.getpid()}"
                    )
                    bad_tmp = os.path.join(
                        install_dir, f".ilink_core.bad-{os.getpid()}"
                    )
                    for tmp_d in (restore_tmp, bad_tmp):
                        if os.path.exists(tmp_d):
                            shutil.rmtree(tmp_d, ignore_errors=True)
                    shutil.copytree(bak_core, restore_tmp)
                    if os.path.exists(live_core_dir):
                        os.replace(live_core_dir, bad_tmp)
                    os.replace(restore_tmp, live_core_dir)
                    if os.path.exists(bad_tmp):
                        shutil.rmtree(bad_tmp, ignore_errors=True)
            for dst_path, bak_file in swapped_files:
                with contextlib.suppress(OSError):
                    if bak_file and os.path.isfile(bak_file):
                        _copy_file(bak_file, dst_path)
                    elif os.path.exists(dst_path):
                        os.remove(dst_path)
            log_event("updater", "update_failed", level="error", tag=head, error=str(e)[:120])
            print(f"UPDATE_FAILED:swap:{e}")
            print("ROLLED_BACK")
            return 1

        _clear_update_offer()
        log_event("updater", "update_ok", tag=head, mode="archive")
        print(f"UPDATE_OK:{head}")
        print("UPDATED:ilink_core")
        print("UPDATED:ilink.py")
        if os.path.isfile(new_daemon_path):
            print("UPDATED:daemon.py")
        for name, _, _ in hook_plan:
            print(f"UPDATED:{name}")
        if preserved_bridge:
            print("PRESERVED:BRIDGE")
        for line in script_lines:
            print(line)
        if contract_line:
            print(contract_line)
        return 0
    finally:
        shutil.rmtree(staging, ignore_errors=True)


# ---------------------------------------------------------------------------
# Entrypoint: archive mode (packaged) + legacy raw-file mode (single-file)
# ---------------------------------------------------------------------------

def cmd_update_to(tag: str, hook_dir: str | None = None, script_path: str | None = None) -> int:
    """Install release `<tag>` using archive mode (packaged) or legacy single-file mode."""
    tag = (tag or "").strip()
    if not tag or "/" in tag or ".." in tag:
        print("UPDATE_FAILED:bad_tag")
        return 1
    cmp = _compare_versions(cfg("VERSION"), tag)
    if cmp >= 0:
        if cmp == 0:
            print("UP_TO_DATE")
            return 0
        print("UPDATE_FAILED:not_newer")
        return 1
    if script_path is None:
        script_path = os.path.abspath(
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "ilink.py")
        )
    head = tag if tag[:1] in ("v", "V") else "v" + tag

    install_dir = os.path.dirname(os.path.abspath(script_path))
    update_lock = os.path.join(cfg("BRIDGE"), "update.lock")
    with file_lock(update_lock, fail_closed=False):
        if os.path.isdir(os.path.join(install_dir, "ilink_core")):
            return _update_from_archive(tag, head, script_path, hook_dir)
        return _update_single_file(tag, head, script_path, hook_dir)


def _update_single_file(
    tag: str, head: str, script_path: str, hook_dir: str | None
) -> int:
    # Legacy single-file update path (backward compatibility for single-file deploys & tests).
    cur_ver = cfg("VERSION")
    base = cur_ver if cur_ver[:1] in ("v", "V") else "v" + cur_ver
    get_json = hook("_github_get_json", _github_get_json)
    get_text = hook("_github_get_text", _github_get_text)
    compare = get_json(f"{cfg('UPDATE_COMPARE_URL')}/{base}...{head}")
    changed = set()
    compare_ok = False
    if isinstance(compare, dict) and isinstance(compare.get("files"), list):
        compare_ok = True
        for f in compare["files"]:
            name = f.get("filename")
            if name:
                changed.add(name)

    plan = []
    src = get_text(f"{cfg('UPDATE_RAW_BASE')}/{head}/ilink.py")
    if src is None:
        print("UPDATE_FAILED:download")
        return 1
    err = _verify_python_source(src)
    if err:
        print(f"UPDATE_FAILED:verify:ilink.py:{err[:200]}")
        return 1
    file_version = _extract_version(src)
    if file_version is None or _compare_versions(file_version, tag) != 0:
        print("UPDATE_FAILED:verify:version_mismatch")
        return 1
    published_hash = _release_ilink_sha256(head)
    if published_hash:
        actual_hash = hashlib.sha256(src.encode("utf-8")).hexdigest()
        if actual_hash != published_hash:
            print("UPDATE_FAILED:verify:hash_mismatch")
            return 1
    else:
        print(
            f"WARNING: no ilink.py sha256 in release notes for "
            f"{head}; installing without hash check",
            file=sys.stderr,
            flush=True,
        )

    preserved_bridge = False
    try:
        with open(script_path, encoding="utf-8") as f:
            old_src = f.read()
    except OSError:
        old_src = None
    if old_src is not None:
        src, preserved_bridge = _preserve_bridge(old_src, src)
        if preserved_bridge:
            err = _verify_python_source(src)
            if err:
                print(f"UPDATE_FAILED:verify:ilink.py:{err[:200]}")
                return 1
    plan.append(("ilink.py", script_path, src))

    script_lines = []
    hook_scripts = cfg("HOOK_SCRIPT_FILES")
    if hook_dir and not compare_ok:
        script_lines.append("SKIPPED:hook-scripts:compare-unavailable")
    elif hook_dir:
        for name in hook_scripts:
            target = os.path.join(hook_dir, name)
            repo_path = f"examples/muse-hook/{name}"
            if repo_path not in changed:
                script_lines.append(f"SKIPPED:{name}:unchanged")
                continue
            if not os.path.isfile(target):
                script_lines.append(f"SKIPPED:{name}:missing")
                continue
            content = get_text(f"{cfg('UPDATE_RAW_BASE')}/{head}/{repo_path}")
            if content is None:
                print("UPDATE_FAILED:download")
                return 1
            err = _verify_shell_source(content)
            if err:
                print(f"UPDATE_FAILED:verify:{name}:{err[:200]}")
                return 1
            plan.append((name, target, content))
    elif compare_ok and any(f"examples/muse-hook/{n}" in changed for n in hook_scripts):
        script_lines.append("SKIPPED:hook-scripts:no-hook-dir")

    contract_line = None
    if compare_ok and "AGENTS.md" in changed:
        content = get_text(f"{cfg('UPDATE_RAW_BASE')}/{head}/AGENTS.md")
        if content:
            plan.append(
                ("AGENTS.md.new", os.path.join(cfg("BRIDGE"), "AGENTS.md.new"), content)
            )
            contract_line = "CONTRACT:AGENTS.md.new"
        else:
            print(
                "WARNING: AGENTS.md changed in this release but its "
                "download failed; contract NOT updated — sync "
                "AGENTS.md manually",
                file=sys.stderr,
                flush=True,
            )
            contract_line = "CONTRACT:AGENTS.md:download-failed"

    backed = []
    try:
        for kind, target, content in plan:
            backup = None
            if os.path.exists(target):
                backup = target + f".bak-{head}"
                _copy_file(target, backup)
            backed.append((target, backup))
            tmp = target + f".tmp-update-{os.getpid()}"
            try:
                mode = os.stat(target).st_mode & 0o777
            except OSError:
                mode = 0o644
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(content)
            os.chmod(tmp, mode)
            os.replace(tmp, target)
        with open(script_path, encoding="utf-8") as f:
            err = _verify_python_source(f.read())
        if err:
            raise RuntimeError(f"post-verify ilink.py: {err}")
        for kind, target, content in plan:
            if kind in hook_scripts:
                with open(target, encoding="utf-8") as f:
                    err = _verify_shell_source(f.read())
                if err:
                    raise RuntimeError(f"post-verify {kind}: {err}")
    except Exception as e:
        for target, backup in backed:
            with contextlib.suppress(OSError):
                if backup:
                    os.replace(backup, target)
                else:
                    os.remove(target)
        print(f"UPDATE_FAILED:swap:{e}")
        print("ROLLED_BACK")
        return 1

    _clear_update_offer()
    print(f"UPDATE_OK:{head}")
    for kind, target, content in plan:
        if kind == "AGENTS.md.new":
            continue
        print(f"UPDATED:{kind}")
    if preserved_bridge:
        print("PRESERVED:BRIDGE")
    for line in script_lines:
        print(line)
    if contract_line:
        print(contract_line)
    if not compare_ok:
        print("COMPARE:unavailable")
    return 0


# ---------------------------------------------------------------------------
# Rollback (snapshot directory .bak-<tag>/ OR legacy single-file .bak-*)
# ---------------------------------------------------------------------------

def _newest_backup(target: str):
    d = os.path.dirname(target) or "."
    base = os.path.basename(target) + ".bak-"
    try:
        names = os.listdir(d)
    except OSError:
        return None
    cands = [
        os.path.join(d, n)
        for n in names
        if n.startswith(base) and os.path.isfile(os.path.join(d, n))
    ]
    if not cands:
        return None
    return max(cands, key=lambda p: os.stat(p).st_mtime_ns)


def _newest_snapshot_dir(install_dir: str):
    try:
        names = os.listdir(install_dir)
    except OSError:
        return None
    cands = [
        os.path.join(install_dir, n)
        for n in names
        if n.startswith(".bak-")
        and os.path.isdir(os.path.join(install_dir, n))
        and os.path.isfile(os.path.join(install_dir, n, "manifest.json"))
    ]
    if not cands:
        return None
    return max(cands, key=lambda p: os.stat(p).st_mtime_ns)


def _rollback_snapshot(
    snapshot_dir: str, script_path: str, hook_dir: str | None
) -> int:
    install_dir = os.path.dirname(os.path.abspath(script_path))
    manifest = read_json(
        os.path.join(snapshot_dir, "manifest.json"),
        default_factory=dict,
        expect_type=dict,
    )
    snap_core = os.path.join(snapshot_dir, "ilink_core")
    snap_ilink = os.path.join(snapshot_dir, "ilink.py")
    if not os.path.isdir(snap_core) or not os.path.isfile(snap_ilink):
        print("ROLLBACK_FAILED:verify:incomplete-snapshot")
        return 1

    # Verify all Python files in snapshot before touching live files.
    for rel_name, full in [
        ("ilink.py", snap_ilink),
        *(
            [("daemon.py", os.path.join(snapshot_dir, "daemon.py"))]
            if os.path.isfile(os.path.join(snapshot_dir, "daemon.py"))
            else []
        ),
    ]:
        with open(full, encoding="utf-8") as f:
            err = _verify_python_source(f.read())
        if err:
            print(f"ROLLBACK_FAILED:verify:{rel_name}:{err[:200]}")
            return 1
    for dirpath, _, filenames in os.walk(snap_core):
        for fn in sorted(filenames):
            if fn.endswith(".py"):
                full = os.path.join(dirpath, fn)
                with open(full, encoding="utf-8") as f:
                    err = _verify_python_source(f.read())
                if err:
                    print(f"ROLLBACK_FAILED:verify:{fn}:{err[:200]}")
                    return 1

    effective_hook_dir = hook_dir or manifest.get("hook_dir")
    hook_restore: list[tuple[str, str, str]] = []
    if effective_hook_dir:
        hooks_snap = os.path.join(snapshot_dir, "hooks")
        for name in manifest.get("hooks") or []:
            src_sh = os.path.join(hooks_snap, name)
            if not os.path.isfile(src_sh):
                print(f"ROLLBACK_FAILED:no-backup:{name}")
                return 1
            with open(src_sh, encoding="utf-8") as f:
                sh_txt = f.read()
            err = _verify_shell_source(sh_txt)
            if err:
                print(f"ROLLBACK_FAILED:verify:{name}:{err[:200]}")
                return 1
            hook_restore.append((name, os.path.join(effective_hook_dir, name), sh_txt))

    # Save pre-rollback snapshot so a second rollback reverses the first.
    epoch = int(get_time().time())
    pre_dir = os.path.join(install_dir, f".bak-pre-rollback-{epoch}")
    suffix = 0
    while os.path.exists(pre_dir):
        suffix += 1
        pre_dir = os.path.join(install_dir, f".bak-pre-rollback-{epoch}-{suffix}")
    os.makedirs(pre_dir, exist_ok=True)
    live_core = os.path.join(install_dir, "ilink_core")
    live_daemon = os.path.join(install_dir, "daemon.py")
    pre_manifest = {
        "tag": f"pre-rollback-{epoch}",
        "kind": "archive",
        "install_dir": install_dir,
        "hook_dir": effective_hook_dir,
        "files": [],
        "hooks": [],
    }
    if os.path.isdir(live_core):
        shutil.copytree(live_core, os.path.join(pre_dir, "ilink_core"))
    if os.path.isfile(script_path):
        _copy_file(script_path, os.path.join(pre_dir, "ilink.py"))
        pre_manifest["files"].append("ilink.py")
    if os.path.isfile(live_daemon):
        _copy_file(live_daemon, os.path.join(pre_dir, "daemon.py"))
        pre_manifest["files"].append("daemon.py")
    if hook_restore:
        os.makedirs(os.path.join(pre_dir, "hooks"), exist_ok=True)
        for name, dst_sh, _ in hook_restore:
            if os.path.isfile(dst_sh):
                _copy_file(dst_sh, os.path.join(pre_dir, "hooks", name))
                pre_manifest["hooks"].append(name)
    save_json_atomic(os.path.join(pre_dir, "manifest.json"), pre_manifest, mode=0o644)

    # Restore package directory and files atomically.
    core_next = os.path.join(install_dir, f".ilink_core.rb-{os.getpid()}")
    core_old = os.path.join(install_dir, f".ilink_core.old-{os.getpid()}")
    if os.path.exists(core_next):
        shutil.rmtree(core_next)
    if os.path.exists(core_old):
        shutil.rmtree(core_old)
    shutil.copytree(snap_core, core_next)
    if os.path.exists(live_core):
        os.replace(live_core, core_old)
    os.replace(core_next, live_core)
    if os.path.exists(core_old):
        shutil.rmtree(core_old, ignore_errors=True)

    restored = ["ilink_core"]
    for fname, dst in [("ilink.py", script_path), ("daemon.py", live_daemon)]:
        src = os.path.join(snapshot_dir, fname)
        if os.path.isfile(src):
            tmp = f"{dst}.tmp-rollback-{os.getpid()}"
            _copy_file(src, tmp)
            os.replace(tmp, dst)
            restored.append(fname)

    for name, dst_sh, sh_txt in hook_restore:
        try:
            mode = os.stat(dst_sh).st_mode & 0o777
        except OSError:
            mode = 0o755
        tmp = f"{dst_sh}.tmp-rollback-{os.getpid()}"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(sh_txt)
        os.chmod(tmp, mode)
        os.replace(tmp, dst_sh)
        restored.append(name)

    health_verdict = None
    try:
        proc = subprocess.run(
            [sys.executable, script_path, "health", "--offline"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        for line in proc.stdout.splitlines():
            if line.startswith("verdict: "):
                health_verdict = line.split("verdict: ", 1)[1]
                break
    except Exception:
        pass

    snap_name = os.path.basename(snapshot_dir)
    log_event("updater", "rollback_ok", backup=snap_name)
    print(f"ROLLBACK_OK:{snap_name}")
    for item in restored:
        print(f"RESTORED:{item} from {snap_name}")
    if health_verdict:
        print(f"HEALTH:{health_verdict}")
    return 0


def cmd_rollback(hook_dir: str | None = None, script_path: str | None = None) -> int:
    if script_path is None:
        script_path = os.path.abspath(
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "ilink.py")
        )
    install_dir = os.path.dirname(os.path.abspath(script_path))
    update_lock = os.path.join(cfg("BRIDGE"), "update.lock")
    with file_lock(update_lock, fail_closed=False):
        snap = _newest_snapshot_dir(install_dir)
        legacy = _newest_backup(script_path)
        if snap and (
            legacy is None
            or os.stat(snap).st_mtime_ns >= os.stat(legacy).st_mtime_ns
        ):
            return _rollback_snapshot(snap, script_path, hook_dir)
        return _rollback_legacy(script_path, hook_dir)


def _rollback_legacy(script_path: str, hook_dir: str | None) -> int:
    # Legacy single-file rollback path.
    targets = [("ilink.py", script_path)]
    if hook_dir:
        for name in cfg("HOOK_SCRIPT_FILES"):
            targets.append((name, os.path.join(hook_dir, name)))
    plan = []
    for kind, target in targets:
        backup = _newest_backup(target)
        if backup is None:
            print(f"ROLLBACK_FAILED:no-backup:{kind}")
            return 1
        try:
            with open(backup, encoding="utf-8") as f:
                content = f.read()
        except OSError as e:
            print(f"ROLLBACK_FAILED:read:{kind}:{type(e).__name__}")
            return 1
        err = (
            _verify_python_source(content)
            if kind == "ilink.py"
            else _verify_shell_source(content)
        )
        if err:
            print(f"ROLLBACK_FAILED:verify:{kind}:{err[:200]}")
            return 1
        plan.append((kind, target, backup, content))

    epoch = int(get_time().time())
    for kind, target, backup, content in plan:
        if os.path.exists(target):
            _copy_file(target, target + f".bak-pre-rollback-{epoch}")
        tmp = target + f".tmp-rollback-{os.getpid()}"
        try:
            mode = os.stat(target).st_mode & 0o777
        except OSError:
            mode = 0o644
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(content)
        os.chmod(tmp, mode)
        os.replace(tmp, target)

    health_verdict = None
    try:
        proc = subprocess.run(
            [sys.executable, script_path, "health", "--offline"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        for line in proc.stdout.splitlines():
            if line.startswith("verdict: "):
                health_verdict = line.split("verdict: ", 1)[1]
                break
    except Exception:
        pass
    print(f"ROLLBACK_OK:{os.path.basename(plan[0][2])}")
    for kind, target, backup, content in plan:
        print(f"RESTORED:{kind} from {os.path.basename(backup)}")
    if health_verdict:
        print(f"HEALTH:{health_verdict}")
    return 0
