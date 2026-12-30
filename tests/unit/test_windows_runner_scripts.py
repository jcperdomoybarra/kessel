"""Host-side Windows runner scripts use configurable, non-personal paths."""

from __future__ import annotations

import importlib.util
import os
import re
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
RUNNER_SCRIPT = ROOT / "scripts" / "win_session_runner.py"
EXEC_SCRIPT = ROOT / "scripts" / "win_exec.sh"


def _load_runner():
    spec = importlib.util.spec_from_file_location("kessel_win_session_runner", RUNNER_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class WinSessionRunnerDirTests(unittest.TestCase):
    def test_runner_dir_defaults_to_userprofile_desktop_shared(self):
        profile = str(Path("/tmp") / "example-profile")
        env = {k: v for k, v in os.environ.items()
               if k not in ("KESSEL_WIN_RUNNER_DIR", "USERPROFILE")}
        env["USERPROFILE"] = profile
        with mock.patch.dict(os.environ, env, clear=True):
            runner = _load_runner()
        self.assertEqual(runner.RUNNER_DIR, Path(profile) / "Desktop" / "Shared" / "kessel-runner")

    def test_runner_dir_can_be_overridden(self):
        custom = str(Path("/tmp") / "custom-runner")
        env = {k: v for k, v in os.environ.items()
               if k not in ("KESSEL_WIN_RUNNER_DIR", "USERPROFILE")}
        env["USERPROFILE"] = str(Path("/tmp") / "example-profile")
        env["KESSEL_WIN_RUNNER_DIR"] = custom
        with mock.patch.dict(os.environ, env, clear=True):
            runner = _load_runner()
        self.assertEqual(runner.RUNNER_DIR, Path(custom))


class WinExecScriptTests(unittest.TestCase):
    def setUp(self):
        self.source = EXEC_SCRIPT.read_text(encoding="utf-8")

    def test_requires_kessel_win_host_with_exit_2(self):
        guard = re.search(r'if \[\[ -z "\$\{KESSEL_WIN_HOST:-\}" \]\]; then.*?exit 2',
                          self.source, re.DOTALL)
        self.assertIsNotNone(guard, "win_exec.sh must reject a missing KESSEL_WIN_HOST with exit 2")
        self.assertIn("ERROR", guard.group(0))
        self.assertNotIn(":-" + "win" + "vm", self.source)

    def test_share_dir_can_be_overridden(self):
        self.assertIn("KESSEL_WIN_SHARE_DIR", self.source)
        self.assertIn("$HOME/Windows/kessel-runner", self.source)

    def test_uses_configured_host_for_ssh_and_scp(self):
        self.assertRegex(self.source, r'(?:ssh|scp)[^\n]*"\$\{?WIN_HOST\}?"|'
                                       r'(?:ssh|scp)[^\n]*"\$\{?KESSEL_WIN_HOST\}?"')

    def test_scripts_contain_no_personal_or_vm_specific_identifiers(self):
        forbidden = re.compile("|".join((
            "jc" + "py",
            "win" + "vm",
            "jcperdomoybarra" + "/Projects",
        )))
        for script in (RUNNER_SCRIPT, EXEC_SCRIPT):
            self.assertIsNone(forbidden.search(script.read_text(encoding="utf-8")),
                              f"{script.name} still contains personal or hardcoded VM data")


if __name__ == "__main__":
    unittest.main()
