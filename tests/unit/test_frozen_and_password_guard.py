"""A password prompt holds background input too; a frozen app is not taken for a vanished control."""

from __future__ import annotations

import unittest

from kessel.adapters.mcp.runner import MtpRunner, StepError
from kessel.core.engine import APP_UNRESPONSIVE, KesselEngine
from kessel.core.types import Element, Rect, Window
from kessel.drivers.linux_common.atspi import AtspiClient
from tests.unit.test_core import MockDriver, button

try:
    from gi.repository import Gio, GLib
except (ImportError, ValueError):
    Gio = GLib = None

PROMPT = Window("0xprompt", 177, "Gcr-prompter", "", workspace="1", focused=True)


class BackgroundInputWithPromptOpenTest(unittest.TestCase):
    def setUp(self):
        self.driver = MockDriver([button("Name", "entry")])
        self.engine = KesselEngine(self.driver)
        self.snap = self.engine.inspect("firefox")
        self.driver.windows.append(PROMPT)
        self.engine.secret_prompt = PROMPT.app

    def fill(self):
        return self.engine.fill(0, "hunter2", snapshot_id=self.snap.snapshot_id, delivery_mode="background")

    def test_background_fill_type_and_keys_are_refused(self):
        results = [self.fill(), self.engine.type_text("x"), self.engine.keys("Return")]
        self.assertEqual([r.code for r in results], ["password_prompt_open"] * 3)
        for name in ("fill", "type_text", "keys"):
            self.assertEqual(self.driver.calls_named(name), [])

    def test_background_fill_goes_through_once_the_prompt_closed(self):
        self.driver.windows.remove(PROMPT)
        self.assertTrue(self.fill().ok)
        self.assertEqual(self.engine.secret_prompt, "")

    def test_stop_on_error_false_halts_batch_on_password_prompt_open(self):
        runner = MtpRunner(self.engine, sleep_fn=lambda s: None)
        out = runner.run([
            {"op": "focus", "window": "firefox"},
            {"op": "type", "text": "hunter2"},
            {"op": "type", "text": "should-not-run"},
        ], stop_on_error=False)
        self.assertEqual((out["ok"], out["error_code"], out["failed_step"]),
                         (False, "password_prompt_open", 1), out)
        self.assertEqual(len(out["steps"]), 2)
        self.assertEqual(self.driver.calls_named("type_text"), [])


class _Bus:
    """Answers Name/Role/State from the main loop; the methods in ``hung`` time out instead."""

    def __init__(self, hung=(), gone=False):
        self.hung, self.gone = set(hung), gone

    def call(self, name, path, iface, method, args, reply_type, flags, ms, cancellable, done, i):
        what = args.unpack()[1] if method == "Get" else method
        GLib.idle_add(lambda: done(self, what, i) and False)

    def call_finish(self, what):
        if what in self.hung:
            raise GLib.Error.new_literal(Gio.io_error_quark(), "Timeout was reached", Gio.IOErrorEnum.TIMED_OUT)
        if self.gone:
            raise GLib.Error.new_literal(Gio.dbus_error_quark(), "no such object", Gio.DBusError.UNKNOWN_OBJECT)
        value = {"Name": GLib.Variant("(v)", (GLib.Variant("s", "Save"),)),
                 "GetRole": GLib.Variant("(u)", (43,)),
                 "GetState": GLib.Variant("(au)", ([1 << 25, 0],))}[what]
        return value


def _element(**attributes) -> Element:
    return Element(0, "button", "Save", native_ref=(":1.5", "/a"), attributes=attributes)


