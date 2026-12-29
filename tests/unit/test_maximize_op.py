"""Focused unit tests for the native ``maximize`` kessel_run op."""

from __future__ import annotations

import unittest
from dataclasses import replace

from kessel.adapters.mcp.runner import MAXIMIZE_SETTLE_S, MtpRunner, OPS, validate_steps
from kessel.core.engine import KesselEngine
from kessel.core.safety import RiskGuard
from kessel.core.types import ActionResult, Rect, Window
from tests.unit.stdio_mock import StdioMockDriver

WID = "0x7a3"
ORIGIN = (2410, 969)
NARROW = (720, 786)
WIDE = (1728, 786)


def _window(wid: str = WID, app: str = "OrcaSlicer", title: str = "prueba.stl - OrcaSlicer",
            size: tuple[int, int] = NARROW, focused: bool = True) -> Window:
    x, y = ORIGIN
    w, h = size
    return Window(wid, 7171, app, title, workspace="7", focused=focused,
                  rect=Rect(x, y, w, h, global_rect=(float(x), float(y), float(w), float(h))))


class MaximizeDriver(StdioMockDriver):
    """Window whose rect flips between narrow tiled and wide maximized on each toggle."""

    def __init__(self, window: Window | None = None, *, supported: bool = True) -> None:
        windows = [window or _window(), _window("0x2", "kitty", "~/Projects", NARROW, focused=False)]
        super().__init__([], windows)
        self.toggle_ok = supported
        self.maximized = False
        self.sleeps: list[float] = []

    def _resize(self, win: Window, size: tuple[int, int]) -> None:
        x, y = ORIGIN
        w, h = size
        win.rect = Rect(x, y, w, h, global_rect=(float(x), float(y), float(w), float(h)))

    def ops(self, name: str) -> list[tuple]:
        return [c for c in self.calls if c[0] == name]

    def toggle_maximize(self, window_id: str) -> ActionResult:
        self.calls.append(("toggle_maximize", window_id))
        if not self.toggle_ok:
            return ActionResult(False, "toggle_maximize", code="not_supported",
                                message="Window maximize is not supported by this driver.")
        win = next(w for w in self.windows if w.id == window_id)
        self.maximized = not self.maximized
        self._resize(win, WIDE if self.maximized else NARROW)
        return ActionResult(True, "toggle_maximize", message=f"Toggled maximize on {window_id}",
                            data={"window": window_id, "maximized": self.maximized})


class NoToggleDriver(StdioMockDriver):
    """Driver class that predates maximize support: no toggle_maximize attribute at all."""

    toggle_maximize = None  # type: ignore[assignment]


def _runner(driver: StdioMockDriver, *, sleeps: list[float] | None = None) -> MtpRunner:
    engine = KesselEngine(driver, risk_guard=RiskGuard("enforce"))

    def sleep(seconds: float) -> None:
        (sleeps if sleeps is not None else []).append(seconds)

    return MtpRunner(engine, sleep_fn=sleep)


class MaximizeOpTests(unittest.TestCase):
    def test_op_is_registered_with_window_and_restore(self):
        self.assertIn("maximize", OPS)
        self.assertEqual(validate_steps([{"op": "maximize"}])[0],
                         {"op": "maximize", "window": None, "restore": False})
        parsed = validate_steps([{"op": "maximize", "window": "OrcaSlicer", "restore": True}])[0]
        self.assertEqual((parsed["window"], parsed["restore"]), ("OrcaSlicer", True))

    def test_maximize_pinned_window_updates_ctx_and_keeps_it_maximized(self):
        driver = MaximizeDriver()
        sleeps: list[float] = []
        runner = _runner(driver, sleeps=sleeps)
        runner.ctx.origin = (1.0, 2.0)
        runner.ctx.size = NARROW

        out = runner.run([{"op": "focus", "window": WID}, {"op": "maximize"}])

        self.assertTrue(out["ok"], out)
        self.assertEqual(driver.ops("toggle_maximize"), [("toggle_maximize", WID)])
        self.assertIn(MAXIMIZE_SETTLE_S, sleeps)
        msg = out["steps"][1]["message"]
        self.assertIn("maximized", msg)
        self.assertIn(f"{WIDE[0]}x{WIDE[1]}", msg)
        self.assertEqual((runner.ctx.window.rect.w, runner.ctx.window.rect.h), WIDE)
        self.assertIsNone(runner.ctx.origin)
        self.assertIsNone(runner.ctx.size)
        self.assertTrue(runner.ctx.screen_dirty)
        self.assertIsNone(runner.ctx.auto_maximized_window_id)  # explicit op persists past the batch
        self.assertEqual(driver.maximized, True)

    def test_maximize_explicit_window_binds_other_target(self):
        driver = MaximizeDriver()
        runner = _runner(driver)
        out = runner.run([{"op": "maximize", "window": "kitty"}])

        self.assertTrue(out["ok"], out)
        self.assertEqual(runner.ctx.window_id, "0x2")
        self.assertEqual(driver.ops("toggle_maximize"), [("toggle_maximize", "0x2")])
        self.assertIn(f"{WIDE[0]}x{WIDE[1]}", out["steps"][0]["message"])

    def test_restore_true_unmaximizes_and_reports_dimensions(self):
        driver = MaximizeDriver()
        driver.maximized = True
        driver._resize(driver.windows[0], WIDE)
        runner = _runner(driver)
        out = runner.run([{"op": "focus", "window": WID},
                          {"op": "maximize", "restore": True}])

        self.assertTrue(out["ok"], out)
        self.assertEqual(driver.ops("toggle_maximize"), [("toggle_maximize", WID)])
        msg = out["steps"][1]["message"]
        self.assertIn("restored", msg)
        self.assertIn(f"{NARROW[0]}x{NARROW[1]}", msg)
        self.assertEqual((runner.ctx.window.rect.w, runner.ctx.window.rect.h), NARROW)

    def test_missing_driver_support_fails_cleanly_with_not_supported(self):
        driver = NoToggleDriver([], [_window()])
        runner = _runner(driver)
        out = runner.run([{"op": "maximize", "window": WID}])

        self.assertFalse(out["ok"])
        self.assertEqual(out["error_code"], "not_supported")
        self.assertEqual(out["steps"][0]["code"], "not_supported")
        self.assertIn("not supported", out["steps"][0]["message"].lower())

    def test_driver_not_supported_result_fails_cleanly(self):
        driver = MaximizeDriver(supported=False)
        runner = _runner(driver)
        out = runner.run([{"op": "maximize", "window": WID}])

        self.assertFalse(out["ok"])
        self.assertEqual(out["error_code"], "not_supported")
        self.assertEqual(driver.ops("toggle_maximize"), [("toggle_maximize", WID)])


if __name__ == "__main__":
    unittest.main()
