"""Phase 1D: Windows packaging, ``setup`` and ``uninstall`` (fakes, runnable on Linux and Windows).

The platform is injected through ``Context.platform`` / ``Context.executable`` so every test runs
unchanged on Linux and Windows without touching the real home, AppData or the registry.
"""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import tomllib
import unittest
from argparse import Namespace
from pathlib import Path
from unittest import mock

from kessel.cli import setup_cmd as sc
from kessel.cli import uninstall_cmd

ROOT = Path(__file__).resolve().parents[2]


class WinEnv:
    """A throwaway Windows home (AppData/Local + AppData/Roaming) with a fake venv."""

    def __init__(self, test, *, binaries=(), lang="en_US.UTF-8", tty=False, answer="n", env_extra=None):
        self.tmp = tempfile.TemporaryDirectory()
        test.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.home = self.base / "home"
        self.local = self.base / "Local"
        self.roaming = self.base / "Roaming"
        self.home.mkdir()
        self.local.mkdir()
        self.roaming.mkdir()
        self.venv = self.local / "kessel" / "venv"
        self.executable = self.venv / "Scripts" / "python.exe"
        self.executable.parent.mkdir(parents=True)
        self.executable.write_text("", encoding="utf-8")
        self.binaries = set(binaries)
        self.calls = []
        self.prompts = []
        self.out, self.err = io.StringIO(), io.StringIO()
        self.env = {
            "USERPROFILE": str(self.home),
            "HOME": str(self.home),
            "LOCALAPPDATA": str(self.local),
            "APPDATA": str(self.roaming),
            "LANG": lang,
            **(env_extra or {}),
        }
        self.ctx = sc.Context(
            home=self.home, config_home=self.home / ".config", env=self.env,
            which=lambda name: f"/usr/bin/{name}" if name in self.binaries else None,
            run=self._run, input_fn=self._input, is_tty=lambda: tty, out=self.out, err=self.err,
            platform="win32", executable=self.executable)
        self.answer = answer

    def _run(self, cmd, **_kw):
        self.calls.append(cmd)
        return type("Proc", (), {"returncode": 0, "stdout": ""})()

    def _input(self, prompt):
        self.prompts.append(prompt)
        return self.answer

    def args(self, **kw):
        base = dict(harness=None, dry_run=False, uninstall=False, install_deps=False, ocr_lang=[])
        base.update(kw)
        return Namespace(**base)

    def run(self, **kw):
        return sc.run_setup(self.args(**kw), self.ctx)

    def tree(self):
        return sorted(str(p.relative_to(self.base)) for p in self.base.rglob("*") if p.is_file())

    @property
    def kessel_exe(self) -> str:
        return str(self.venv / "Scripts" / "kessel.exe")


class PyprojectTests(unittest.TestCase):
    def test_windows_extra_and_classifier(self):
        data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        extras = data["project"]["optional-dependencies"]["windows"]
        joined = "\n".join(extras).lower()
        for pkg in ("comtypes", "pillow", "numpy", "rapidocr-onnxruntime"):
            self.assertIn(pkg, joined)
        for line in extras:
            self.assertIn("sys_platform", line)
            self.assertIn("win32", line)
        self.assertIn("Operating System :: Microsoft :: Windows", data["project"]["classifiers"])
        self.assertIn("Operating System :: POSIX :: Linux", data["project"]["classifiers"])


