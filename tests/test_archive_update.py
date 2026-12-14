#!/usr/bin/env python3
"""Tests for `.tar.gz` release archive self-update and directory-level rollback."""
import contextlib
import hashlib
import io
import os
import re
import shutil
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
DATA_DIR = tempfile.mkdtemp(prefix="ilink-test-arch-data-")
os.environ["ILINK_DATA_DIR"] = DATA_DIR
import ilink  # noqa: E402


def _make_tar_gz(files: dict[str, str], *, extra_members=None) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, content in files.items():
            raw = content.encode("utf-8")
            ti = tarfile.TarInfo(name=name)
            ti.size = len(raw)
            ti.mode = 0o755 if name.endswith(".sh") else 0o644
            tf.addfile(ti, io.BytesIO(raw))
        for ti, data in (extra_members or []):
            tf.addfile(ti, io.BytesIO(data) if data is not None else None)
    return buf.getvalue()


class ArchiveUpdateAndRollbackTest(unittest.TestCase):
    def setUp(self):
        self._orig_version = ilink.VERSION
        self.addCleanup(setattr, ilink, "VERSION", self._orig_version)
        ilink.BRIDGE = DATA_DIR
        ilink.VERSION = "1.3.2"
        ilink.UPDATE_OFFER_FILE = os.path.join(DATA_DIR, "update_offer.json")
        self.install_dir = tempfile.mkdtemp(prefix="ilink-test-arch-inst-")
        self.hook_dir = tempfile.mkdtemp(prefix="ilink-test-arch-hooks-")
        self.addCleanup(shutil.rmtree, self.install_dir, ignore_errors=True)
        self.addCleanup(shutil.rmtree, self.hook_dir, ignore_errors=True)

        os.makedirs(os.path.join(self.install_dir, "ilink_core"))
        self.script_path = os.path.join(self.install_dir, "ilink.py")
        with open(self.script_path, "w", encoding="utf-8") as f:
            f.write('VERSION = "1.3.2"\nBRIDGE = "/custom/prod/data"\nprint("old")\n')
        with open(os.path.join(self.install_dir, "ilink_core", "__init__.py"), "w", encoding="utf-8") as f:
            f.write('VERSION = "1.3.2"\n')
        with open(os.path.join(self.install_dir, "ilink_core", "config.py"), "w", encoding="utf-8") as f:
            f.write('VERSION = "1.3.2"\n')
        with open(os.path.join(self.install_dir, "daemon.py"), "w", encoding="utf-8") as f:
            f.write('print("old daemon")\n')
        with open(os.path.join(self.install_dir, "AGENTS.md"), "w", encoding="utf-8") as f:
            f.write("# old contract\n")
        for sh in ("ilink-watch.sh", "ilink-warm-wait.sh"):
            with open(os.path.join(self.hook_dir, sh), "w", encoding="utf-8", newline="\n") as f:
                f.write("#!/usr/bin/env bash\necho old\n")

    def _valid_archive(self, version="1.4.0", core_cfg=None, watch_sh=None):
        prefix = f"wechat-ilink-muse-bridge-{version}"
        return _make_tar_gz({
            f"{prefix}/ilink.py": f'VERSION = "{version}"\nBRIDGE = "./data"\nprint("new")\n',
            f"{prefix}/ilink_core/__init__.py": f'VERSION = "{version}"\n',
            f"{prefix}/ilink_core/config.py": core_cfg or f'VERSION = "{version}"\n',
            f"{prefix}/daemon.py": 'print("new daemon")\n',
            f"{prefix}/AGENTS.md": "# updated contract\n",
            f"{prefix}/examples/muse-hook/ilink-watch.sh": watch_sh or "#!/usr/bin/env bash\necho new-watch\n",
            f"{prefix}/examples/muse-hook/ilink-warm-wait.sh": "#!/usr/bin/env bash\necho new-warm\n",
        })

    def _run_update(self, tag, tar_bytes, release_body=""):
        rel_json = {
            "body": release_body,
            "assets": [{"name": f"bridge-{tag}.tar.gz", "browser_download_url": "https://example.invalid/r.tar.gz"}],
        }
        buf = io.StringIO()
        with mock.patch.object(ilink, "_github_get_json", return_value=rel_json), \
                mock.patch.object(ilink, "_github_get_bytes", return_value=tar_bytes), \
                contextlib.redirect_stdout(buf):
            rc = ilink.cmd_update_to(tag, hook_dir=self.hook_dir, script_path=self.script_path)
        return rc, buf.getvalue()

    def test_archive_upgrade_preserves_bridge_and_supports_reversible_rollback(self):
        tar_bytes = self._valid_archive("1.4.0")
        sha = hashlib.sha256(tar_bytes).hexdigest()
        rc, out = self._run_update("v1.4.0", tar_bytes, release_body=f"archive sha256: {sha}")
        self.assertEqual(rc, 0, out)
        self.assertIn("UPDATE_OK:v1.4.0", out)
        self.assertIn("UPDATED:ilink_core", out)
        self.assertIn("UPDATED:ilink.py", out)
        self.assertIn("UPDATED:daemon.py", out)
        self.assertIn("PRESERVED:BRIDGE", out)
        self.assertIn("CONTRACT:AGENTS.md.new", out)

        with open(self.script_path, encoding="utf-8") as f:
            ilink_src = f.read()
        self.assertIn('BRIDGE = "/custom/prod/data"', ilink_src)
        self.assertIn('VERSION = "1.4.0"', ilink_src)
        with open(os.path.join(self.install_dir, "ilink_core", "config.py"), encoding="utf-8") as f:
            self.assertIn('VERSION = "1.4.0"', f.read())
        with open(os.path.join(self.hook_dir, "ilink-watch.sh"), encoding="utf-8") as f:
            self.assertIn("new-watch", f.read())
        self.assertTrue(os.path.isdir(os.path.join(self.install_dir, ".bak-v1.4.0")))

        # Rollback restores v1.3.2 across package, facade, daemon, and hooks.
        rb_buf = io.StringIO()
        with contextlib.redirect_stdout(rb_buf):
            rb_rc = ilink.cmd_rollback(hook_dir=self.hook_dir, script_path=self.script_path)
        self.assertEqual(rb_rc, 0, rb_buf.getvalue())
        self.assertIn("ROLLBACK_OK:.bak-v1.4.0", rb_buf.getvalue())
        with open(os.path.join(self.install_dir, "ilink_core", "config.py"), encoding="utf-8") as f:
            self.assertIn('VERSION = "1.3.2"', f.read())
        with open(os.path.join(self.hook_dir, "ilink-watch.sh"), encoding="utf-8") as f:
            self.assertIn("echo old", f.read())

        # Second rollback flips cleanly back to v1.4.0 via .bak-pre-rollback-*.
        rb2_buf = io.StringIO()
        with contextlib.redirect_stdout(rb2_buf):
            rb2_rc = ilink.cmd_rollback(hook_dir=self.hook_dir, script_path=self.script_path)
        self.assertEqual(rb2_rc, 0, rb2_buf.getvalue())
        with open(os.path.join(self.install_dir, "ilink_core", "config.py"), encoding="utf-8") as f:
            self.assertIn('VERSION = "1.4.0"', f.read())

    def test_archive_hash_mismatch_rejected(self):
        tar_bytes = self._valid_archive("1.4.0")
        rc, out = self._run_update("v1.4.0", tar_bytes, release_body="archive sha256: " + "0" * 64)
        self.assertEqual(rc, 1)
        self.assertIn("UPDATE_FAILED:verify:hash_mismatch", out)
        with open(self.script_path, encoding="utf-8") as f:
            self.assertIn('VERSION = "1.3.2"', f.read())

    def test_archive_path_traversal_and_symlinks_blocked(self):
        evil_tar = _make_tar_gz({"../escape.py": "print('pwn')\n"})
        rc, out = self._run_update("v1.4.0", evil_tar)
        self.assertEqual(rc, 1)
        self.assertIn("UPDATE_FAILED:verify:archive", out)

        sym = tarfile.TarInfo(name="pkg/evil_link")
        sym.type = tarfile.SYMTYPE
        sym.linkname = "/etc/passwd"
        sym_tar = _make_tar_gz({"pkg/ilink.py": 'VERSION = "1.4.0"\n'}, extra_members=[(sym, None)])
        rc2, out2 = self._run_update("v1.4.0", sym_tar)
        self.assertEqual(rc2, 1)
        self.assertIn("UPDATE_FAILED:verify:archive", out2)

    def test_archive_syntax_error_in_package_replaces_nothing(self):
        bad_tar = self._valid_archive("1.4.0", core_cfg='VERSION = "1.4.0"\ndef broken(:\n')
        rc, out = self._run_update("v1.4.0", bad_tar)
        self.assertEqual(rc, 1)
        self.assertIn("UPDATE_FAILED:verify:", out)
        with open(os.path.join(self.install_dir, "ilink_core", "config.py"), encoding="utf-8") as f:
            self.assertIn('VERSION = "1.3.2"', f.read())

    def test_update_source_points_to_qinyz910_and_real_package_archive_upgrades_end_to_end(self):
        from ilink_core import config as cfg_mod, updater as upd_mod

        self.assertEqual(cfg_mod.UPDATE_REPO, "Qinyz910/wechat-ilink-muse-bridge")
        for url in (
            cfg_mod.VERSION_CHECK_URL,
            cfg_mod.UPDATE_RAW_BASE,
            cfg_mod.UPDATE_COMPARE_URL,
            cfg_mod.UPDATE_RELEASE_URL,
            cfg_mod.UPDATE_ARCHIVE_URL,
        ):
            self.assertIn("Qinyz910/wechat-ilink-muse-bridge", url)
        notify_msg = upd_mod._update_notify_text("v1.4.0", {})
        self.assertIn("https://github.com/Qinyz910/wechat-ilink-muse-bridge/releases/tag/v1.4.0", notify_msg)

        # Use a real writable custom BRIDGE path so post-swap `health --offline` succeeds.
        custom_bridge = os.path.join(self.install_dir, "custom-prod-data")
        with open(self.script_path, "w", encoding="utf-8") as f:
            f.write(f'VERSION = "1.3.2"\nBRIDGE = {custom_bridge!r}\nprint("old")\n')

        # Build a realistic tarball mirroring `.github/workflows/release.yml` using the real codebase.
        pkg_files = {}
        prefix = "wechat-ilink-muse-bridge-v1.4.0"
        ver_re = re.compile(r'^VERSION\s*=\s*"[^"]+"', re.MULTILINE)
        for rel in ("ilink.py", "daemon.py", "AGENTS.md",
                    "examples/muse-hook/ilink-watch.sh",
                    "examples/muse-hook/ilink-warm-wait.sh"):
            with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
                src = f.read()
            if rel == "ilink.py":
                src = ver_re.sub('VERSION = "1.4.0"', src, count=1)
            pkg_files[f"{prefix}/{rel}"] = src
        core_root = os.path.join(ROOT, "ilink_core")
        for fn in sorted(os.listdir(core_root)):
            if fn.endswith(".py"):
                with open(os.path.join(core_root, fn), encoding="utf-8") as f:
                    src = f.read()
                if fn in ("config.py", "__init__.py"):
                    src = ver_re.sub('VERSION = "1.4.0"', src, count=1)
                pkg_files[f"{prefix}/ilink_core/{fn}"] = src

        tar_bytes = _make_tar_gz(pkg_files)
        sha = hashlib.sha256(tar_bytes).hexdigest()
        rc, out = self._run_update(
            "v1.4.0", tar_bytes, release_body=f"archive sha256: {sha}"
        )
        self.assertEqual(rc, 0, out)
        self.assertIn("UPDATE_OK:v1.4.0", out)
        self.assertIn("UPDATED:ilink_core", out)
        self.assertIn("UPDATED:ilink-watch.sh", out)
        self.assertIn("UPDATED:ilink-warm-wait.sh", out)
        self.assertIn("PRESERVED:BRIDGE", out)

        # Verify the newly installed real package runs `--version` cleanly.
        import subprocess
        ver_proc = subprocess.run(
            [sys.executable, self.script_path, "--version"],
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(ver_proc.returncode, 0, ver_proc.stderr)
        self.assertIn("1.4.0", ver_proc.stdout)

        # Verify rollback restores the original installation cleanly.
        rb_buf = io.StringIO()
        with contextlib.redirect_stdout(rb_buf):
            rb_rc = ilink.cmd_rollback(hook_dir=self.hook_dir, script_path=self.script_path)
        self.assertEqual(rb_rc, 0, rb_buf.getvalue())
        self.assertIn("ROLLBACK_OK:.bak-v1.4.0", rb_buf.getvalue())


if __name__ == "__main__":
    unittest.main()
