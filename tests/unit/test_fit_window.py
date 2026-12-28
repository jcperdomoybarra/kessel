"""A window hanging off the screen: focus/launch puts it back inside and says so."""
import unittest

from kessel.adapters.mcp.runner import MtpRunner
from kessel.core import geometry
from kessel.core.engine import KesselEngine
from kessel.drivers.hyprland_atspi.hyprland import HyprlandClient
from kessel.drivers.x11_atspi.x11 import X11Client

from tests.unit.stdio_mock import StdioMockDriver

SCREEN = [(0, 0, 1600, 1000)]


class GeometryTest(unittest.TestCase):
    def test_off_screen(self):
        self.assertFalse(geometry.off_screen((0, 0, 1600, 1000), SCREEN))
        self.assertFalse(geometry.off_screen((-1, 0, 800, 600), SCREEN))  # a 1px border is nothing
        self.assertTrue(geometry.off_screen((1205, 729, 900, 600), SCREEN))
        self.assertTrue(geometry.off_screen((-300, 100, 900, 600), SCREEN))

    def test_spanning_two_monitors_is_on_screen(self):
        self.assertFalse(geometry.off_screen((1200, 100, 900, 600), [*SCREEN, (1600, 0, 1600, 1000)]))

    def test_fit_box(self):
        self.assertEqual(geometry.fit_box((1205, 729, 900, 600), SCREEN[0]), (700, 400, 900, 600))
        self.assertEqual(geometry.fit_box((-300, 100, 900, 600), SCREEN[0]), (0, 100, 900, 600))
        self.assertEqual(geometry.fit_box((55, 79, 2200, 600), SCREEN[0]), (0, 79, 1600, 600))


class FittingDriver(StdioMockDriver):
    note = "warning: moved"
    fitted: list = []

    def fit_window(self, window_id):
        self.fitted.append(window_id)
        return self.note


class RunnerWarnsTest(unittest.TestCase):
    def test_focus_reports_the_fit(self):
        driver = FittingDriver()
        driver.fitted = []
        engine = KesselEngine(driver)
        win = engine.list_windows()[0]
        out = MtpRunner(engine).run([{"op": "focus", "window": win.id}], return_image="never")
        self.assertEqual(driver.fitted, [win.id])
        self.assertIn("warning: moved", out["steps"][0]["message"])


class FakeHypr(HyprlandClient):
    def __init__(self, floating, obeys=True):
        self.sent: list[str] = []
        self.obeys = obeys
        self.win = {"address": "0xa", "at": [1500, 100], "size": [900, 600], "floating": floating, "monitor": 0}

    def clients(self):
        return [dict(self.win)]

    def monitors(self):
        return [{"id": 0, "x": 0, "y": 0, "width": 3840, "height": 2160, "scale": 2.0, "reserved": [0, 30, 0, 0]}]

    def _dispatch(self, expr):
        self.sent.append(expr)
        if self.obeys:
            self.win["at"] = [1020, 100]
        return "ok"


class HyprlandFitTest(unittest.TestCase):
    def test_tiled_is_only_warned(self):
        hypr = FakeHypr(floating=False)
        self.assertIn("tiled", hypr.fit_window("0xa"))
        self.assertEqual(hypr.sent, [])

    def test_floating_is_moved(self):
        hypr = FakeHypr(floating=True)
        self.assertIn("moved", hypr.fit_window("0xa"))
        self.assertIn("x=1020, y=100", hypr.sent[0])

    def test_inside_says_nothing(self):
        hypr = FakeHypr(floating=True)
        hypr.win["at"] = [10, 40]
        self.assertEqual(hypr.fit_window("0xa"), "")
        self.assertEqual(hypr.sent, [])


class FakeX11(X11Client):
    root = 1

    def __init__(self, geo, obeys=True):
        self.geo = list(geo)  # client area
        self.obeys = obeys
        self.sent: list = []
        self.lib = type("L", (), {"XFlush": lambda *_: 0})()
        self.dpy = None

    def _geometry(self, xid):
        return (*self.geo, True)

    def _cardinals(self, window, name):
        return {"_NET_FRAME_EXTENTS": [5, 5, 29, 5], "_NET_WORKAREA": [0, 0, 1600, 960]}.get(name, [])

    def _current_desktop(self):
        return 0

    def monitors(self):
        return [{"x": 0, "y": 0, "width": 1600, "height": 1000, "primary": True}]

    def _send_client_message(self, window, message, data):
        self.sent.append((message, data))
        if self.obeys:
            self.geo = data[1:5]


class X11FitTest(unittest.TestCase):
    def test_moved_inside_frame_included(self):
        x = FakeX11((1205, 729, 900, 600))
        self.assertIn("moved", x.fit_window("0x10"))
        self.assertEqual(x.geo, [695, 355, 900, 600])

    def test_a_wm_that_ignores_us_is_reported(self):
        self.assertIn("could not", FakeX11((1205, 729, 900, 600), obeys=False).fit_window("0x10"))

    def test_inside_says_nothing(self):
        x = FakeX11((100, 100, 900, 600))
        self.assertEqual(x.fit_window("0x10"), "")
        self.assertEqual(x.sent, [])


if __name__ == "__main__":
    unittest.main()