@unittest.skipIf(GLib is None, "PyGObject (gi) is not available")
class VerifyFreshTimeoutTest(unittest.TestCase):
    def verify(self, element=None, **bus):
        client = AtspiClient()
        client.bus = _Bus(**bus)
        return client.verify_fresh(element or _element())

    def test_answering_app(self):
        self.assertEqual(self.verify(), (True, ""))

    def test_missing_object_is_still_reported_as_gone(self):
        self.assertEqual(self.verify(gone=True), (False, "object no longer exists"))

    def test_timeout_is_not_reported_as_gone(self):
        self.assertEqual(self.verify(hung=("Name", "GetRole")), (False, APP_UNRESPONSIVE))

    def test_timeout_in_a_later_read_is_not_a_closed_menu(self):
        self.assertEqual(self.verify(_element(popup=True), hung=("GetState",)), (False, APP_UNRESPONSIVE))


class _FrozenDriver(MockDriver):
    """The control was read, then the app stopped answering; OCR would still see its window."""

    def __init__(self, elements):
        super().__init__(elements)
        self.fresh = (False, APP_UNRESPONSIVE)


class FrozenAppClickTest(unittest.TestCase):
    def runner(self, element):
        self.driver = _FrozenDriver([element])
        engine = KesselEngine(self.driver)
        runner = MtpRunner(engine, sleep_fn=lambda s: None)
        runner.ctx.last_snapshot = engine.inspect("firefox")
        runner._click_ocr = lambda *a: self.fail("fell back to OCR on a frozen app")
        return runner

    def test_engine_says_unresponsive_not_stale(self):
        driver = _FrozenDriver([button("Report")])
        engine = KesselEngine(driver)
        snap = engine.inspect("firefox")
        res = engine.press(0, snapshot_id=snap.snapshot_id)
        self.assertEqual(res.code, "app_unresponsive")
        self.assertEqual(driver.calls_named("press"), [])

    def assert_refused(self, runner, button="left"):
        with self.assertRaises(StepError) as caught:
            runner._click_text({"match": "Report", "nth": None, "confirmed": False, "remember_as": None,
                                "delivery_mode": "foreground", "button": button, "click_count": 1})
        self.assertEqual(caught.exception.code, "app_unresponsive")
        for name in ("press", "click_xy"):
            self.assertEqual(self.driver.calls_named(name), [])

    def test_click_text_does_not_fall_back_to_ocr(self):
        self.assert_refused(self.runner(button("Report")))

    def test_cell_does_not_fall_back_to_ocr_either(self):
        rect = Rect(10, 10, 50, 20, global_rect=(10.0, 10.0, 50.0, 20.0))
        runner = self.runner(button("Report", "table cell", rect=rect))
        runner.ctx.screen_dirty = False  # cells only match where the last read saw them
        self.assert_refused(runner)

    def test_header_without_a_usable_point_does_not_fall_back_to_ocr(self):
        runner = self.runner(button("Report", "column header"))
        runner.ctx.screen_dirty = True
        self.assert_refused(runner, button="right")

    def test_pointer_only_control_out_of_view_does_not_fall_back_to_ocr(self):
        element = button("Report", "check box")
        element.attributes["pointer_only"] = True
        self.assert_refused(self.runner(element))

    def test_batch_reports_app_unresponsive(self):
        runner = self.runner(button("Report"))
        out = runner.run([{"op": "read_screen", "window": "firefox", "mode": "structured"},
                          {"op": "click_text", "match": "Report", "optional": True}])
        self.assertEqual((out["error_code"], out["failed_step"]), ("app_unresponsive", 1), out)
        self.assertEqual(self.driver.calls_named("press") + self.driver.calls_named("click_xy"), [])

    def test_stop_on_error_false_halts_batch_on_app_unresponsive(self):
        runner = self.runner(button("Report"))
        out = runner.run([
            {"op": "read_screen", "window": "firefox", "mode": "structured"},
            {"op": "click_text", "match": "Report"},
            {"op": "type", "text": "should-not-run"},
        ], stop_on_error=False)
        self.assertEqual((out["ok"], out["error_code"], out["failed_step"]),
                         (False, "app_unresponsive", 1), out)
        self.assertEqual(len(out["steps"]), 2)
        self.assertEqual(self.driver.calls_named("type_text"), [])


if __name__ == "__main__":
    unittest.main()