class WindowsHarnessPaths(unittest.TestCase):
    HARNESSES = ["claude", "opencode", "codex", "antigravity", "hermes"]

    def test_windows_locations_follow_the_real_harness_conventions(self):
        e = WinEnv(self)
        table = sc.harness_table(e.ctx)
        self.assertEqual(table["claude"].config, e.home / ".claude.json")
        self.assertEqual(table["claude"].skills, e.home / ".claude" / "skills")
        self.assertEqual(table["opencode"].config, e.home / ".config" / "opencode" / "opencode.json")
        self.assertEqual(table["opencode"].skills, e.home / ".config" / "opencode" / "skills")
        self.assertEqual(table["codex"].config, e.home / ".codex" / "config.toml")
        self.assertEqual(table["antigravity"].config, e.home / ".gemini" / "config" / "mcp_config.json")
        self.assertEqual(table["hermes"].config, e.home / ".hermes" / "config.yaml")
        # APPDATA is for kessel's own config, never OpenCode's (verified with `opencode debug paths`).
        self.assertFalse(str(table["opencode"].config).startswith(str(e.roaming)))

    def test_claude_respects_claude_config_dir_on_windows(self):
        e = WinEnv(self)
        custom = e.base / "claude-cfg"
        e.env["CLAUDE_CONFIG_DIR"] = str(custom)
        table = sc.harness_table(e.ctx)
        self.assertEqual(table["claude"].config, custom / ".claude.json")
        self.assertEqual(table["claude"].skills, custom / "skills")
        e.run(harness=["claude"])
        self.assertTrue((custom / ".claude.json").is_file())
        self.assertTrue((custom / "skills" / "kessel" / "SKILL.md").is_file())
        self.assertFalse((e.home / ".claude.json").exists())

    def test_codex_and_hermes_home_overrides(self):
        e = WinEnv(self, env_extra={"CODEX_HOME": "D:/codex", "HERMES_HOME": "D:/hermes"})
        table = sc.harness_table(e.ctx)
        self.assertEqual(table["codex"].config, Path("D:/codex/config.toml"))
        self.assertEqual(table["hermes"].config, Path("D:/hermes/config.yaml"))

    def test_detection_uses_windows_roots_and_binaries(self):
        e = WinEnv(self, binaries={"codex"})
        (e.home / ".config" / "opencode").mkdir(parents=True)
        self.assertEqual(sc.detect_harnesses(e.ctx), ["opencode", "codex"])


class WindowsWiring(unittest.TestCase):
    HARNESSES = ["claude", "opencode", "codex", "antigravity", "hermes"]

    def test_mcp_command_is_the_venv_scripts_exe_in_every_harness(self):
        e = WinEnv(self)
        for name in self.HARNESSES:
            with self.subTest(harness=name):
                self.assertEqual(e.run(harness=[name]), 0, e.err.getvalue())
        claude = json.loads((e.home / ".claude.json").read_text(encoding="utf-8"))
        self.assertEqual(claude["mcpServers"]["kessel"]["command"], e.kessel_exe)
        self.assertEqual(claude["mcpServers"]["kessel"]["args"], ["serve-mcp", "--tools", sc.LEAN_TOOLS])
        opencode = json.loads((e.home / ".config" / "opencode" / "opencode.json").read_text(encoding="utf-8"))
        self.assertEqual(opencode["mcp"]["kessel"]["command"][0], e.kessel_exe)
        antigravity = json.loads((e.home / ".gemini" / "config" / "mcp_config.json").read_text(encoding="utf-8"))
        self.assertEqual(antigravity["mcpServers"]["kessel"]["command"], e.kessel_exe)
        codex = tomllib.loads((e.home / ".codex" / "config.toml").read_text(encoding="utf-8"))
        self.assertEqual(codex["mcp_servers"]["kessel"]["command"], e.kessel_exe)
        hermes = (e.home / ".hermes" / "config.yaml").read_text(encoding="utf-8")
        self.assertIn(json.dumps(e.kessel_exe), hermes)
        self.assertIn("kessel_run,kessel_windows,kessel_media,kessel_doctor", hermes)

    def test_windows_roundtrip_is_idempotent_and_uninstall_restores_user_content(self):
        e = WinEnv(self)
        (e.home / ".claude.json").write_text(json.dumps({"x": 1, "mcpServers": {"o": {"command": "c"}}}))
        (e.home / ".codex").mkdir()
        (e.home / ".codex" / "config.toml").write_text('model = "m"\n')
        self.assertEqual(e.run(harness=self.HARNESSES), 0, e.err.getvalue())
        before = {p: (e.base / p).read_bytes() for p in e.tree()}
        backups = [p for p in e.tree() if ".kessel.bak" in p]
        self.assertEqual(e.run(harness=self.HARNESSES), 0, e.err.getvalue())
        self.assertEqual({p: (e.base / p).read_bytes() for p in e.tree()}, before)
        self.assertEqual([p for p in e.tree() if ".kessel.bak" in p], backups)
        self.assertEqual(e.run(harness=self.HARNESSES, uninstall=True), 0, e.err.getvalue())
        self.assertEqual(json.loads((e.home / ".claude.json").read_text()), {"x": 1, "mcpServers": {"o": {"command": "c"}}})
        self.assertEqual((e.home / ".codex" / "config.toml").read_text(), 'model = "m"\n')
        self.assertFalse(list(e.base.rglob("SKILL.md")))

    def test_windows_dry_run_touches_nothing(self):
        e = WinEnv(self)
        (e.home / ".claude").mkdir()
        before = e.tree()
        self.assertEqual(e.run(dry_run=True), 0)
        self.assertEqual(e.tree(), before)
        self.assertIn("[dry-run] claude: create the Kessel MCP entry", e.out.getvalue())
        self.assertIn("Dry run: nothing was changed.", e.out.getvalue())


