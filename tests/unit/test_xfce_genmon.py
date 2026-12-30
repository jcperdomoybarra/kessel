"""Tests for the XFCE genmon CDP button. Nothing here touches the real panel, bus or network."""

from __future__ import annotations

import contextlib
import io
import json
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from kessel.adapters.xfce import genmon, install

OFF = {"enabled": False, "reachable": False, "host": "127.0.0.1", "port": 9222, "tabs": 0, "browser": "chrome"}
CLOSED = {**OFF, "enabled": True}
ON = {**CLOSED, "reachable": True, "tabs": 3}


def tag(markup: str, name: str) -> str:
    return markup.split(f"<{name}>", 1)[1].split(f"</{name}>", 1)[0]


class MarkupTests(unittest.TestCase):
    def test_disabled(self):
        out = genmon.render(OFF)
        self.assertEqual(tag(out, "icon"), genmon.ICON)
        self.assertEqual(tag(out, "txt"), "off")
        self.assertIn("apagado — Clic izquierdo para activar y abrir Chrome aislado", tag(out, "tool"))
        self.assertIn("127.0.0.1:9222 · navegador: chrome · pestañas: 0", tag(out, "tool"))

    def test_enabled_browser_closed(self):
        out = genmon.render(CLOSED)
        self.assertEqual(tag(out, "txt"), "!")
        self.assertIn("activo (navegador cerrado)", tag(out, "tool"))

    def test_enabled_reachable_plural_and_singular(self):
        out = genmon.render(ON)
        self.assertEqual(tag(out, "txt"), "3")
        self.assertIn("activo (3 pestañas) — Clic izquierdo para apagar", tag(out, "tool"))
        self.assertIn("activo (1 pestaña)", genmon.render({**ON, "tabs": 1}))

    def test_busy(self):
        out = genmon.render(ON, busy=True)
        self.assertEqual(tag(out, "txt"), "…")
        self.assertIn("actualizando…", tag(out, "tool"))

    def test_text_is_escaped_and_cannot_forge_tags(self):
        evil = "a&b</tool><iconclick>rm -rf ~</iconclick>\x00"
        out = genmon.render({**OFF, "browser": evil, "error": "bad <host>"})
        self.assertEqual(out.count("<iconclick>"), 1)
        self.assertEqual(out.count("</tool>"), 1)
        self.assertNotIn("\x00", out)
        self.assertIn("a&amp;b&lt;/tool&gt;", tag(out, "tool"))
        self.assertIn("Error de configuración: bad &lt;host&gt;", tag(out, "tool"))

    def test_click_runs_toggle_with_absolute_paths_unescaped(self):
        out = genmon.render(OFF)
        self.assertEqual(tag(out, "iconclick"), tag(out, "txtclick"))
        argv = shlex.split(tag(out, "iconclick"))
        self.assertEqual(argv[0], "/usr/bin/env")
        self.assertEqual(argv[1], f"PYTHONPATH={genmon.REPO_ROOT}")
        self.assertEqual(argv[2:], ["/usr/bin/python3", "-m", "kessel.adapters.xfce.genmon", "--toggle"])

    def test_main_never_prints_a_traceback(self):
        buf = io.StringIO()
        with mock.patch.object(genmon.CdpClient, "status", side_effect=RuntimeError("<boom>")), \
                contextlib.redirect_stdout(buf):
            self.assertEqual(genmon.main([]), 0)
        self.assertIn("<txt>CDP ?</txt>", buf.getvalue())
        self.assertIn("&lt;boom&gt;", buf.getvalue())


