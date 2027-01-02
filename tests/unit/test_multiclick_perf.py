"""Task 49: multi-click batches must not pay a blind MODAL_SETTLE_S pause on every click.

A 5-click ``kessel_run`` batch used to sleep 0.2 s between every pair of clicks (0.8 s of pure sleep) on
drivers without ``windows_settled`` (X11, Windows).  Now every modal-reporting built-in driver reports whether
windows are settled, and the runner polls with a short grace instead of sleeping blindly, while still catching
a modal dialog as soon as it appears.
"""

from __future__ import annotations

import types
import unittest

from kessel.adapters.mcp.runner import MODAL_POLL_S, MODAL_SETTLE_S, MtpRunner
from kessel.core.types import Window
from kessel.drivers.windows_uia import WindowsUiaDriver
from kessel.drivers.windows_uia import win32 as W
from kessel.drivers.x11_atspi import X11AtspiDriver
from tests.unit.test_mtp_runner import T3_ID, OpaqueAppDriver, make_runner

DIALOG_ID = "0xd1"
APP = "com.t3tools.T3Code"


class SimulatedTime:
    """Fake clock + sleep: records every sleep the runner asks for and advances time."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def clock(self) -> float:
        return self.now

    @property
    def total(self) -> float:
        return sum(self.sleeps)


def simulated_runner(driver) -> tuple[MtpRunner, SimulatedTime]:
    runner = make_runner(driver)
    time = SimulatedTime()
    runner._sleep = time.sleep
    runner._clock = time.clock
    return runner, time


class ModalReporter(OpaqueAppDriver):
    reports_modal = True


class SettledModalReporter(ModalReporter):
    """A driver that can tell the runner no window is on its way."""

    def __init__(self, *, unsettled_polls: int = 0, **kw) -> None:
        super().__init__(**kw)
        self.unsettled_polls = unsettled_polls

    def windows_settled(self, window_id: str) -> bool:
        if self.unsettled_polls > 0:
            self.unsettled_polls -= 1
            return False
        return True


class OpeningDialogDriver(ModalReporter):
    """A modal dialog maps on the next sleep after a trigger key/click (same model as ModalDriver)."""

    def __init__(self, *, open_after_sleeps: int = 1, **kw) -> None:
        super().__init__(**kw)
        self.pending = False
        self.open_after_sleeps = open_after_sleeps
        self.sleep_count = 0

    def open_dialog(self) -> None:
        self.windows.append(Window(DIALOG_ID, 7171, APP, "Guardar", workspace="7", modal=True,
                                   transient_for=T3_ID))

    def sleep(self, _seconds: float) -> None:
        if self.pending:
            self.sleep_count += 1
            if self.sleep_count >= self.open_after_sleeps:
                self.pending = False
                self.open_dialog()

    def keys(self, combo, *, delivery_mode="background"):
        if combo == "ctrl+w":
            self.pending = True
        return super().keys(combo, delivery_mode=delivery_mode)


class DelayedSettledDialogDriver(OpeningDialogDriver):
    """Windows/X11-like: unsettled until the dialog has mapped on the second poll."""

    def __init__(self, **kw) -> None:
        super().__init__(open_after_sleeps=2, **kw)

    def windows_settled(self, window_id: str) -> bool:
        return not self.pending and self.sleep_count >= self.open_after_sleeps


def legacy_settle_dialogs(self) -> None:
    """The old fallback for drivers without ``windows_settled``: a blind 0.2 s pause per click."""
    if self.ctx.dialog_pending and self.engine.reports_modal:
        self._sleep(MODAL_SETTLE_S)
    self.ctx.dialog_pending = False


FIVE_CLICKS = [{"op": "click_xy", "x": 10 + i, "y": 20 + i, "coord_space": "global", "window": T3_ID}
               for i in range(5)]


class MultiClickSleepTest(unittest.TestCase):
    def test_five_click_batch_sleeps_far_less_than_before(self):
        driver = ModalReporter()
        runner, time = simulated_runner(driver)
        runner._settle_dialogs = types.MethodType(legacy_settle_dialogs, runner)
        out = runner.run(FIVE_CLICKS, return_image="never")
        self.assertTrue(out["ok"], out)
        before = time.total
        self.assertAlmostEqual(before, 4 * MODAL_SETTLE_S)  # 0.8 s of pure sleep

        driver = ModalReporter()
        runner, time = simulated_runner(driver)
        out = runner.run(FIVE_CLICKS, return_image="never")
        self.assertTrue(out["ok"], out)
        after = time.total
        self.assertAlmostEqual(after, 4 * MODAL_POLL_S)  # 0.08 s
        self.assertLess(after, before / 5, (before, after))
        self.assertEqual(len(driver.ops("click_xy")), 5)

    def test_driver_that_reports_settled_does_not_wait_the_full_settle_window(self):
        driver = SettledModalReporter()
        runner, time = simulated_runner(driver)
        out = runner.run(FIVE_CLICKS, return_image="never")
        self.assertTrue(out["ok"], out)
        self.assertAlmostEqual(time.total, 4 * MODAL_POLL_S)
        self.assertLess(time.total, MODAL_SETTLE_S)

    def test_unsettled_driver_polls_until_settled_then_stops_immediately(self):
        driver = SettledModalReporter(unsettled_polls=2)  # first transition takes 3 polls
        runner, time = simulated_runner(driver)
        out = runner.run(FIVE_CLICKS[:2], return_image="never")
        self.assertTrue(out["ok"], out)
        self.assertAlmostEqual(time.total, 3 * MODAL_POLL_S)
        self.assertLess(time.total, MODAL_SETTLE_S)


class ModalStillCaughtTest(unittest.TestCase):
    def test_dialog_opened_by_previous_key_is_caught_after_one_short_poll(self):
        driver = OpeningDialogDriver()
        runner, time = simulated_runner(driver)
        runner._sleep = lambda s: (time.sleep(s), driver.sleep(s))[0]
        out = runner.run([{"op": "focus", "window": T3_ID}, {"op": "keys", "combo": "ctrl+w"},
                          {"op": "type", "text": "x"}], return_image="never")
        self.assertEqual(out["error_code"], "modal_dialog_open", out["steps"])
        self.assertEqual(driver.ops("type_text"), [])
        self.assertEqual(time.sleeps, [MODAL_POLL_S])
        self.assertIn(DIALOG_ID, out["steps"][2]["message"])

    def test_delayed_dialog_on_settling_driver_is_caught_as_soon_as_it_maps(self):
        driver = DelayedSettledDialogDriver()
        runner, time = simulated_runner(driver)
        runner._sleep = lambda s: (time.sleep(s), driver.sleep(s))[0]
        out = runner.run([{"op": "focus", "window": T3_ID}, {"op": "keys", "combo": "ctrl+w"},
                          {"op": "type", "text": "x"}], return_image="never")
        self.assertEqual(out["error_code"], "modal_dialog_open", out["steps"])
        self.assertEqual(driver.ops("type_text"), [])
        self.assertEqual(len(time.sleeps), 2)  # caught on the second poll, not after the 0.2 s deadline
        self.assertAlmostEqual(time.total, 2 * MODAL_POLL_S)
        self.assertLess(time.total, MODAL_SETTLE_S)


class DriverWindowSettledTest(unittest.TestCase):
    def test_x11_windows_settled_compares_x11_and_atspi_window_counts(self):
        class X11:
            def __init__(self, windows):
                self.windows = windows

            def list_windows(self):
                return list(self.windows)

        class Atspi:
            def __init__(self, titles):
                self.titles = titles
                self.screen_coords = False

            def window_titles(self, pids):
                return {pid: self.titles for pid in pids if self.titles is not None}

        main = Window("0x1", 42, "app", "Main")
        dialog = Window("0x2", 42, "app", "Save", modal=True, transient_for="0x1")
        drv = X11AtspiDriver(x11=X11([main]), atspi=Atspi([("Main", False)]), xtest=object(),
                             clipboard=object(), mpris=object())
        self.assertTrue(drv.windows_settled("0x1"))
        drv.x11.windows = [main, dialog]
        self.assertFalse(drv.windows_settled("0x1"))  # X11 shows two, AT-SPI still one: dialog not done
        drv.atspi.titles = [("Main", False), ("Save", True)]
        self.assertTrue(drv.windows_settled("0x1"))

    def test_windows_windows_settled_uses_process_input_idle(self):
        class Win32:
            def __init__(self, idle):
                self.idle = idle

            def window_info(self, hwnd):
                return W.WindowInfo(hwnd, pid=123, title="App")

            def wait_input_idle(self, pid, timeout_s=0.0):
                return self.idle

        drv = object.__new__(WindowsUiaDriver)
        drv.win32, drv.uia = Win32(False), object()
        self.assertFalse(drv.windows_settled("0x00000100"))
        drv.win32.idle = True
        self.assertTrue(drv.windows_settled("0x00000100"))


if __name__ == "__main__":
    unittest.main()