class WindowsDependencyHints(unittest.TestCase):
    def test_hints_name_winget_pip_extra_vcredist_and_tessdata_fast(self):
        e = WinEnv(self, binaries={"omarchy", "omarchy-pkg-missing", "winget", "pip"}, tty=True, answer="y")
        self.assertEqual(e.run(dry_run=True, install_deps=True), 0)
        out = e.out.getvalue()
        self.assertEqual(e.calls, [])  # hints only, never executes a package manager
        self.assertEqual(e.prompts, [])
        self.assertIn("winget install UB-Mannheim.TesseractOCR", out)
        self.assertIn('pip install -e ".[windows]"', out)
        self.assertIn("winget install Microsoft.VCRedist.2015+.x64", out)
        self.assertIn("tessdata_fast", out)
        self.assertIn("spa.traineddata", out)
        self.assertNotIn("omarchy", out.lower())
        self.assertNotIn("pacman", out.lower())
        self.assertNotIn("omarchy", e.err.getvalue().lower())

    def test_extra_langs_get_their_own_tessdata_fast_hint(self):
        e = WinEnv(self)
        self.assertEqual(e.run(harness=["claude"], dry_run=True, ocr_lang=["fra"]), 0)
        out = e.out.getvalue()
        self.assertIn("fra.traineddata", out)
        self.assertIn("tessdata_fast", out)

    def test_uninstall_does_not_print_or_run_dependency_hints(self):
        e = WinEnv(self, binaries={"omarchy", "omarchy-pkg-missing"})
        self.assertEqual(e.run(harness=["claude"], uninstall=True, install_deps=True), 0)
        self.assertEqual(e.calls, [])
        self.assertNotIn("winget", e.out.getvalue())
        self.assertNotIn("omarchy", e.out.getvalue().lower())