@unittest.skipIf(sys.platform == "win32", "Linux-only: XFCE genmon plugin lock/CLI")
class ToggleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        lock = mock.patch.object(genmon, "_lock_path", return_value=Path(tmp.name) / "lock")
        lock.start()
        self.addCleanup(lock.stop)

    def run_toggle(self, stdout: str) -> tuple[int, mock.Mock, mock.Mock]:
        done = subprocess.CompletedProcess([], 0, stdout, "")
        with mock.patch.object(genmon.subprocess, "run", return_value=done) as run, \
                mock.patch.object(genmon, "notify") as notify:
            code = genmon.toggle()
        return code, run, notify

    def test_runs_existing_cli_contract(self):
        code, run, notify = self.run_toggle(json.dumps({"ok": True, **CLOSED, "launch": {"spawned": True}}))
        self.assertEqual(code, 0)
        argv = run.call_args.args[0]
        self.assertEqual(argv[1:], ["-m", "kessel.cli.main", "cdp", "toggle", "--launch", "--json"])
        self.assertTrue(Path(argv[0]).is_absolute())
        self.assertEqual(run.call_args.kwargs["env"]["PYTHONPATH"], str(genmon.REPO_ROOT))
        notify.assert_called_once_with("Activado: abriendo Chrome aislado")

    def test_reports_failures(self):
        failed = {"ok": False, **CLOSED, "launch": {"ok": False, "message": "no browser"}}
        code, _, notify = self.run_toggle(json.dumps(failed))
        self.assertEqual(code, 1)
        notify.assert_called_once_with("No se pudo completar: no browser")
        code, _, notify = self.run_toggle("not json")
        self.assertEqual(code, 1)
        self.assertIn("No se pudo cambiar el estado", notify.call_args.args[0])

    def test_second_click_while_busy_does_nothing(self):
        import os

        fd = genmon._try_lock()
        try:
            self.assertTrue(genmon._is_busy())
            _, run, _ = self.run_toggle("{}")
            run.assert_not_called()
        finally:
            os.close(fd)
        self.assertFalse(genmon._is_busy())


class FakeXfconf:
    """Enough of ``xfconf-query -c xfce4-panel`` and ``xfce4-panel -r`` for the installer."""

    def __init__(self):
        self.props: dict[str, object] = {
            "/panels": [1],
            "/panels/panel-1/plugin-ids": [1, 2, 21],
            "/plugins/plugin-1": "whiskermenu",
            "/plugins/plugin-2": "clock",
            "/plugins/plugin-21": "launcher",
        }
        self.calls: list[list[str]] = []

    def __call__(self, argv, **kwargs):
        self.calls.append(argv)
        out, code = "", 0
        if argv[0] == "xfconf-query":
            if "-l" in argv:
                out = "\n".join(self.props)
            else:
                prop = argv[argv.index("-p") + 1]
                if "-r" in argv:
                    self.props.pop(prop, None)
                elif "-s" in argv:
                    values = [argv[i + 1] for i, a in enumerate(argv) if a == "-s"]
                    self.props[prop] = [int(v) for v in values] if "--force-array" in argv else values[0]
                elif prop not in self.props:
                    code = 1
                elif isinstance(self.props[prop], list):
                    items = self.props[prop]
                    out = f"El valor es un vector con {len(items)} elementos:\n\n" + "\n".join(map(str, items))
                else:
                    out = f"{self.props[prop]}\n"
        return subprocess.CompletedProcess(argv, code, out, "")

    def writes(self):
        return [c for c in self.calls if "-s" in c or "-r" in c]


