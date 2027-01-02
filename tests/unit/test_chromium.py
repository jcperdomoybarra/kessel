"""Chromium and Electron apps: accessibility asked for at launch, unnamed switches, page text, background fill."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from kessel.adapters.mcp import launch
from kessel.core.types import Element, Rect, Window
from kessel.drivers.hyprland_atspi import input_wl
from kessel.drivers.linux_common import atspi as atspi_mod
from kessel.drivers.x11_atspi import input_x11
from tests.unit.test_input_and_cli import FakeHypr, FakeProcs, field
from tests.unit.test_mtp_runner import T3_ID, OpaqueAppDriver, make_runner
from tests.unit.test_names_and_states import BUTTON, CHECKED, LABEL, PANEL, TOGGLE, Form
from tests.unit.test_x11_atspi import FIELD, FakeAtspi, make_rig

A11Y = "--force-renderer-accessibility"
STATIC, LINK, SECTION = 116, 88, 85


class LaunchAsksForAccessibilityTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def _exe(self, rel: str, *, bundle: bool = False) -> str:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\n")
        path.chmod(0o755)
        if bundle:
            (path.parent / "resources.pak").write_bytes(b"")
        return str(path)

    def _spawn(self, argv, env=None):
        seen = {}

        def popen(cmd, **kw):
            seen.update(argv=cmd, env=kw["env"])
            return type("P", (), {"pid": 1})()

        launch.spawn_detached(argv, base_env=env or {"PATH": str(self.root / "bin")}, popen_fn=popen)
        return seen

    def test_an_electron_app_its_link_and_its_wrapper_script(self):
        app = self._exe("opt/App/app", bundle=True)
        wrapper = self._exe("opt/App/launcher")
        link = self.root / "bin" / ("myapp.exe" if os.name == "nt" else "myapp")
        link.parent.mkdir()
        link.symlink_to(app)
        for argv0 in (app, wrapper, str(link), "myapp"):
            got = self._spawn([argv0, "file.txt"])
            self.assertEqual(got["argv"], [argv0, A11Y, "file.txt"], argv0)
            self.assertEqual(got["env"]["ACCESSIBILITY_ENABLED"], "1")

    def test_a_browser_is_not_slowed(self):
        inside = self._exe("opt/google/chrome/google-chrome", bundle=True)  # what /usr/bin/google-chrome links to
        for argv0 in ("/usr/bin/chromium", "/usr/bin/brave", inside):
            got = self._spawn([argv0])
            self.assertEqual(got["argv"], [argv0], argv0)
            self.assertNotIn("ACCESSIBILITY_ENABLED", got["env"])

    def test_other_apps_are_started_as_they_are(self):
        argv = [self._exe("bin/mousepad"), "file.txt"]
        got = self._spawn(argv)
        self.assertEqual(got["argv"], argv)
        self.assertNotIn("ACCESSIBILITY_ENABLED", got["env"])

    def test_the_callers_own_flag_stands(self):
        app = self._exe("opt/App/app", bundle=True)
        self.assertEqual(self._spawn([app, A11Y + "=basic"])["argv"], [app, A11Y + "=basic"])


def static(name, x, y, w=200, parent="pane", **kw):
    return {"role": STATIC, "name": name, "box": (x, y, w, 16), "parent": parent, **kw}


def block(y, parent="pane"):
    return {"role": SECTION, "box": (50, y, 400, 16), "parent": parent}


def switch(y, parent, state=0):
    return {"role": TOGGLE, "box": (442, y + 8, 1, 1), "parent": parent, "state": state,
            "attrs": {"xml-roles": "switch"}}


class Page(Form):
    """A Form whose nodes know their children, in the order given."""

    def _answer(self, o, iface, method, args):
        if method == "GetChildren":
            return ([("app", p) for p, n in self.nodes.items() if "/" + n.get("parent", "?") == o[1]],)
        return super()._answer(o, iface, method, args)


def settings(**extra):
    """OpenCode's: title, description and switch are all siblings; the switch itself is 1x1."""
    return Page(
        walked=True, pane={"role": PANEL, "box": (0, 0, 500, 400)},
        s1=block(80), t1=static("Accept automatically", 50, 80, parent="s1"),
        s2=block(100), d1=static("Requests are approved", 50, 100, parent="s2"),
        p1={"role": PANEL, "box": (442, 90, 24, 16), "parent": "pane"}, w1=switch(90, "p1"),
        s3=block(160), t2=static("Show reasoning", 50, 160, parent="s3"),
        s4=block(180), d2=static("Show it in the timeline", 50, 180, parent="s4"),
        p2={"role": PANEL, "box": (442, 170, 24, 16), "parent": "pane"}, w2=switch(170, "p2", CHECKED), **extra)


