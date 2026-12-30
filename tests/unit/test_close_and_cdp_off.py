"""``close_cdp_browser`` safety, ``kessel cdp off``/``toggle`` closing it, the ``close`` op and the shell reload."""

from __future__ import annotations

import contextlib
import io
import json
import os
import signal
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from kessel.adapters.mcp.runner import _close_prompt_buttons, _offers_discard
from kessel.adapters.omarchy import install
from kessel.cli.main import main
from kessel.core import cdp as cdp_mod
from kessel.core.cdp import CdpConfig, CdpError, CdpSecurityError, close_cdp_browser
from kessel.core.engine import KesselEngine
from kessel.core.safety import RiskGuard
from kessel.core.types import ActionResult, Element
from tests.unit.test_modal_dialogs import CLICK_DISCARD, DIALOG, FOCUS, ModalDriver, dialog, runner_for
from tests.unit.test_mtp_runner import T3_ID, OpaqueAppDriver
from tests.unit.stdio_mock import StdioMockDriver


# -- close_cdp_browser ----------------------------------------------------------------


class CloseCdpBrowserTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.profile = self.tmp / "isolated-profile"
        self.proc = self.tmp / "proc"
        self.proc.mkdir()
        self.cfg = CdpConfig(enabled=False, profile_dir=str(self.profile))
        self.killed: list[tuple[int, int]] = []

    def spawn(self, pid: int, *argv: str) -> None:
        d = self.proc / str(pid)
        d.mkdir()
        (d / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")

    def kill(self, pid: int, sig: int) -> None:
        self.killed.append((pid, sig))
        if sig == signal.SIGTERM:
            self.drop(pid)

    def drop(self, pid: int) -> None:
        (self.proc / str(pid) / "cmdline").unlink(missing_ok=True)
        (self.proc / str(pid)).rmdir()

    def close(self, **kw):
        return close_cdp_browser(self.cfg, timeout=0.3, proc_root=self.proc, kill=self.kill, **kw)

    def endpoint(self, *, reachable=True, pid=None, on_close=None):
        """Patches the CDP endpoint: reachability, the browser PID it reports and what ``Browser.close`` does."""
        patches = [
            mock.patch.object(cdp_mod, "_is_reachable", return_value=reachable),
            mock.patch.object(cdp_mod, "_browser_cdp_pid", return_value=pid),
            mock.patch.object(cdp_mod, "_browser_close_via_cdp", side_effect=on_close),
        ]
        mocks = [p.start() for p in patches]
        for p in patches:
            self.addCleanup(p.stop)
        return mocks[2]

    def test_isolated_browser_pids_match_only_the_exact_user_data_dir(self):
        flag = f"--user-data-dir={self.profile}"
        self.spawn(10, "brave", flag, "--remote-debugging-port=9222")
        self.spawn(11, "brave", f"{flag}-other")  # prefix of a sibling directory
        self.spawn(12, "brave", f"--user-data-dir={self.profile}/sub")
        self.spawn(13, "brave")
        self.spawn(14, "brave", "--user-data-dir=/home/u/.config/BraveSoftware/Brave-Browser")
        self.spawn(15, "grep", "kessel")  # the substring that ``ps | grep`` would catch
        (self.proc / "self").mkdir()
        self.assertEqual(cdp_mod.isolated_browser_pids(self.profile, self.proc), [10])
        self.assertEqual(cdp_mod.isolated_browser_pids(self.profile, self.tmp / "missing"), [])

    def spawn_raw(self, pid: int, raw: bytes) -> None:
        d = self.proc / str(pid)
        d.mkdir()
        (d / "cmdline").write_bytes(raw)

    def pids(self) -> list[int]:
        return cdp_mod.isolated_browser_pids(self.profile, self.proc)

    def test_isolated_browser_pids_chromium_space_joined_argv(self):
        flag = f"--user-data-dir={self.profile}"
        self.spawn_raw(40, f"/opt/brave-bin/brave --remote-debugging-port=9222 {flag} --no-first-run".encode() + b"\0\0")
        self.spawn_raw(41, f"/opt/brave-bin/brave {flag}".encode() + b"\0")  # flag at the end
        self.spawn_raw(42, f"{flag} --foo".encode() + b"\0")  # flag at the start
        self.assertEqual(self.pids(), [40, 41, 42])

    def test_isolated_browser_pids_space_joined_rejects_prefix_collision(self):
        flag = f"--user-data-dir={self.profile}"
        self.spawn_raw(50, f"/opt/brave-bin/brave {flag}-2 --x".encode() + b"\0")
        self.spawn_raw(51, f"/opt/brave-bin/brave {flag}/sub".encode() + b"\0")
        self.spawn_raw(52, f"/opt/brave-bin/brave x{flag}".encode() + b"\0")
        self.assertEqual(self.pids(), [])

    def test_isolated_browser_pids_nul_separated_rejects_prefix_collision(self):
        self.spawn(55, "brave", f"--user-data-dir={self.profile}-2")
        self.spawn(56, "brave", "--user-data-dir", f"{self.profile}-2")
        self.assertEqual(self.pids(), [])

    def test_isolated_browser_pids_supports_paths_with_spaces(self):
        self.profile = self.tmp / "my profile dir"
        flag = f"--user-data-dir={self.profile}"
        self.spawn_raw(60, f"/opt/brave-bin/brave {flag} --x".encode() + b"\0")
        self.spawn(61, "brave", flag, "--x")
        self.spawn_raw(62, f"/opt/brave-bin/brave --user-data-dir={self.tmp}/my --x".encode() + b"\0")
        self.assertEqual(self.pids(), [60, 61])

    def test_isolated_browser_pids_two_arg_form(self):
        self.spawn(70, "brave", "--user-data-dir", str(self.profile), "--x")
        self.spawn(71, "brave", "--user-data-dir", "/elsewhere", str(self.profile))
        self.assertEqual(self.pids(), [70])

    def test_isolated_browser_pids_ignores_shell_and_python_wrappers(self):
        flag = f"--user-data-dir={self.profile}"
        self.spawn(80, "bash", "-c", f"brave {flag}")
        self.spawn(81, "python3", "-c", f"print('{flag}')")
        self.assertEqual(self.pids(), [])

    def test_isolated_browser_pids_skips_own_pid(self):
        self.spawn(os.getpid(), "brave", f"--user-data-dir={self.profile}")
        self.spawn(90, "brave", f"--user-data-dir={self.profile}")
        self.assertEqual(self.pids(), [90])

    def test_not_running_touches_nothing(self):
        self.spawn(20, "brave", "--user-data-dir=/home/u/.config/BraveSoftware/Brave-Browser")
        close_via = self.endpoint(reachable=True, pid=20)
        out = self.close()
        self.assertEqual((out["ok"], out["closed"], out["reason"]), (True, False, "not_running"))
        self.assertEqual(self.killed, [])
        close_via.assert_not_called()

    def test_browser_close_is_used_first_and_no_signal_is_sent(self):
        self.spawn(30, "brave", f"--user-data-dir={self.profile}")
        self.spawn(31, "brave", f"--user-data-dir={self.profile}", "--type=renderer")
        close_via = self.endpoint(pid=30, on_close=lambda *a: [self.drop(30), self.drop(31)])
        out = self.close()
        self.assertEqual((out["ok"], out["closed"], out["method"]), (True, True, "Browser.close"))
        self.assertEqual((out["pids"], out["remaining"]), ([30, 31], []))
        close_via.assert_called_once()
        self.assertEqual(self.killed, [])

    def test_survivors_of_browser_close_get_sigterm_only(self):
        self.spawn(40, "brave", f"--user-data-dir={self.profile}")
        self.spawn(41, "brave", f"--user-data-dir={self.profile}", "--type=gpu-process")
        self.endpoint(pid=40, on_close=lambda *a: self.drop(40))
        out = self.close()
        self.assertEqual((out["ok"], out["method"], out["remaining"]), (True, "Browser.close+SIGTERM", []))
        self.assertEqual(self.killed, [(41, signal.SIGTERM)])

    def test_unreachable_endpoint_falls_back_to_sigterm(self):
        self.spawn(50, "brave", f"--user-data-dir={self.profile}")
        close_via = self.endpoint(reachable=False)
        out = self.close()
        self.assertEqual((out["closed"], out["method"]), (True, "SIGTERM"))
        self.assertEqual(self.killed, [(50, signal.SIGTERM)])
        close_via.assert_not_called()

    def test_endpoint_owned_by_another_browser_is_never_closed(self):
        self.spawn(60, "brave", f"--user-data-dir={self.profile}")
        self.spawn(61, "brave", "--user-data-dir=/home/u/.config/BraveSoftware/Brave-Browser")
        close_via = self.endpoint(pid=61)  # port 9222 answers, but the browser behind it is personal
        out = self.close()
        close_via.assert_not_called()
        self.assertEqual(out["method"], "SIGTERM")
        self.assertEqual(self.killed, [(60, signal.SIGTERM)])
        self.assertTrue((self.proc / "61").exists())

    def test_cdp_errors_fall_back_to_sigterm(self):
        self.spawn(70, "brave", f"--user-data-dir={self.profile}")
        self.endpoint(pid=70, on_close=CdpError("socket dropped"))
        out = self.close()
        self.assertEqual((out["closed"], out["method"]), (True, "SIGTERM"))
        self.assertEqual(self.killed, [(70, signal.SIGTERM)])

    def test_unknown_endpoint_pid_falls_back_to_sigterm(self):
        self.spawn(75, "brave", f"--user-data-dir={self.profile}")
        close_via = self.endpoint(pid=None)
        self.assertEqual(self.close()["method"], "SIGTERM")
        close_via.assert_not_called()

    def test_vanished_process_during_sigterm_is_tolerated(self):
        self.spawn(80, "brave", f"--user-data-dir={self.profile}")

        def kill(pid, sig):
            self.drop(pid)
            raise ProcessLookupError

        self.endpoint(reachable=False)
        out = close_cdp_browser(self.cfg, timeout=0.3, proc_root=self.proc, kill=kill)
        self.assertEqual((out["ok"], out["closed"]), (True, True))

    def test_stubborn_process_reports_failure_and_is_never_sigkilled(self):
        self.spawn(90, "brave", f"--user-data-dir={self.profile}")
        self.endpoint(reachable=False)
        sent: list[int] = []
        out = close_cdp_browser(self.cfg, timeout=0.2, proc_root=self.proc, kill=lambda p, s: sent.append(s))
        self.assertEqual((out["ok"], out["closed"], out["remaining"]), (False, False, [90]))
        self.assertEqual(sent, [signal.SIGTERM])
        if hasattr(signal, "SIGKILL"):
            self.assertNotIn(signal.SIGKILL, sent)

    def test_personal_profile_and_non_loopback_config_are_refused_before_any_scan(self):
        personal = Path.home() / ".config" / "BraveSoftware" / "Brave-Browser"
        for bad in (personal, personal / "Default", Path.home()):
            with self.subTest(profile=str(bad)), self.assertRaises(CdpSecurityError):
                close_cdp_browser(CdpConfig(profile_dir=str(bad)), proc_root=self.proc, kill=self.kill)
        with self.assertRaises(CdpSecurityError):
            close_cdp_browser(CdpConfig(host="10.0.0.5", profile_dir=str(self.profile)),
                              proc_root=self.proc, kill=self.kill)
        self.assertEqual(self.killed, [])


# -- inspect_window single-tab fallback ----------------------------------------------


class InspectWindowTitleLagTests(unittest.TestCase):
    TAB = {"id": "T1", "type": "page", "title": "New Page", "url": "https://new/",
           "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/T1"}
    DATA = {"w": 1000, "h": 700, "elements": [
        {"id": "k1", "role": "button", "label": "Go", "x": 1, "y": 2, "w": 30, "h": 10}]}

    def inspect(self, pid: int, isolated: list[int]):
        client = cdp_mod.CdpClient(config=CdpConfig(enabled=True, profile_dir="/tmp/kessel-isolated-profile"))
        window = cdp_mod.Window(id="0x1", pid=pid, app="brave", title="Old Title - Brave")
        with mock.patch.object(client, "_targets", return_value=[dict(self.TAB)]), \
                mock.patch.object(cdp_mod, "isolated_browser_pids", return_value=isolated), \
                mock.patch.object(cdp_mod, "CdpWebSocket") as ws, \
                mock.patch.object(client, "_eval", return_value=self.DATA):
            ws.return_value.__enter__.return_value = object()
            return client.inspect_window(window)

    def test_isolated_single_tab_with_lagging_title_falls_back_to_the_only_target(self):
        snap = self.inspect(pid=42, isolated=[41, 42])
        self.assertIsNotNone(snap)
        self.assertEqual(snap.mode, "cdp")
        self.assertEqual(snap.elements[0].attributes["cdp_target_id"], "T1")

    def test_personal_browser_with_non_matching_title_never_gets_cdp(self):
        self.assertIsNone(self.inspect(pid=99, isolated=[41, 42]))


# -- kessel cdp off / toggle ----------------------------------------------------------


def run_cli(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = main(argv)
    return code, out.getvalue(), err.getvalue()


class CdpOffCliTests(unittest.TestCase):
    CLOSED = {"ok": True, "closed": True, "method": "Browser.close", "pids": [1], "remaining": []}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg_path = Path(tmp.name) / "cfg" / "cdp.json"
        patchers = [
            mock.patch.dict(os.environ, {cdp_mod.ENV_CONFIG: str(self.cfg_path)}),
            mock.patch.object(cdp_mod, "_http_get_json", side_effect=CdpError("refused")),
            mock.patch("kessel.cli.main._default_engine", side_effect=AssertionError("driver built")),
        ]
        for p in patchers:
            p.start()
            self.addCleanup(p.stop)
        self.close = mock.patch.object(cdp_mod, "close_cdp_browser", return_value=dict(self.CLOSED))
        self.close_mock = self.close.start()
        self.addCleanup(self.close.stop)

    def enabled(self) -> bool:
        return json.loads(self.cfg_path.read_text())["enabled"]

    def test_off_closes_the_browser_with_the_saved_config(self):
        run_cli(["cdp", "on"])
        self.close_mock.assert_not_called()
        code, out, _ = run_cli(["cdp", "off", "--json"])
        self.assertEqual(code, 0)
        self.close_mock.assert_called_once()
        (cfg,), _ = self.close_mock.call_args
        self.assertIsInstance(cfg, CdpConfig)
        self.assertFalse(cfg.enabled)
        self.assertFalse(self.enabled())
        data = json.loads(out)
        self.assertEqual((data["ok"], data["enabled"], data["close"]["method"]), (True, False, "Browser.close"))

    def test_off_keep_open_skips_the_close(self):
        run_cli(["cdp", "on"])
        code, out, _ = run_cli(["cdp", "off", "--keep-open", "--json"])
        self.assertEqual(code, 0)
        self.close_mock.assert_not_called()
        self.assertFalse(self.enabled())
        self.assertNotIn("close", json.loads(out))

    def test_toggle_turning_off_closes_and_turning_on_does_not(self):
        code, _, _ = run_cli(["cdp", "toggle"])  # off -> on
        self.assertEqual((code, self.enabled()), (0, True))
        self.close_mock.assert_not_called()
        code, out, _ = run_cli(["cdp", "toggle", "--json"])  # on -> off
        self.assertEqual((code, self.enabled()), (0, False))
        self.close_mock.assert_called_once()
        self.assertIn("close", json.loads(out))

    def test_toggle_turning_off_with_keep_open_skips_the_close(self):
        run_cli(["cdp", "on"])
        run_cli(["cdp", "toggle", "--keep-open"])
        self.assertFalse(self.enabled())
        self.close_mock.assert_not_called()

    def test_on_status_and_launch_never_close(self):
        for argv in (["cdp", "on"], ["cdp", "status"], ["cdp"]):
            run_cli(argv)
        self.close_mock.assert_not_called()

    def test_text_output_reports_the_close(self):
        _, out, _ = run_cli(["cdp", "off"])
        self.assertIn("close: isolated browser closed (Browser.close)", out)
        self.close_mock.return_value = {"ok": True, "closed": False, "reason": "not_running"}
        _, out, _ = run_cli(["cdp", "off"])
        self.assertIn("close: isolated browser was not running", out)

    def test_failed_close_makes_the_command_fail_but_still_disables(self):
        self.close_mock.return_value = {"ok": False, "closed": False, "remaining": [9]}
        code, out, _ = run_cli(["cdp", "off", "--json"])
        self.assertNotEqual(code, 0)
        self.assertFalse(json.loads(out)["ok"])
        self.assertFalse(self.enabled())


# -- close op -------------------------------------------------------------------------


class NativeCloseDriver(OpaqueAppDriver):
    """Has a native ``close_window``; ``closes`` False models an app that ignores it."""

    def __init__(self, *, closes: bool = True, **kw) -> None:
        super().__init__(**kw)
        self.closes = closes

    def close_window(self, window_id):
        self.calls.append(("close_window", window_id))
        if self.closes:
            self.windows[:] = [w for w in self.windows if w.id != window_id]
        return ActionResult(True, "close_window")


class NativeCloseModalDriver(ModalDriver):
    """The app asks to save: closing opens a modal dialog and the window stays."""

    def close_window(self, window_id):
        self.calls.append(("close_window", window_id))
        self.open_dialog()
        self.screen = "dialog"
        return ActionResult(True, "close_window")


class CloseOpTests(unittest.TestCase):
    def test_closes_the_pinned_window_and_unpins_it(self):
        driver = NativeCloseDriver()
        runner = runner_for(driver)
        out = runner.run([FOCUS, {"op": "close"}])
        self.assertTrue(out["ok"], out)
        self.assertIn(("close_window", T3_ID), driver.calls)
        self.assertNotIn(T3_ID, [w.id for w in driver.windows])
        self.assertIn("closed com.t3tools.T3Code", out["steps"][1]["message"])
        self.assertIsNone(runner.ctx.window_id)
        self.assertIsNone(runner.ctx.window)
        self.assertTrue(runner.ctx.screen_dirty)

    def test_closes_a_named_window_and_keeps_the_pin(self):
        driver = NativeCloseDriver()
        runner = runner_for(driver)
        out = runner.run([FOCUS, {"op": "close", "window": "kitty"}])
        self.assertTrue(out["ok"], out)
        self.assertEqual([c for c in driver.calls if c[0] == "close_window"], [("close_window", "0x2")])
        self.assertEqual(runner.ctx.window_id, T3_ID)
        self.assertEqual([w.id for w in driver.windows], [T3_ID])

    def test_without_a_pinned_or_named_window_it_fails_cleanly(self):
        out = runner_for(NativeCloseDriver()).run([{"op": "close"}])
        self.assertEqual(out["error_code"], "window_not_found", out)
        out = runner_for(NativeCloseDriver()).run([{"op": "close", "window": "nope"}])
        self.assertEqual(out["error_code"], "window_not_found", out)

    def test_window_that_stays_open_reports_window_still_open(self):
        driver = NativeCloseDriver(closes=False)
        out = runner_for(driver).run([FOCUS, {"op": "close", "wait_s": 0.5}])
        self.assertEqual(out["error_code"], "window_still_open", out)
        self.assertIn("did not close within 0.5s", out["steps"][1]["message"])
        self.assertIn(T3_ID, [w.id for w in driver.windows])

    def test_save_prompt_binds_the_modal_and_discard_stays_guarded(self):
        driver = NativeCloseModalDriver()
        runner = runner_for(driver)
        out = runner.run([FOCUS, {"op": "close", "wait_s": 0.5}])
        self.assertEqual(out["error_code"], "close_dialog_open", out)
        self.assertIn(DIALOG, out["steps"][1]["message"])
        self.assertEqual(runner.ctx.window_id, DIALOG)
        # the next batch answers the dialog, and RiskGuard asks before discarding work
        clicks_before = len(driver.inputs())
        out = runner.run([{"op": "click_text", "match": CLICK_DISCARD["match"]}])
        self.assertEqual(out["error_code"], "confirmation_required", out)
        self.assertEqual(len(driver.inputs()), clicks_before)
        out = runner.run([CLICK_DISCARD])
        self.assertTrue(out["ok"], out)
        self.assertNotIn(DIALOG, [w.id for w in driver.windows])

    def test_existing_in_window_prompt_is_detected_before_closing_the_window(self):
        # Win11 Notepad: the save prompt lives inside the window, and WM_CLOSE would close the whole window.
        buttons = [Element(0, "button", "No guardar"), Element(1, "button", "Cancelar")]
        driver = NativeCloseDriver(closes=True, elements=buttons)
        driver.reports_modal = True  # models WindowsUiaDriver, which reports modality
        driver.close_prompt_before_close = True  # models WindowsUiaDriver's pre-close prompt check
        runner = runner_for(driver)
        out = runner.run([FOCUS, {"op": "close", "wait_s": 0.5}])
        self.assertEqual(out["error_code"], "close_dialog_open", out)
        self.assertIn(T3_ID, [w.id for w in driver.windows])
        self.assertEqual([c for c in driver.calls if c[0] == "close_window"], [])
        self.assertIn("No guardar", out["steps"][1]["message"])

    def test_non_windows_modal_reporter_closes_without_the_pre_inspect(self):
        # X11/Hyprland also report modality; the in-window pre-inspect is Windows-only.
        buttons = [Element(0, "button", "No guardar"), Element(1, "button", "Cancelar")]
        driver = NativeCloseDriver(closes=True, elements=buttons)
        driver.reports_modal = True
        runner = runner_for(driver)
        out = runner.run([FOCUS, {"op": "close", "wait_s": 0.5}])
        self.assertTrue(out["ok"], out)
        self.assertEqual([c for c in driver.calls if c[0] == "close_window"], [("close_window", T3_ID)])
        self.assertEqual([c for c in driver.calls if c[0] == "inspect"], [])

    def test_windows_settings_window_with_save_cancel_buttons_still_closes(self):
        # Ordinary Save/Cancel buttons are not an unsaved-changes prompt: a discard-type button is required.
        buttons = [Element(0, "button", "Save"), Element(1, "button", "Cancel")]
        driver = NativeCloseDriver(closes=True, elements=buttons)
        driver.reports_modal = True
        driver.close_prompt_before_close = True  # models WindowsUiaDriver's pre-inspect capability
        runner = runner_for(driver)
        out = runner.run([FOCUS, {"op": "close", "wait_s": 0.5}])
        self.assertTrue(out["ok"], out)
        self.assertEqual([c for c in driver.calls if c[0] == "close_window"], [("close_window", T3_ID)])

    def test_before_closing_only_a_discard_type_button_proves_a_prompt(self):
        self.assertFalse(_offers_discard(["Save", "Cancel"]))
        self.assertTrue(_offers_discard(["No guardar", "Cancelar"]))
        # After the close was asked for, the shared detection is unchanged (Quit/Cancel still counts).
        self.assertEqual(_close_prompt_buttons([Element(0, "button", "Quit"), Element(1, "button", "Cancel")]),
                         ["Quit", "Cancel"])

    def test_in_window_close_prompt_raises_close_dialog_open_and_binds_window_and_snapshot(self):
        buttons = [Element(i, "button", label) for i, label in enumerate(("Cancel", "Discard", "Save"))]
        driver = NativeCloseDriver(closes=False, elements=buttons)
        runner = runner_for(driver)
        out = runner.run([FOCUS, {"op": "close", "wait_s": 0.5}])
        self.assertEqual(out["error_code"], "close_dialog_open", out)
        message = out["steps"][1]["message"]
        for label in ("Cancel", "Discard", "Save"):
            self.assertIn(label, message)
        self.assertIn("click_text", message)
        self.assertEqual(runner.ctx.window_id, T3_ID)
        self.assertEqual([e.label for e in runner.ctx.last_snapshot.elements], ["Cancel", "Discard", "Save"])

    def test_spanish_prompt_and_unrelated_buttons(self):
        spanish = [Element(0, "push button", "Cancelar"), Element(1, "push button", "No guardar")]
        out = runner_for(NativeCloseDriver(closes=False, elements=spanish)).run([FOCUS, {"op": "close", "wait_s": 0.3}])
        self.assertEqual(out["error_code"], "close_dialog_open", out)
        unrelated = [Element(0, "button", "Cancel"), Element(1, "button", "Settings"), Element(2, "button", "Help")]
        out = runner_for(NativeCloseDriver(closes=False, elements=unrelated)).run([FOCUS, {"op": "close", "wait_s": 0.3}])
        self.assertEqual(out["error_code"], "window_still_open", out)
        lone = [Element(0, "button", "Save"), Element(1, "button", "Open")]
        out = runner_for(NativeCloseDriver(closes=False, elements=lone)).run([FOCUS, {"op": "close", "wait_s": 0.3}])
        self.assertEqual(out["error_code"], "window_still_open", out)

    def test_inspect_failure_falls_back_to_window_still_open(self):
        driver = NativeCloseDriver(closes=False)
        driver.inspect = mock.Mock(side_effect=RuntimeError("at-spi gone"))
        out = runner_for(driver).run([FOCUS, {"op": "close", "wait_s": 0.3}])
        self.assertEqual(out["error_code"], "window_still_open", out)

    def test_blocking_modal_is_ignored_by_drivers_that_do_not_report_modality(self):
        driver = NativeCloseDriver(closes=False)
        driver.windows.append(dialog())
        self.assertIsNone(KesselEngine(driver).blocking_modal(T3_ID))


class EngineCloseWindowTests(unittest.TestCase):
    def test_native_close_is_preferred(self):
        driver = NativeCloseDriver()
        res = KesselEngine(driver).close_window(T3_ID)
        self.assertTrue(res.ok)
        self.assertEqual([c for c in driver.calls if c[0] == "keys"], [])
        self.assertIn(("close_window", T3_ID), driver.calls)

    def test_without_native_close_it_focuses_and_sends_alt_f4_in_foreground(self):
        driver = StdioMockDriver()
        self.assertFalse(hasattr(driver, "close_window"))
        keys = mock.Mock(return_value=ActionResult(True, "keys"))
        driver.keys = keys
        res = KesselEngine(driver, risk_guard=RiskGuard("off")).close_window("kitty")
        self.assertTrue(res.ok)
        self.assertEqual(res.action, "close_window")
        keys.assert_called_once_with("alt+f4", delivery_mode="foreground")
        self.assertEqual(driver.calls[0], ("focus_window", "0x2"))

    def test_alt_f4_fallback_stops_when_focus_fails(self):
        driver = StdioMockDriver()
        driver.focus_window = mock.Mock(return_value=ActionResult(False, "focus_window", code="focus_failed"))
        driver.keys = mock.Mock()
        res = KesselEngine(driver).close_window("kitty")
        self.assertFalse(res.ok)
        driver.keys.assert_not_called()

    def test_unknown_window_is_an_error_and_sends_nothing(self):
        driver = NativeCloseDriver()
        res = KesselEngine(driver).close_window("ghost")
        self.assertFalse(res.ok)
        self.assertEqual([c for c in driver.calls if c[0] in ("close_window", "keys")], [])


# -- omarchy shell reload -------------------------------------------------------------


class ShellReloadTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        env = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.tmp / "config")})
        env.start()
        self.addCleanup(env.stop)
        restart = mock.patch.object(install, "restart_shell", return_value="Shell de Omarchy reiniciado.")
        self.restart = restart.start()
        self.addCleanup(restart.stop)

    def run_install(self, *args: str) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = install.main(list(args))
        return code, out.getvalue()

    def test_default_install_and_uninstall_restart_the_shell(self):
        code, out = self.run_install()
        self.assertEqual(code, 0)
        self.assertTrue(install.default_target().is_dir())
        self.assertEqual(self.restart.call_count, 1)
        self.assertIn("Shell de Omarchy reiniciado.", out)
        self.assertEqual(self.run_install("--uninstall")[0], 0)
        self.assertEqual(self.restart.call_count, 2)
        self.assertFalse(install.default_target().exists())

    def test_up_to_date_install_has_nothing_to_reload(self):
        self.run_install()
        self.restart.reset_mock()
        self.assertIn("Ya está al día", self.run_install()[1])
        self.restart.assert_not_called()

    def test_dry_run_no_restart_and_custom_target_skip_the_restart(self):
        custom = str(self.tmp / "custom" / install.PLUGIN_ID)
        for args in (("--dry-run",), ("--no-restart",), ("--target-dir", custom)):
            with self.subTest(args=args):
                self.assertEqual(self.run_install(*args)[0], 0)
        self.restart.assert_not_called()

    def test_uninstall_skips_the_restart_in_the_same_cases(self):
        self.run_install("--no-restart")
        custom = str(self.tmp / "custom" / install.PLUGIN_ID)
        self.run_install("--target-dir", custom)
        for args in (("--uninstall", "--dry-run"), ("--uninstall", "--no-restart"),
                     ("--uninstall", "--target-dir", custom)):
            with self.subTest(args=args):
                self.run_install(*args)
        self.restart.assert_not_called()

    def test_failed_install_does_not_restart(self):
        target = install.default_target()
        target.mkdir(parents=True)
        (target / "manifest.json").write_text('{"id": "someone.else"}')
        code, _ = self.run_install()
        self.assertEqual(code, 1)
        self.restart.assert_not_called()


class RestartShellTests(unittest.TestCase):
    def test_runs_the_binary_and_reports_success(self):
        run = mock.Mock(return_value=subprocess.CompletedProcess(["x"], 0))
        msg = install.restart_shell(which=lambda n: f"/usr/bin/{n}", run=run)
        self.assertEqual(msg, "Shell de Omarchy reiniciado.")
        self.assertEqual(run.call_args.args[0], ["/usr/bin/omarchy-restart-shell"])

    def test_missing_binary_failure_and_errors_never_raise(self):
        run = mock.Mock()
        self.assertIn("no está disponible", install.restart_shell(which=lambda n: None, run=run))
        run.assert_not_called()
        run = mock.Mock(return_value=subprocess.CompletedProcess(["x"], 3))
        self.assertIn("código 3", install.restart_shell(which=lambda n: "/x", run=run))
        run = mock.Mock(side_effect=subprocess.TimeoutExpired("x", 30))
        self.assertIn("no se pudo reiniciar", install.restart_shell(which=lambda n: "/x", run=run))
        run = mock.Mock(side_effect=OSError("boom"))
        self.assertIn("boom", install.restart_shell(which=lambda n: "/x", run=run))


if __name__ == "__main__":
    unittest.main()
