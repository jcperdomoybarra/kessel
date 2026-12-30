"""install.py: every test runs in a temp dir with subprocess, PATH lookups, input() and the TTY mocked."""
import builtins
import contextlib
import importlib.util
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("kessel_install", ROOT / "install.py")
install = importlib.util.module_from_spec(spec)
sys.modules["kessel_install"] = install
spec.loader.exec_module(install)

OMARCHY_TOOLS = ("uv", "omarchy", "omarchy-pkg-missing", "omarchy-default-agent")
SPA_PACKAGES = ["python-gobject", "python-pillow", "python-numpy", "tesseract", "tesseract-data-eng",
                "tesseract-data-spa"]
HELPERS = ("omarchy-pkg-missing", "omarchy-default-agent")


class InstallScriptTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.venv = self.tmp / "share" / "venv"
        self.bin = self.tmp / "bin"
        self.kessel = str(self.venv / "bin" / "kessel")

    def run_main(self, *argv, tty=False, inputs=(), tools=("uv",), lang="en_US.UTF-8", missing=(),
                 default_agent="", harness_dirs=(), env_extra=None):
        """Returns (rc, calls without the read-only probes, stdout, prompts shown)."""
        for d in harness_dirs:
            (self.home / d).mkdir(parents=True, exist_ok=True)
        env = {"HOME": str(self.home), "LANG": lang, **(env_extra or {})}
        prompts = []
        answers = iter(inputs)

        def fake_input(prompt=""):
            prompts.append(prompt)
            try:
                return next(answers)
            except StopIteration:
                raise EOFError from None

        def fake_run(cmd, **_kw):
            if cmd[0] == "omarchy-pkg-missing":
                return SimpleNamespace(returncode=0 if cmd[1] in missing else 1, stdout="")
            if cmd[0] == "omarchy-default-agent":
                return SimpleNamespace(returncode=0, stdout=default_agent + "\n")
            return SimpleNamespace(returncode=0, stdout="")

        with mock.patch.object(install.shutil, "which", lambda n: f"/usr/bin/{n}" if n in tools else None), \
                mock.patch.object(install.subprocess, "run", side_effect=fake_run) as run, \
                mock.patch.object(install, "is_tty", return_value=tty), \
                mock.patch.object(builtins, "input", fake_input), \
                contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()) as out:
            rc = install.main(["--venv-dir", str(self.venv), "--bin-dir", str(self.bin), *argv], env=env)
        calls = [c.args[0] for c in run.call_args_list if c.args[0][0] not in HELPERS]
        return rc, calls, out.getvalue(), prompts

    # -- non-interactive ---------------------------------------------------

    def test_dry_run_touches_nothing(self):
        rc, calls, out, _ = self.run_main("--dry-run")
        self.assertEqual((rc, calls), (0, []))
        self.assertFalse(self.bin.exists() or self.venv.exists())
        self.assertIn("uv venv", out)
        self.assertIn(f"{self.kessel} setup", out)
        self.assertIn("Dry run: nothing was changed", out)
        self.assertIn("skipping `kessel doctor`", out)

    def test_dry_run_never_prompts_even_on_tty(self):
        rc, calls, _, prompts = self.run_main("--dry-run", tty=True)
        self.assertEqual((rc, calls, prompts), (0, [], []))

    def test_non_tty_falls_back_to_auto(self):
        rc, calls, _, prompts = self.run_main()
        self.assertEqual((rc, prompts), (0, []))
        py = str(self.venv / "bin" / "python")
        self.assertEqual(calls[0][:5], ["uv", "venv", "--system-site-packages", "--python", "/usr/bin/python3"])
        self.assertEqual(calls[1], ["uv", "pip", "install", "--python", py, str(ROOT)])
        self.assertEqual(calls[2:], [[self.kessel, "setup"], [self.kessel, "doctor"]])
        for name in ("kessel", "kessel-omarchy-install"):
            got = str((self.bin / name).readlink())
            want = str(self.venv / "bin" / name)
            self.assertEqual(os.path.normcase(got.removeprefix("\\\\?\\").removeprefix("//?/")),
                             os.path.normcase(want))

    def test_yes_on_tty_does_not_prompt(self):
        rc, calls, _, prompts = self.run_main("--yes", tty=True)
        self.assertEqual((rc, prompts), (0, []))
        self.assertEqual(calls[-1], [self.kessel, "doctor"])

    def test_fallback_to_python_venv_and_pip(self):
        _, calls, _, _ = self.run_main(tools=())
        self.assertEqual(calls[0], ["/usr/bin/python3", "-m", "venv", "--system-site-packages", str(self.venv)])
        self.assertEqual(calls[1], [str(self.venv / "bin" / "pip"), "install", str(ROOT)])

    def test_existing_venv_is_reused(self):
        self.venv.mkdir(parents=True)
        (self.venv / "pyvenv.cfg").write_text("")
        _, calls, _, _ = self.run_main()
        self.assertEqual(calls[0][:3], ["uv", "pip", "install"])

    def test_harness_flags_forwarded(self):
        _, calls, _, _ = self.run_main("--yes", "--harness", "opencode", "--harness", "codex")
        self.assertEqual(calls[-2], [self.kessel, "setup", "--harness", "opencode", "--harness", "codex"])

    def test_yes_on_omarchy_installs_missing_packages_in_one_command(self):
        _, calls, out, _ = self.run_main("--yes", "--ocr-lang", "deu", tools=OMARCHY_TOOLS, lang="es_ES.UTF-8",
                                         missing=["tesseract", "tesseract-data-spa", "tesseract-data-deu"])
        self.assertIn(["omarchy", "pkg", "add", "tesseract", "tesseract-data-spa", "tesseract-data-deu"], calls)
        self.assertEqual(sum(c[:3] == ["omarchy", "pkg", "add"] for c in calls), 1)

    def test_no_deps_skips_packages(self):
        _, calls, out, _ = self.run_main("--yes", "--no-deps", tools=OMARCHY_TOOLS, missing=SPA_PACKAGES)
        self.assertFalse([c for c in calls if c[0] == "omarchy"])
        self.assertIn("--no-deps", out)

    def test_plugin_flags(self):
        plugin = [str(self.venv / "bin" / "kessel-omarchy-install")]
        _, calls, _, _ = self.run_main("--yes", "--with-omarchy-plugin")
        self.assertIn(plugin, calls)
        _, calls, _, _ = self.run_main("--yes", "--no-omarchy-plugin")
        self.assertNotIn(plugin, calls)
        _, calls, _, _ = self.run_main("--yes")
        self.assertNotIn(plugin, calls)

    def test_manual_flag_without_tty_asks_each_step(self):
        rc, calls, _, prompts = self.run_main("--manual", inputs=["y", "n", "y", "y", "y", "y"])
        self.assertEqual(rc, 0)
        self.assertEqual(len(prompts), 6)  # venv, pip, 2 links, setup, doctor
        self.assertEqual([c[0] for c in calls], ["uv", self.kessel, self.kessel])  # pip declined

    def test_failed_command_returns_exit_code(self):
        err = install.subprocess.CalledProcessError(3, ["x"])
        with mock.patch.object(install.shutil, "which", return_value=None), \
                mock.patch.object(install.subprocess, "run", side_effect=err), \
                mock.patch.object(install, "is_tty", return_value=False), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            rc = install.main(["--venv-dir", str(self.venv), "--bin-dir", str(self.bin)],
                              env={"HOME": str(self.home)})
        self.assertEqual(rc, 3)

    # -- uninstall ---------------------------------------------------------

    def test_uninstall_removes_everything(self):
        self.run_main()
        (self.venv / "bin").mkdir(parents=True, exist_ok=True)
        (self.venv / "bin" / "kessel").write_text("")
        rc, calls, _, prompts = self.run_main("--uninstall", tty=True)
        self.assertEqual((rc, prompts), (0, []))
        self.assertEqual(calls, [[self.kessel, "setup", "--uninstall"]])
        self.assertFalse(self.venv.exists())
        for name in ("kessel", "kessel-omarchy-install"):
            self.assertFalse((self.bin / name).is_symlink())

    def test_uninstall_removes_installed_plugin(self):
        (self.venv / "bin").mkdir(parents=True)
        (self.venv / "bin" / "kessel").write_text("")
        (self.venv / "bin" / "kessel-omarchy-install").write_text("")
        (self.home / ".config/omarchy/plugins" / install.PLUGIN_ID).mkdir(parents=True)
        _, calls, _, _ = self.run_main("--uninstall")
        self.assertEqual(calls[0], [str(self.venv / "bin" / "kessel-omarchy-install"), "--uninstall"])

    def test_uninstall_dry_run_keeps_files(self):
        self.venv.mkdir(parents=True)
        link = self.bin / "kessel"
        self.bin.mkdir()
        link.symlink_to(self.venv)
        rc, calls, out, _ = self.run_main("--uninstall", "--dry-run")
        self.assertEqual((rc, calls), (0, []))
        self.assertTrue(self.venv.exists() and link.is_symlink())
        self.assertIn("setup --uninstall", out)

    # -- lite uninstall vs purge ---------------------------------------------

    def seed_user_data(self):
        """Venv + data/config/backups/socket under tmp; returns paths. Nothing touches the real $HOME."""
        self.data = self.tmp / "xdg_data" / "kessel"
        self.venv = self.data / "venv"
        self.kessel = str(self.venv / "bin" / "kessel")
        self.cfg = self.tmp / "xdg_config"
        self.run_dir = self.tmp / "run"
        (self.venv / "bin").mkdir(parents=True)
        (self.venv / "bin" / "kessel").write_text("")
        (self.data / "src").mkdir()
        (self.data / "src" / "install.py").write_text("x")
        (self.data / "engram.db").write_text("db")
        (self.data / "brave-cdp-profile").mkdir()
        (self.data / "brave-cdp-profile" / "Cookies").write_text("c")
        (self.cfg / "kessel").mkdir(parents=True)
        (self.cfg / "kessel" / "config.toml").write_text("k")
        (self.cfg / "opencode").mkdir()
        self.bak = self.cfg / "opencode" / "opencode.json.kessel.bak"
        self.bak.write_text("{}")
        self.cfg_file = self.cfg / "opencode" / "opencode.json"
        self.cfg_file.write_text("{}")
        self.claude_bak = self.home / ".claude.json.kessel.bak.20260101000000"
        self.claude_bak.write_text("{}")
        self.run_dir.mkdir()
        self.sock = self.run_dir / "kessel-overlay.sock"
        self.sock.write_text("")
        self.unrelated = [self.run_dir / "other.sock", self.cfg / "other" / "x", self.home / ".claude.json"]
        (self.cfg / "other").mkdir()
        for f in self.unrelated:
            f.write_text("keep")
        self.env = {"XDG_CONFIG_HOME": str(self.cfg), "XDG_DATA_HOME": str(self.data.parent),
                    "XDG_RUNTIME_DIR": str(self.run_dir)}

    def test_lite_uninstall_preserves_user_data_and_backups(self):
        self.seed_user_data()
        rc, _, out, _ = self.run_main("--uninstall", env_extra=self.env)
        self.assertEqual(rc, 0)
        self.assertFalse(self.venv.exists())
        for kept in (self.cfg / "kessel" / "config.toml", self.data / "engram.db",
                     self.data / "brave-cdp-profile" / "Cookies", self.data / "src" / "install.py",
                     self.bak, self.claude_bak, self.sock):
            self.assertTrue(kept.exists(), kept)
        self.assertIn("--purge", out)

    def assert_purged(self):
        for gone in (self.data, self.cfg / "kessel", self.bak, self.claude_bak, self.sock):
            self.assertFalse(gone.exists(), gone)
        for kept in (*self.unrelated, self.cfg_file):
            self.assertTrue(kept.exists(), kept)

    def test_purge_removes_everything_and_only_ours(self):
        self.seed_user_data()
        rc, _, out, _ = self.run_main("--purge", env_extra=self.env)
        self.assertEqual(rc, 0)
        self.assert_purged()
        self.assertIn("omarchy pkg drop tesseract", out)

    def test_uninstall_purge_equals_purge(self):
        self.seed_user_data()
        rc, _, _, _ = self.run_main("--uninstall", "--purge", env_extra=self.env)
        self.assertEqual(rc, 0)
        self.assert_purged()

    def test_purge_dry_run_lists_removals_and_deletes_nothing(self):
        self.seed_user_data()
        before = sorted(p for p in self.tmp.rglob("*"))
        rc, calls, out, _ = self.run_main("--purge", "--dry-run", env_extra=self.env)
        self.assertEqual((rc, calls), (0, []))
        self.assertEqual(sorted(p for p in self.tmp.rglob("*")), before)
        for planned in (self.sock, self.bak, self.claude_bak, self.cfg / "kessel", self.data):
            self.assertIn(str(planned), out)
        self.assertLess(out.index(str(self.cfg / "kessel")), out.rindex(f"rm -r {self.data}"))

    def test_purge_data_dir_is_the_last_step(self):
        self.seed_user_data()
        _, _, out, _ = self.run_main("--purge", "--dry-run", env_extra=self.env)
        self.assertEqual([l for l in out.splitlines() if l.startswith("  $")][-1], f"  $ rm -r {self.data}")

    def test_purge_refuses_home(self):
        with self.assertRaises(SystemExit):
            self.run_main("--purge", "--data-dir", str(self.home))

    def test_purge_manual_asks_per_step(self):
        self.seed_user_data()
        _, _, _, prompts = self.run_main("--purge", "--manual", inputs=["n"] * 20, env_extra=self.env)
        self.assertTrue(prompts)
        self.assertTrue((self.data / "engram.db").exists())

    # -- interactive wizard --------------------------------------------------

    def wizard(self, inputs, *argv, **kw):
        kw.setdefault("tools", OMARCHY_TOOLS)
        kw.setdefault("lang", "es_ES.UTF-8")
        kw.setdefault("harness_dirs", (".claude", ".config/opencode"))
        return self.run_main(*argv, tty=True, inputs=inputs, **kw)

    def pkg_adds(self, calls):
        return [c for c in calls if c[:3] == ["omarchy", "pkg", "add"]]

    def test_auto_flow_with_default_agent_and_extra_ocr(self):
        rc, calls, out, prompts = self.wizard(["", "fra, deu", "", "n", ""], default_agent="opencode",
                                              missing=["tesseract-data-spa", "tesseract-data-fra"])
        self.assertEqual(rc, 0)
        self.assertIn("Detected from $LANG: spa + eng", out)
        self.assertIn("[2] opencode (Omarchy default)", out)
        self.assertEqual(self.pkg_adds(calls), [["omarchy", "pkg", "add", "tesseract-data-spa", "tesseract-data-fra"]])
        self.assertIn([self.kessel, "setup", "--harness", "opencode"], calls)
        self.assertEqual(calls[-1], [self.kessel, "doctor"])
        self.assertIn("Proceed? [Y/n]", prompts[-1])
        self.assertTrue((self.bin / "kessel").is_symlink())

    def test_harness_all(self):
        _, calls, _, _ = self.wizard(["1", "", "all", "n", ""], default_agent="opencode")
        self.assertIn([self.kessel, "setup", "--harness", "claude", "--harness", "opencode"], calls)

    def test_harness_numbers(self):
        _, calls, _, _ = self.wizard(["1", "", "2", "n", ""])
        self.assertIn([self.kessel, "setup", "--harness", "opencode"], calls)

    def test_harness_none_skips_setup(self):
        _, calls, _, _ = self.wizard(["1", "", "none", "n", ""])
        self.assertFalse([c for c in calls if c[:2] == [self.kessel, "setup"]])
        self.assertEqual(calls[-1], [self.kessel, "doctor"])

    def test_harness_invalid_then_valid(self):
        _, calls, out, _ = self.wizard(["1", "", "9", "1,2", "n", ""])
        self.assertIn("Please enter", out)
        self.assertIn([self.kessel, "setup", "--harness", "claude", "--harness", "opencode"], calls)

    def test_harness_enter_without_default_means_all(self):
        _, calls, _, _ = self.wizard(["1", "", "", "n", ""])
        self.assertIn([self.kessel, "setup", "--harness", "claude", "--harness", "opencode"], calls)

    def test_default_agent_from_env_and_alias(self):
        self.assertEqual(self.agent(env_extra={"OMARCHY_DEFAULT_AGENT": "claude"}), "claude")
        self.assertEqual(self.agent(tools=("omarchy-default-agent",), default_agent="agy"), "antigravity")
        self.assertIsNone(self.agent(env_extra={"OMARCHY_DEFAULT_AGENT": "pi"}))
        self.assertIsNone(self.agent())

    def test_default_agent_from_config_file(self):
        f = self.home / ".config/omarchy/defaults/agent"
        f.parent.mkdir(parents=True)
        f.write_text("codex\n")
        self.assertEqual(self.agent(), "codex")

    def agent(self, tools=(), default_agent="", env_extra=None):
        env = {"HOME": str(self.home), **(env_extra or {})}
        ctx = install.make_context(env)

        def fake_run(cmd, **_kw):
            return SimpleNamespace(returncode=0, stdout=default_agent + "\n")

        with mock.patch.object(install.shutil, "which", lambda n: n if n in tools else None), \
                mock.patch.object(install.subprocess, "run", side_effect=fake_run):
            return install.omarchy_default_agent(ctx)

    def test_cli_harness_skips_harness_prompt(self):
        _, calls, _, prompts = self.wizard(["1", "", "n", ""], "--harness", "codex")
        self.assertIn([self.kessel, "setup", "--harness", "codex"], calls)
        self.assertFalse([p for p in prompts if "Install on" in p])

    def test_ocr_prompt_rejects_invalid_code(self):
        _, _, out, prompts = self.wizard(["1", "FR!", "fra", "none", "n", ""])
        self.assertIn("Unknown language(s): FR!", out)
        self.assertEqual(len([p for p in prompts if "Additional languages" in p]), 2)

    def test_ocr_prompt_accepts_natural_language_names(self):
        _, calls, out, _ = self.wizard(
            ["1", "alemán, French, ja", "none", "n", ""],
            missing=["tesseract-data-deu", "tesseract-data-fra", "tesseract-data-jpn"],
        )
        self.assertIn("-> tesseract-data-deu, tesseract-data-fra, tesseract-data-jpn", out)
        self.assertEqual(
            self.pkg_adds(calls),
            [["omarchy", "pkg", "add", "tesseract-data-deu", "tesseract-data-fra", "tesseract-data-jpn"]],
        )

    def test_omarchy_plugin_prompt_accepted(self):
        _, calls, _, prompts = self.wizard(["1", "", "none", "y", ""])
        self.assertIn([str(self.venv / "bin" / "kessel-omarchy-install")], calls)
        self.assertTrue([p for p in prompts if "bar widget" in p])

    def test_plugin_prompt_absent_off_omarchy(self):
        _, calls, _, prompts = self.wizard(["1", "", "none", ""], tools=("uv",))
        self.assertFalse([p for p in prompts if "bar widget" in p])
        self.assertNotIn([str(self.venv / "bin" / "kessel-omarchy-install")], calls)

    def test_decline_proceed_changes_nothing(self):
        rc, calls, out, _ = self.wizard(["1", "", "all", "n", "n"])
        self.assertEqual((rc, calls), (130, []))
        self.assertIn("Summary - nothing has been changed yet", out)
        self.assertFalse(self.venv.exists() or self.bin.exists())

    def test_ctrl_c_aborts_cleanly(self):
        with mock.patch.object(install, "ask", side_effect=KeyboardInterrupt), \
                mock.patch.object(install, "is_tty", return_value=True), \
                mock.patch.object(install.subprocess, "run") as run, \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            rc = install.main(["--venv-dir", str(self.venv), "--bin-dir", str(self.bin)],
                              env={"HOME": str(self.home)})
        self.assertEqual(rc, 130)
        run.assert_not_called()
        self.assertFalse(self.venv.exists() or self.bin.exists())

    def test_manual_flow_accepts_some_steps_and_declines_others(self):
        # mode=2, default ocr, harness 1 (claude), no plugin, proceed, then each step in order.
        missing = ["tesseract", "tesseract-data-spa"]
        answers = {"venv": "y", "pip": "y", "link kessel": "y", "link omarchy": "n",
                   "pkg tesseract": "y", "pkg spa": "n", "claude": "y", "doctor": "n"}
        inputs = ["2", "", "1", "n", "y", *answers.values()]
        rc, calls, out, prompts = self.wizard(inputs, missing=missing)
        self.assertEqual(rc, 0)
        self.assertEqual(self.pkg_adds(calls), [["omarchy", "pkg", "add", "tesseract"]])
        self.assertIn("$ omarchy pkg add tesseract-data-spa", out)  # shown, then declined
        self.assertIn([self.kessel, "setup", "--harness", "claude"], calls)
        self.assertNotIn([self.kessel, "doctor"], calls)
        self.assertTrue((self.bin / "kessel").is_symlink())
        self.assertFalse((self.bin / "kessel-omarchy-install").is_symlink())
        self.assertEqual(len([p for p in prompts if "Run this step?" in p]), 8)

    def test_manual_flag_skips_mode_prompt_and_asks_every_step(self):
        inputs = ["", "none", "n", "y"] + ["n"] * 5
        rc, calls, out, prompts = self.wizard(inputs, "--manual")
        self.assertEqual(rc, 0)
        self.assertFalse([p for p in prompts if "Choose [1/2]" in p])
        self.assertEqual(calls, [])
        self.assertFalse(self.venv.exists())
        self.assertEqual(out.count("skipped"), 5)  # venv, pip, 2 links, doctor


if __name__ == "__main__":
    unittest.main()