@unittest.skipIf(atspi_mod.GLib is None, "needs gi")
class SwitchNamesTest(unittest.TestCase):
    def test_each_switch_takes_the_title_of_its_row_and_tells_its_state(self):
        got = settings().read()
        self.assertEqual([(e.role, e.label, e.attributes.get("states", [])) for e in got],
                         [("toggle button", "Accept automatically", []), ("toggle button", "Show reasoning", ["checked"]),
                          ("label", "Requests are approved", []), ("label", "Show it in the timeline", [])])
        self.assertEqual((got[0].rect.w, got[0].rect.h), (24, 16))  # where it is drawn, not the 1x1 input

    def test_a_switch_level_with_the_second_line_only_still_takes_the_title(self):
        page = Page(walked=True, pane={"role": PANEL, "box": (0, 0, 500, 400)},
                    s=block(80), t=static("Expand edit tools", 50, 80, parent="s"),
                    s2=block(101), d=static("Two lines of description", 50, 101, parent="s2"),
                    p={"role": PANEL, "box": (442, 101, 24, 16), "parent": "pane"}, w=switch(101, "p"))
        self.assertEqual(page.names(), [("toggle button", "Expand edit tools"), ("label", "Two lines of description")])

    def test_a_row_of_its_own(self):
        page = Page(walked=True, row={"role": PANEL, "box": (0, 80, 500, 40)},
                    left={"role": SECTION, "box": (10, 80, 300, 40), "parent": "row"},
                    t=static("Wrap lines", 10, 82, parent="left"), d=static("In the editor", 10, 100, parent="left"),
                    right={"role": SECTION, "box": (442, 90, 24, 16), "parent": "row"}, w=switch(90, "right"))
        self.assertEqual(page.names(), [("toggle button", "Wrap lines"), ("label", "In the editor")])

    def test_no_label_is_borrowed_across_another_control_or_from_afar(self):
        page = Page(walked=True, pane={"role": PANEL, "box": (0, 0, 500, 400)},
                    s=block(20), t=static("Far above", 50, 20, parent="s"),
                    p={"role": PANEL, "box": (442, 200, 24, 16), "parent": "pane"}, w=switch(200, "p"),
                    q={"role": PANEL, "box": (442, 230, 24, 16), "parent": "pane"}, w2=switch(230, "q"))
        self.assertEqual(page.names(), [("label", "Far above")])  # no control borrows it

    def test_only_what_says_it_is_a_switch_or_a_checkbox(self):
        page = settings()
        page.nodes["/w1"].pop("attrs")
        self.assertEqual(page.names(), [
            ("toggle button", "Show reasoning"), ("label", "Accept automatically"),
            ("label", "Requests are approved"), ("label", "Show it in the timeline")])

    def test_a_link_in_the_description_does_not_hide_the_title(self):
        page = settings(l={"role": LINK, "name": "More", "box": (260, 100, 30, 16), "parent": "s2"})
        self.assertIn(("toggle button", "Accept automatically"), page.names())

    def test_a_reused_reference_is_still_fresh(self):
        page = settings()
        self.assertEqual(page.verify_fresh(page.read()[0]), (True, ""))


class Web(atspi_mod.AtspiClient):
    def __init__(self, toolkit, *texts):
        super().__init__()
        self.toolkit, self.texts, self.asked = toolkit, texts, []  # texts: (name, extents)

    def _connect(self):
        pass

    def find_window(self, window):
        self.asked.append("find")
        return ("app", "/win")

    def call(self, o, iface, method, args=None, ms=3000):
        self.asked.append(method)
        if method == "Get":
            return (self.toolkit,)
        return ([("app", f"/{i}") for i in range(len(self.texts))],)

    def many(self, calls, ms=3000):
        self.timed_out = False
        out = []
        for o, _, method, _ in calls:
            if o[1] == "/win":
                out.append(((0, 0, 800, 600),))
            else:
                name, box = self.texts[int(o[1][1:])]
                out.append((name,) if method == "Get" else (box,))
        return out


@unittest.skipIf(atspi_mod.GLib is None, "needs gi")
class PageTextsTest(unittest.TestCase):
    WINDOW = Window("w", 1, "demo", "Demo")

    def test_the_x11_driver_offers_it(self):
        driver = make_rig()[0]
        driver.atspi = Web("Chromium", ("No Git", (10, 10, 60, 16)))
        self.assertEqual(driver.page_texts(self.WINDOW), ["No Git"])

    def test_only_what_has_a_place_in_the_window(self):
        web = Web("Chromium", ("No Git", (10, 10, 60, 16)), ("for screen readers", (10, 10, 1, 1)),
                  ("below the fold", (10, 900, 60, 16)))
        self.assertEqual(web.page_texts(self.WINDOW), ["No Git"])

    def test_other_toolkits_are_asked_nothing_twice(self):
        web = Web("gtk", ("Label", (10, 10, 60, 16)))
        self.assertEqual(web.page_texts(self.WINDOW), [])
        del web.asked[:]
        self.assertEqual(web.page_texts(self.WINDOW), [])
        self.assertEqual(web.asked, [])


