"""Tests for the Omarchy plugin installer. Every install targets a temp dir, never the live plugin."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from kessel.adapters.omarchy import install

EXPECTED = {"manifest.json", "BarWidget.qml", "i18n/en.json", "i18n/es.json"}


def run(*args: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = install.main(list(args))
    return code, out.getvalue(), err.getvalue()


def tree(root: Path) -> set[str]:
    return {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}


class AssetTests(unittest.TestCase):
    def test_expected_files_are_packaged(self):
        self.assertEqual({p.as_posix() for p in install.plugin_files()}, EXPECTED)

    def test_no_hardcoded_home_paths(self):
        for rel in install.plugin_files():
            text = (install.PLUGIN_DIR / rel).read_text(encoding="utf-8")
            self.assertNotIn("/home/", text, rel)

    def test_manifest_and_i18n_are_valid(self):
        manifest = json.loads((install.PLUGIN_DIR / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["id"], install.PLUGIN_ID)
        self.assertTrue((install.PLUGIN_DIR / manifest["entryPoints"]["barWidget"]).is_file())
        for name in ("en", "es"):
            json.loads((install.PLUGIN_DIR / "i18n" / f"{name}.json").read_text(encoding="utf-8"))

    def test_widget_has_layer_shell_overlay(self):
        self.assertIn("WlrLayershell", (install.PLUGIN_DIR / "BarWidget.qml").read_text(encoding="utf-8"))


class InstallerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.target = Path(tmp.name) / "plugins" / install.PLUGIN_ID

    def test_install_copies_every_asset(self):
        code, _, _ = run("--target-dir", str(self.target))
        self.assertEqual(code, 0)
        self.assertEqual(tree(self.target), EXPECTED)
        for rel in EXPECTED:
            self.assertEqual((self.target / rel).read_bytes(), (install.PLUGIN_DIR / rel).read_bytes())

    def test_dry_run_changes_nothing(self):
        code, out, _ = run("--dry-run", "--target-dir", str(self.target))
        self.assertEqual(code, 0)
        self.assertIn("DRY-RUN", out)
        self.assertFalse(self.target.exists())

    def test_reinstall_is_idempotent(self):
        run("--target-dir", str(self.target))
        stamps = {rel: (self.target / rel).stat().st_mtime_ns for rel in EXPECTED}
        code, out, _ = run("--target-dir", str(self.target))
        self.assertEqual(code, 0)
        self.assertIn("al día", out)
        self.assertEqual(stamps, {rel: (self.target / rel).stat().st_mtime_ns for rel in EXPECTED})

    def test_reinstall_repairs_a_modified_file(self):
        run("--target-dir", str(self.target))
        (self.target / "BarWidget.qml").write_text("broken", encoding="utf-8")
        run("--target-dir", str(self.target))
        self.assertEqual(tree(self.target), EXPECTED)
        self.assertNotEqual((self.target / "BarWidget.qml").read_text(encoding="utf-8"), "broken")

    def test_uninstall_removes_plugin_and_empty_dirs(self):
        run("--target-dir", str(self.target))
        code, _, _ = run("--uninstall", "--target-dir", str(self.target))
        self.assertEqual(code, 0)
        self.assertFalse(self.target.exists())
        self.assertTrue(self.target.parent.exists())

    def test_uninstall_dry_run_and_missing(self):
        run("--target-dir", str(self.target))
        code, out, _ = run("--uninstall", "--dry-run", "--target-dir", str(self.target))
        self.assertEqual((code, tree(self.target)), (0, EXPECTED))
        self.assertIn("DRY-RUN", out)
        run("--uninstall", "--target-dir", str(self.target))
        code, out, _ = run("--uninstall", "--target-dir", str(self.target))
        self.assertEqual(code, 0)
        self.assertIn("nada instalado", out)

    def test_uninstall_keeps_user_files(self):
        run("--target-dir", str(self.target))
        (self.target / "notes.txt").write_text("mine", encoding="utf-8")
        run("--uninstall", "--target-dir", str(self.target))
        self.assertEqual(tree(self.target), {"notes.txt"})

    def test_foreign_directory_is_never_touched(self):
        self.target.mkdir(parents=True)
        (self.target / "manifest.json").write_text('{"id": "someone.else"}', encoding="utf-8")
        for args in ((), ("--uninstall",)):
            code, _, err = run(*args, "--target-dir", str(self.target))
            self.assertEqual(code, 1)
            self.assertIn("no es el plugin", err)
        self.assertEqual(tree(self.target), {"manifest.json"})
        self.assertIn("someone.else", (self.target / "manifest.json").read_text(encoding="utf-8"))

    def test_default_target_follows_xdg_config_home(self):
        with tempfile.TemporaryDirectory() as tmp, unittest.mock.patch.dict("os.environ", {"XDG_CONFIG_HOME": tmp}):
            self.assertEqual(install.default_target(), Path(tmp) / "omarchy" / "plugins" / install.PLUGIN_ID)


if __name__ == "__main__":
    unittest.main()