@unittest.skipIf(sys.platform == "win32", "Linux-only: XFCE panel installation")
class InstallerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        home = mock.patch.object(install.Path, "home", return_value=self.home)
        home.start()
        self.addCleanup(home.stop)
        self.fake = FakeXfconf()
        self.installer = install.Installer({}, run=self.fake)

    def install(self):
        self.installer.apply(self.installer.install_plan(3000))

    def test_install_plan_builds_xfconf_commands_and_appends_id(self):
        steps = self.installer.install_plan(2500)
        runs = [list(s.argv) for s in steps if s.kind == "run"]
        base = ["xfconf-query", "-c", "xfce4-panel", "-p"]
        self.assertEqual(runs[0], base + ["/plugins/plugin-22", "-n", "-t", "string", "-s", "genmon"])
        ids = []
        for i in (1, 2, 21, 22):
            ids += ["-t", "int", "-s", str(i)]
        self.assertEqual(runs[1], base + ["/panels/panel-1/plugin-ids", "--force-array"] + ids)
        self.assertEqual(runs[2], ["xfce4-panel", "-r"])
        rc = next(s for s in steps if s.path and s.path.name == "genmon-22.rc")
        self.assertEqual(
            rc.content.splitlines(),
            [f"Command={self.installer.wrapper}", "UseLabel=0", "Text=(genmon)", "UpdatePeriod=2500"],
        )
        self.assertIn("-m kessel.adapters.xfce.genmon", steps[0].content)
        self.assertEqual(steps[0].mode, 0o755)
        # Planning is read-only.
        self.assertEqual(self.fake.writes(), [])
        self.assertEqual(list(self.home.iterdir()), [])

    def test_leftover_rc_files_are_not_reused(self):
        rc = self.installer.rc_path(30)
        rc.parent.mkdir(parents=True)
        rc.write_text("Command=other\n")
        self.assertIn("plugin-31", self.installer.install_plan()[3].describe())

    def test_refuses_double_install_and_foreign_wrapper(self):
        self.install()
        with self.assertRaisesRegex(install.InstallError, "Ya está instalado"):
            self.installer.install_plan()
        self.installer.apply(self.installer.uninstall_plan()[0])
        self.installer.wrapper.write_text("#!/bin/sh\necho mine\n")
        with self.assertRaisesRegex(install.InstallError, "no es de Kessel"):
            self.installer.install_plan()

    def test_uninstall_removes_exactly_what_was_added(self):
        before = dict(self.fake.props)
        self.install()
        self.fake.props["/panels/panel-1/plugin-ids"] = [1, 22, 2, 21]  # the user moved the button
        steps, notes = self.installer.uninstall_plan()
        self.assertEqual(notes, [])
        kinds = [s.describe() for s in steps]
        self.assertIn("$ xfconf-query -c xfce4-panel -p /plugins/plugin-22 -r -R", kinds)
        self.assertLess(kinds.index("$ xfce4-panel -r"), kinds.index(f"borrar {self.installer.rc_path(22)}"))
        self.installer.apply(steps)
        self.assertEqual(self.fake.props, before)
        self.assertEqual([p for p in self.home.rglob("*") if p.is_file()], [])

    def test_uninstall_leaves_a_plugin_that_is_no_longer_ours(self):
        self.install()
        self.installer.rc_path(22).write_text("Command=/usr/bin/sensors\n")
        steps, notes = self.installer.uninstall_plan()
        self.assertIn("no se toca", notes[0])
        self.assertEqual([s.kind for s in steps], ["remove", "remove"])
        self.assertNotIn(self.installer.rc_path(22), [s.path for s in steps])

    def test_uninstall_without_state_is_a_no_op(self):
        self.assertEqual(self.installer.uninstall_plan()[0], [])
        self.assertEqual(self.fake.calls, [])

    def test_genmon_detection(self):
        self.assertFalse(install.genmon_installed(self.home))
        lib = self.home / "lib/x86_64-linux-gnu/xfce4/panel/plugins/libgenmon.so"
        lib.parent.mkdir(parents=True)
        lib.touch()
        self.assertTrue(install.genmon_installed(self.home))

    def run_main(self, *argv: str, installed: bool) -> tuple[int, str]:
        out = io.StringIO()
        with mock.patch.object(install, "genmon_installed", return_value=installed), \
                mock.patch.object(install, "Installer", return_value=self.installer), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = install.main(list(argv))
        return code, out.getvalue()

    def test_apply_refused_without_genmon(self):
        code, out = self.run_main("--apply", installed=False)
        self.assertEqual(code, 1)
        self.assertIn("Falta xfce4-genmon-plugin", out)
        self.assertNotIn("a medias", out)
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(list(self.home.iterdir()), [])

    def test_default_is_dry_run(self):
        code, out = self.run_main(installed=False)
        self.assertEqual(code, 0)
        self.assertIn("DRY-RUN", out)
        self.assertIn("--apply se negará", out)
        self.assertEqual(self.fake.writes(), [])
        self.assertEqual(list(self.home.iterdir()), [])

    def test_session_env_targets_login_desktop(self):
        (self.home / ".Xauthority").touch()
        env = install.session_env(":0", install.default_bus())
        self.assertEqual(env["DISPLAY"], ":0")
        self.assertRegex(env["DBUS_SESSION_BUS_ADDRESS"], r"^unix:path=/run/user/\d+/bus$")
        self.assertEqual(env["XAUTHORITY"], str(self.home / ".Xauthority"))
        self.assertNotIn("XDG_CONFIG_HOME", env)


if __name__ == "__main__":
    unittest.main()