class TextChecksSeePageTextTest(unittest.TestCase):
    def _run(self, texts, *steps):
        driver = OpaqueAppDriver(screen="home")
        driver.page_texts = lambda window: list(texts)
        runner = make_runner(driver)
        ticks = iter(range(0, 10_000))
        runner._clock = lambda: next(ticks) * 0.5
        return runner.run([{"op": "focus", "window": T3_ID}, *steps])

    def test_assert_and_wait_find_it(self):
        out = self._run(["No Git"], {"op": "assert_text", "contains": "no git"},
                        {"op": "wait_text", "contains": "No Git", "timeout_s": 2})
        self.assertTrue(out["ok"], out)

    def test_it_is_not_gone_while_the_page_has_it(self):
        out = self._run(["Saving draft"], {"op": "wait_text", "until_gone": "Saving draft", "timeout_s": 2})
        self.assertEqual(out["error_code"], "wait_text_timeout")


class WebQuestionStillAsksTest(unittest.TestCase):
    """A structured read has the buttons of a web page but not its question, which OCR used to read."""

    def _driver(self, texts):
        replace = Element(0, "button", "Replace", rect=Rect(2430, 1000, 80, 30, global_rect=(2430, 1000, 80, 30)))
        driver = OpaqueAppDriver(screen="home", elements=[replace])
        driver.page_texts = lambda window: list(texts)
        return driver

    def test_replace_under_an_overwrite_question_needs_confirmation(self):
        for step in ({"op": "click_text", "match": "Replace"}, {"op": "press", "index": 0}):
            driver = self._driver(["notes.txt already exists. Replace it?"])
            out = make_runner(driver).run([{"op": "focus", "window": T3_ID},
                                           {"op": "read_screen", "mode": "structured"}, step])
            self.assertEqual(out["error_code"], "confirmation_required", (step, out["steps"][-1]))

    def test_replace_without_such_a_question_goes_through(self):
        out = make_runner(self._driver(["Edit the line"])).run(
            [{"op": "focus", "window": T3_ID}, {"op": "read_screen", "mode": "structured"},
             {"op": "press", "index": 0}])
        self.assertTrue(out["ok"], out)


class ChromiumAtspi(FakeAtspi):
    """No EditableText; ``GrabFocus`` focuses the field inside its window, which it does not activate."""

    def __init__(self, toolkit="Chromium", state=1 << 7):
        super().__init__(editable=False, focused=False)
        self.toolkit, self.state = toolkit, state

    def call(self, o, iface, method, args=None, ms=3000):
        if method == "Get" and args is not None and "ToolkitName" in str(args):
            return (self.toolkit,)
        if method == "GrabFocus" and o == FIELD:
            self.focused = True
        got = super().call(o, iface, method, args, ms)
        return ([got[0][0] | self.state, 0],) if method == "GetState" else got