class WindowsUninstall(unittest.TestCase):
    def make_home(self, test):
        e = WinEnv(test)
        e.data = e.local / "kessel"
        e.config = e.roaming / "kessel"
        e.venv = e.data / "venv"
        e.bin = e.data / "bin"
        (e.venv / "Scripts").mkdir(parents=True, exist_ok=True)
        (e.venv / "Scripts" / "kessel.exe").write_text("exe", encoding="utf-8")
        e.bin.mkdir(parents=True, exist_ok=True)
        shim = e.bin / "kessel.cmd"
        shim.write_text(f'@echo off\r\n"{e.venv / "Scripts" / "kessel.exe"}" %*\r\n', encoding="utf-8")
        e.shim = shim
        foreign = e.bin / "foreign.cmd"
        foreign.write_text("@echo off\r\nother.exe %*\r\n", encoding="utf-8")
        e.foreign = foreign
        (e.data / "engram.db").write_text("db", encoding="utf-8")
        (e.data / "brave-cdp-profile").mkdir()
        (e.config / "cdp.json").parent.mkdir(parents=True, exist_ok=True)
        (e.config / "cdp.json").write_text("{}", encoding="utf-8")
        (e.home / ".claude").mkdir()
        (e.home / ".claude.json").write_text("{}", encoding="utf-8")
        e.backup = e.home / ".claude.json.kessel.bak"
        e.backup.write_text("{}", encoding="utf-8")
        e.unwired = 0
        test.addCleanup(setattr, uninstall_cmd, "_unwire", uninstall_cmd._unwire)
        patcher = mock.patch.object(uninstall_cmd, "_unwire", lambda ctx: setattr(e, "unwired", e.unwired + 1))
        patcher.start()
        test.addCleanup(patcher.stop)
        return e

    def run_cli(self, e, *argv):
        parser = __import__("argparse").ArgumentParser()
        uninstall_cmd.add_arguments(parser)
        parsed = parser.parse_args([*argv])
        return uninstall_cmd.run_uninstall(parsed, e.ctx)


    def test_symlinked_windows_launcher_is_removed_but_foreign_target_is_kept(self):
        e = self.make_home(self)
        link = e.bin / "kessel.exe"
        try:
            link.symlink_to(e.venv / "Scripts" / "kessel.exe")
        except OSError as exc:
            self.skipTest(f"symlinks unavailable: {exc}")
        other = e.bin / "kessel.bat"
        try:
            other.symlink_to(e.foreign)
        except OSError as exc:
            self.skipTest(f"symlinks unavailable: {exc}")
        self.assertEqual(self.run_cli(e, "--yes"), 0)
        self.assertFalse(link.exists() or link.is_symlink())
        self.assertTrue(other.is_symlink() and other.resolve() == e.foreign.resolve())

    def test_default_dirs_fall_back_to_appdata_under_home(self):
        e = WinEnv(self)
        e.env.pop("LOCALAPPDATA")
        e.env.pop("APPDATA")
        parser = __import__("argparse").ArgumentParser()
        uninstall_cmd.add_arguments(parser)
        steps = uninstall_cmd.plan(parser.parse_args(["--purge"]), e.ctx)
        shown = "\n".join(s.shown for s in steps)
        self.assertIn(str(e.home / "AppData" / "Local" / "kessel"), shown)
        self.assertIn(str(e.home / "AppData" / "Roaming" / "kessel"), shown)

    def test_default_paths_use_localappdata_and_appdata(self):
        e = self.make_home(self)
        parser = __import__("argparse").ArgumentParser()
        uninstall_cmd.add_arguments(parser)
        args = parser.parse_args([])
        steps = uninstall_cmd.plan(args, e.ctx)
        shown = "\n".join(s.shown for s in steps)
        self.assertIn(str(e.data / "venv"), shown)
        self.assertNotIn("~/.local", shown)
        self.assertFalse([s for s in steps if "omarchy" in s.label.lower()])
        purge_args = parser.parse_args(["--purge"])
        shown = "\n".join(s.shown for s in uninstall_cmd.plan(purge_args, e.ctx))
        self.assertIn(str(e.config), shown)
        self.assertIn(str(e.data), shown)

    def test_dry_run_prints_plan_and_changes_nothing(self):
        e = self.make_home(self)
        self.assertEqual(self.run_cli(e, "--purge", "--dry-run"), 0)
        out = e.out.getvalue()
        self.assertIn("Remove the venv", out)
        self.assertIn("Remove the Kessel data", out)
        self.assertIn("Remove the Kessel config", out)
        self.assertIn("Dry run: nothing was changed.", out)
        self.assertEqual(e.unwired, 0)
        self.assertTrue(e.venv.exists() and e.data.exists() and e.config.exists() and e.backup.exists())
        self.assertTrue(e.shim.exists() and e.foreign.exists())
        self.assertNotIn("omarchy", out.lower())
        self.assertNotIn("pacman", out.lower())

    def test_lite_removes_links_and_venv_but_keeps_data_config_and_backups(self):
        e = self.make_home(self)
        self.assertEqual(self.run_cli(e, "--yes"), 0)
        out = e.out.getvalue()
        self.assertEqual(e.unwired, 1)
        self.assertFalse(e.venv.exists())
        self.assertFalse(e.shim.exists())
        self.assertTrue(e.foreign.exists())  # not ours: never touched
        self.assertTrue((e.data / "engram.db").exists())
        self.assertTrue((e.data / "brave-cdp-profile").is_dir())
        self.assertTrue((e.config / "cdp.json").exists())
        self.assertTrue(e.backup.exists())
        self.assertTrue((e.home / ".claude.json").exists())
        self.assertIn("kessel uninstall --purge", out)
        self.assertNotIn("omarchy", out.lower())
        self.assertNotIn("pacman", out.lower())

    def test_purge_removes_config_data_and_backups_but_not_user_config(self):
        e = self.make_home(self)
        self.assertEqual(self.run_cli(e, "--purge", "--yes"), 0)
        out = e.out.getvalue()
        self.assertFalse(e.data.exists())
        self.assertFalse(e.config.exists())
        self.assertFalse(e.backup.exists())
        self.assertTrue((e.home / ".claude.json").exists())
        self.assertIn("Purged", out)
        self.assertNotIn("omarchy", out.lower())
        self.assertNotIn("pacman", out.lower())
        self.assertNotIn("pkg drop", out.lower())

    def test_purge_refuses_home_and_appdata_roots(self):
        e = self.make_home(self)
        self.assertEqual(self.run_cli(e, "--purge", "--yes", "--data-dir", str(e.home)), 1)
        self.assertEqual(self.run_cli(e, "--purge", "--yes", "--config-dir", str(e.roaming)), 1)
        self.assertEqual(self.run_cli(e, "--purge", "--yes", "--data-dir", str(e.local)), 1)
        self.assertIn("refusing to purge", e.err.getvalue())
        self.assertTrue(e.data.exists() and e.config.exists())


if __name__ == "__main__":
    unittest.main()