class BackgroundFillTest(unittest.TestCase):
    def _rig(self, atspi=None, active="0x100"):
        driver, engine, fx, ft, fc, _ = make_rig()
        fa = driver.atspi = atspi or ChromiumAtspi()
        ft.atspi = fa
        engine.inspect()
        fx.active = active
        return engine, fx, ft, fa

    def test_a_focused_window_is_typed_into_and_no_focus_changes(self):
        engine, fx, ft, fa = self._rig()
        res = engine.fill(1, "hola mundo")
        self.assertTrue(res.ok, res.message)
        self.assertEqual((res.readback, res.verified, fx.focused), ("hola mundo", True, []))
        self.assertIn("already had the focus", res.message)

    def test_another_window_in_front_is_left_alone(self):
        engine, fx, ft, fa = self._rig(active="0x200")
        res = engine.fill(1, "hola")
        self.assertEqual(res.code, "foreground_required")
        self.assertEqual((ft.events, fx.focused), ([], []))
        self.assertNotIn("GrabFocus", [c[2] for c in fa.calls])

    def test_other_toolkits_read_only_fields_and_submit_still_need_foreground(self):
        for atspi, kw in ((ChromiumAtspi("gtk"), {}), (ChromiumAtspi(state=0), {}),
                          (ChromiumAtspi(), {"submit": True, "confirmed": True})):
            engine, fx, ft, fa = self._rig(atspi)
            res = engine.fill(1, "hola", **kw)
            self.assertEqual(res.code, "foreground_required", (atspi.toolkit, atspi.state, kw))
            self.assertEqual((ft.events, fx.focused), ([], []))

    def test_keys_that_never_arrive_are_not_reported_as_written(self):
        engine, fx, ft, fa = self._rig()
        fa.text, ft.atspi = "hola mundo", None  # the field keeps its old text, which contains the new one
        with mock.patch.object(input_x11, "PASTE_POLL", 0.02):
            res = engine.fill(1, "hola")
        self.assertEqual((res.ok, res.verified, res.code), (False, False, "not_verified"))

    def test_a_lost_clear_is_not_reported_as_written(self):
        engine, fx, ft, fa = self._rig()
        fa.text = "viejo "
        send = ft.send_combo
        ft.send_combo = lambda combo: None if combo == "BackSpace" else send(combo)
        with mock.patch.object(input_x11, "PASTE_POLL", 0.02):
            res = engine.fill(1, "hola")
        self.assertEqual((res.readback, res.code), ("viejo hola", "not_verified"))

    def test_the_invisible_characters_of_a_rich_editor_are_not_old_text(self):
        engine, fx, ft, fa = self._rig()
        fa.text = "\ufeff"
        ft.send_combo = lambda combo: None  # the editor never drops its marker
        res = engine.fill(1, "hola")
        self.assertEqual((res.ok, res.readback), (True, "\ufeffhola"))

    def test_the_first_key_waits_for_the_focus_to_arrive(self):
        class Late(ChromiumAtspi):
            polls = 0

            def call(self, o, iface, method, args=None, ms=3000):
                if method == "GetState" and o == FIELD and any(c[2] == "GrabFocus" for c in self.calls):
                    self.polls += 1
                    self.focused = self.polls > 3
                got = super().call(o, iface, method, args, ms)
                if method == "GrabFocus":
                    self.focused = False  # the renderer has not answered yet
                return got

        engine, fx, ft, fa = self._rig(Late())
        focused_at_key = []
        send = ft.send_combo
        ft.send_combo = lambda combo: (focused_at_key.append(fa.focused), send(combo))
        res = engine.fill(1, "hola")
        self.assertTrue(res.ok, res.message)
        self.assertTrue(focused_at_key and all(focused_at_key))


class WaylandBackgroundFillTest(unittest.TestCase):
    """The same background fill on Hyprland."""

    class Hypr(FakeHypr):
        def __init__(self, address="0xabc", title="Compose - Mousepad", **kw):
            super().__init__(title=title, **kw)
            self.active["address"] = address

    def _fill(self, atspi=None, hypr=None, arrives=True, text="hola", old="", **kw):
        atspi = atspi or ChromiumAtspi()
        atspi.text = old
        hypr, procs = hypr or self.Hypr(), FakeProcs(atspi, paste_works=arrives)
        with mock.patch.object(input_wl, "_run", procs), mock.patch.multiple(input_wl, PASTE_POLL=0.02,
                                                                            PASTE_GRACE=0.0):
            res = input_wl.fill_atspi(atspi, hypr, field(), text, window_id="0xabc", **kw)
        return res, hypr, procs, atspi

    def test_the_first_write_into_the_active_window_changes_no_window_focus(self):
        res, hypr, procs, atspi = self._fill()
        self.assertEqual((res.ok, res.readback, hypr.focused), (True, "hola", []), res.message)
        self.assertIn("already had the focus", res.message)
        self.assertIn("GrabFocus", [c[2] for c in atspi.calls])

    def test_another_window_in_front_is_left_alone(self):
        for hypr in (self.Hypr("0xdef"), self.Hypr(pid=1), self.Hypr(title="Other window")):
            res, hypr, procs, atspi = self._fill(hypr=hypr)
            self.assertEqual(res.code, "foreground_required", hypr.active)
            self.assertEqual((procs.calls, hypr.focused), ([], []))
            self.assertNotIn("GrabFocus", [c[2] for c in atspi.calls])

    def test_other_toolkits_read_only_fields_and_submit_still_need_foreground(self):
        for atspi, kw in ((ChromiumAtspi("gtk"), {}), (ChromiumAtspi(state=0), {}),
                          (ChromiumAtspi(), {"submit": True})):
            res, hypr, procs, _ = self._fill(atspi, **kw)
            self.assertEqual(res.code, "foreground_required", (atspi.toolkit, atspi.state, kw))
            self.assertEqual((procs.calls, hypr.focused), ([], []))

    def test_keys_that_never_arrive_are_not_reported_as_written(self):
        res = self._fill(arrives=False, old="hola mundo")[0]
        self.assertEqual((res.ok, res.verified, res.code), (False, False, "not_verified"))


if __name__ == "__main__":
    unittest.main()
