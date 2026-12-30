"""T22c: modal dialogs (drivers with ``reports_modal``) and unchanged behaviour for every other driver."""

from __future__ import annotations

import base64
import unittest

from kessel.adapters.mcp.runner import MtpRunner
from kessel.core.driver import OSDriver
from kessel.core.engine import KesselEngine, find_blocking_modal
from kessel.core.types import Element, Window
from kessel.drivers.hyprland_atspi.driver import HyprlandAtspiDriver
from kessel.drivers.linux_common import atspi_focus
from kessel.drivers.windows_uia.driver import WindowsUiaDriver
from kessel.drivers.x11_atspi.driver import X11AtspiDriver
from tests.unit.test_mtp_runner import SCREENS, T3_ID, OpaqueAppDriver, make_runner

APP, DIALOG, DISCARD = "com.t3tools.T3Code", "0xd1", "Cerrar sin guardar"
CLICK_DISCARD = {"op": "click_text", "match": DISCARD, "confirmed": True}  # discarding work asks first
SCREENS["dialog"] = [{"text": DISCARD, "x": 100, "y": 80, "w": 140, "h": 16},
                     {"text": "Cancelar", "x": 300, "y": 80, "w": 60, "h": 16}]


def dialog(wid=DIALOG, *, title="", parent=T3_ID, modal=True, **kw) -> Window:
    return Window(wid, 7171, APP, title, workspace="7", modal=modal, transient_for=parent, **kw)


class ModalDriver(OpaqueAppDriver):
    """X11-like: ``ctrl+w`` opens a modal dialog (on the next sleep, as a real app needs a moment), and a
    click while the dialog is up closes it."""

    reports_modal = True

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.pending = False

    def open_dialog(self, **kw) -> None:
        self.windows.append(dialog(**kw))  # bottom-to-top: the dialog is on top

    def sleep(self, _seconds: float) -> None:
        if self.pending:
            self.pending = False
            self.open_dialog()

    def keys(self, combo, *, delivery_mode="background"):
        if combo == "ctrl+w":
            self.pending = True
        return super().keys(combo, delivery_mode=delivery_mode)

    def click_xy(self, x, y, **kw):
        self.windows[:] = [w for w in self.windows if w.id != DIALOG]
        return super().click_xy(x, y, **kw)

    def capture_visual(self, window=None, *, annotate_som=True):
        snap = super().capture_visual(window, annotate_som=annotate_som)
        if window is not None and window.id == DIALOG:
            snap.image_b64 = base64.b64encode(b"PNG:dialog").decode()
        return snap

    def inputs(self) -> list[str]:
        return [c[0] for c in self.calls if c[0] in ("type_text", "keys", "click_xy", "scroll", "press", "fill")]


def runner_for(driver, **kw) -> MtpRunner:
    runner = make_runner(driver, **kw)
    ticks = iter(range(100_000))
    runner._clock = lambda: next(ticks) * 0.1
    if isinstance(driver, ModalDriver):
        runner._sleep = driver.sleep
    return runner


FOCUS = {"op": "focus", "window": T3_ID}


class ModalityDataTest(unittest.TestCase):
    def test_window_serializes_modality_only_when_set(self):
        self.assertNotIn("modal", Window("1", 1, "a", "t").to_dict())
        self.assertNotIn("transient_for", Window("1", 1, "a", "t").to_dict())
        out = dialog().to_dict()
        self.assertEqual((out["modal"], out["transient_for"]), (True, T3_ID))

    def test_only_the_x11_and_hyprland_drivers_report_modality(self):
        self.assertFalse(OSDriver.reports_modal)
        self.assertTrue(HyprlandAtspiDriver.reports_modal)
        self.assertTrue(X11AtspiDriver.reports_modal)
        self.assertFalse(KesselEngine(object()).reports_modal)  # a duck-typed driver without the attribute

    def test_only_windows_inspects_for_an_in_window_close_prompt_before_closing(self):
        self.assertFalse(OSDriver.close_prompt_before_close)
        self.assertTrue(WindowsUiaDriver.close_prompt_before_close)
        self.assertFalse(HyprlandAtspiDriver.close_prompt_before_close)
        self.assertFalse(X11AtspiDriver.close_prompt_before_close)
        self.assertFalse(KesselEngine(object()).close_prompt_before_close)

    def test_find_blocking_modal(self):
        main, other = Window("m", 1, "a", "Main"), Window("o", 2, "b", "Other")
        d1 = Window("d1", 1, "a", "", modal=True, transient_for="m")
        d2 = Window("d2", 1, "a", "", modal=True, transient_for="d1")
        blocking = lambda wins, wid: getattr(find_blocking_modal(wins, wid), "id", None)  # noqa: E731
        self.assertEqual(blocking([main, d1, other], "m"), "d1")
        self.assertEqual(blocking([main, d2, d1], "m"), "d2")  # dialog of a dialog: the deepest
        self.assertIsNone(blocking([main, d1, d2], "d2"))  # never itself
        self.assertIsNone(blocking([main, d1], "o"))
        self.assertIsNone(blocking([main, Window("d1", 1, "a", "", modal=True, transient_for="m", on_screen=False)], "m"))
        self.assertIsNone(blocking([main, Window("t", 1, "a", "Find", transient_for="m")], "m"))  # not modal
        loose = [Window(i, 1, "a", "", modal=True) for i in ("p1", "p2")]  # no transient_for: blocks its pid
        self.assertEqual(blocking([main, *loose, other], "m"), "p2")
        self.assertEqual(blocking([main, *loose], "p1"), "p2")
        self.assertIsNone(blocking([main, *loose], "p2"))
        self.assertIsNone(blocking([main, *loose, other], "o"))


class WaitWindowDialogTest(unittest.TestCase):
    def test_first_step_binds_the_dialog_not_the_main_window(self):
        driver = ModalDriver()
        driver.open_dialog()
        runner = runner_for(driver)
        out = runner.run([{"op": "wait_window", "app": "t3code"}])
        self.assertTrue(out["ok"], out)
        self.assertEqual(runner.ctx.window_id, DIALOG)

    def test_after_input_it_waits_for_the_dialog(self):
        driver = ModalDriver()
        runner = runner_for(driver)
        polls = []
        runner._sleep = lambda s: polls.append(1) if len(polls) < 5 else driver.open_dialog() if len(polls) == 5 \
            and not polls.append(1) else None
        out = runner.run([FOCUS, {"op": "keys", "combo": "ctrl+s"}, {"op": "wait_window", "app": "t3code"}])
        self.assertTrue(out["ok"], out)
        self.assertEqual(runner.ctx.window_id, DIALOG)

    def test_after_input_only_the_bound_window_times_out(self):
        out = runner_for(ModalDriver()).run(
            [FOCUS, {"op": "type", "text": "x"}, {"op": "wait_window", "app": "t3code", "timeout_s": 1}])
        self.assertEqual(out["error_code"], "window_timeout", out["steps"])
        self.assertIn("already bound window", out["steps"][2]["message"])

    def test_without_input_or_with_a_title_it_returns_at_once(self):
        out = runner_for(ModalDriver()).run([FOCUS, {"op": "wait_window", "app": "t3code", "timeout_s": 1}])
        self.assertTrue(out["ok"], out)
        out = runner_for(ModalDriver()).run(
            [FOCUS, {"op": "type", "text": "x"}, {"op": "wait_window", "title": "T3 Code", "timeout_s": 1}])
        self.assertTrue(out["ok"], out)


class BlockedInputTest(unittest.TestCase):
    STEPS = ({"op": "type", "text": "x", "clear": True}, {"op": "keys", "combo": "ctrl+a"},
             {"op": "click_xy", "x": 5, "y": 5}, {"op": "scroll", "direction": "down"})

    def test_input_to_a_blocked_window_sends_nothing(self):
        for step in self.STEPS:
            for explicit in ({}, {"window": T3_ID}):
                driver = ModalDriver()
                driver.open_dialog()
                out = runner_for(driver).run([FOCUS, {**step, **explicit}])
                self.assertEqual(out["error_code"], "modal_dialog_open", (step, out["steps"]))
                self.assertIn("'(untitled)' (0xd1)", out["steps"][1]["message"])
                self.assertEqual(driver.inputs(), [], step)

    def test_press_and_fill_check_the_snapshot_window(self):
        for step in ({"op": "press", "index": 0}, {"op": "fill", "index": 0, "text": "x"}):
            driver = ModalDriver(elements=[Element(0, "entry", "Name")])
            runner = runner_for(driver)
            read = driver.inspect
            driver.inspect = lambda *a, **k: (read(*a, **k), driver.open_dialog(title="Save"))[0]
            out = runner.run([FOCUS, {"op": "read_screen", "mode": "structured"}, step])
            self.assertEqual(out["error_code"], "modal_dialog_open", (step, out["steps"]))
            self.assertIn("'Save'", out["steps"][2]["message"])
            self.assertEqual(driver.inputs(), [])

    def test_a_key_that_opens_a_dialog_blocks_the_next_type(self):
        driver = ModalDriver()
        out = runner_for(driver).run([FOCUS, {"op": "keys", "combo": "ctrl+w"}, {"op": "type", "text": "x"}])
        self.assertEqual(out["error_code"], "modal_dialog_open", out["steps"])
        self.assertEqual(driver.inputs(), ["keys"])

    def test_the_dialog_itself_accepts_input(self):
        driver = ModalDriver()
        driver.open_dialog()
        out = runner_for(driver).run([{"op": "type", "text": "x", "window": DIALOG}])
        self.assertTrue(out["ok"], out)


class SelectAllDriver(ModalDriver):
    """``opens`` is the combo that brings up a dialog instead of selecting (LibreOffice in Spanish: ctrl+a)."""

    def __init__(self, *, opens: str = "", combo: tuple[str | None, str] = ("ctrl+a", ""), **kw) -> None:
        super().__init__(**kw)
        self.opens, self.combo = opens, combo

    def select_all_keys(self, window):
        return self.combo

    def keys(self, combo, *, delivery_mode="background"):
        if combo == self.opens:
            self.pending = True
        return super().keys(combo, delivery_mode=delivery_mode)


class SelectAllGuardTest(unittest.TestCase):
    CLEAR = ({"op": "type", "text": "x", "clear": True, "window": T3_ID},)

    def sent(self, driver):
        return [c[:2] for c in driver.calls if c[0] in ("keys", "type_text")]

    def test_a_dialog_opened_by_select_all_gets_nothing_typed(self):
        driver = SelectAllDriver(opens="ctrl+a")
        out = runner_for(driver).run(list(self.CLEAR))
        self.assertEqual(out["error_code"], "dialog_opened", out)
        self.assertIn("nothing", out["steps"][0]["message"].lower())
        self.assertEqual(self.sent(driver), [("keys", "ctrl+a")])
        self.assertIn(DIALOG, [w.id for w in driver.windows])  # left open

    def test_the_applications_own_shortcut_is_used(self):
        driver = SelectAllDriver(opens="ctrl+a", combo=("ctrl+e", ""))
        out = runner_for(driver).run(list(self.CLEAR))
        self.assertTrue(out["ok"], out)
        self.assertEqual(self.sent(driver), [("keys", "ctrl+e"), ("keys", "BackSpace"), ("type_text", "x")])

    def test_an_unknown_shortcut_fails_before_any_key(self):
        driver = SelectAllDriver(combo=(None, "the focus is not in a text that accessibility shows"))
        out = runner_for(driver).run(list(self.CLEAR))
        self.assertEqual(out["error_code"], "select_all_unknown", out)
        self.assertIn("accessibility", out["steps"][0]["message"])
        self.assertEqual(self.sent(driver), [])


class FakeTree:
    """An AT-SPI window as ``{path: (role, name, children, states)}``."""

    def __init__(self, nodes, *, binding="s;<Alt>es;<Control>e", found=True) -> None:
        self.nodes, self.binding, self.found = nodes, binding, found

    def find_window(self, window):
        return ("app", "/win") if self.found else None

    @staticmethod
    def prop(name, iface=""):
        return "props", "Get", name

    def many(self, calls, ms=3000):
        return [self.call(o, iface, method, args) for o, iface, method, args in calls]

    def call(self, o, iface, method, args=None, ms=3000):
        role, name, children, states = self.nodes[o[1]]
        if method == "GetChildren":
            return ([("app", c) for c in children],)
        if method == "GetRole":
            return (role,)
        if method == "GetState":
            return ([sum(1 << s for s in states), 0],)
        if method == "GetKeyBinding":
            return (self.binding,)
        return (name if args == "Name" else len(children),)


FRAME, ROOT_PANE, MENU_BAR, MENU, MENU_ITEM, PARAGRAPH, TABLE, TEXT, DIALOG_ROLE = 23, 46, 34, 33, 35, 73, 55, 61, 16
SHOWN, FOCUSED, EDITABLE, MULTI, SINGLE = 25, 12, 7, 17, 26


def office(content=None):
    nodes = {
        "/win": (FRAME, "Sin título 1", ["/root"], [SHOWN]),
        "/root": (ROOT_PANE, "", ["/bar", "/doc"], [SHOWN, FOCUSED]),
        "/bar": (MENU_BAR, "", ["/edit"], [SHOWN]),
        "/edit": (MENU, "Editar", ["/all"], [SHOWN]),
        "/all": (MENU_ITEM, "Seleccionar todo", [], []),
        "/doc": (60, "", ["/body"], [SHOWN]),
        "/body": (PARAGRAPH, "", [], [SHOWN]),
    }
    if content:
        nodes["/body"] = (content[0], "", [], [SHOWN, FOCUSED, *content[1]])
    return nodes


class SelectAllKeysTest(unittest.TestCase):
    WRITER = Window("w", 7, "libreoffice-writer", "Sin título 1")

    def ask(self, tree, window=None):
        return atspi_focus.select_all_keys(tree, window or self.WRITER)

    def test_other_applications_and_dialogs_keep_ctrl_a(self):
        no_atspi = FakeTree({}, found=False)
        self.assertEqual(self.ask(no_atspi, Window("x", 1, "Xed", "a")), ("ctrl+a", ""))
        self.assertEqual(self.ask(no_atspi, Window("d", 7, "Soffice", "Abrir", modal=True))[0], "ctrl+a")
        dlg = FakeTree({"/win": (DIALOG_ROLE, "Guardar", [], [SHOWN])})  # Hyprland: not marked as a dialog
        self.assertEqual(self.ask(dlg, Window("d", 7, "soffice", "Guardar"))[0], "ctrl+a")

    def test_the_document_takes_the_accelerator_of_its_menu(self):
        self.assertEqual(self.ask(FakeTree(office((PARAGRAPH, [EDITABLE, MULTI])))), ("ctrl+e", ""))
        english = office((PARAGRAPH, [EDITABLE, MULTI]))
        english["/all"] = (MENU_ITEM, "Select All", [], [])
        self.assertEqual(self.ask(FakeTree(english, binding="s;<Alt>ea;<Primary>a")), ("ctrl+a", ""))
        self.assertEqual(self.ask(FakeTree(office((TEXT, [EDITABLE, SINGLE])))), ("ctrl+a", ""))

    def test_it_says_why_instead_of_guessing(self):
        for tree, word in ((FakeTree(office()), "find bar"), (FakeTree(office((TABLE, [EDITABLE]))), "spreadsheet"),
                           (FakeTree(office(), found=False), "accessibility")):
            combo, why = self.ask(tree)
            self.assertIsNone(combo)
            self.assertIn(word, why)


class TypingWarningTest(unittest.TestCase):
    def type_into(self, focus):
        driver = OpaqueAppDriver()
        driver.non_text_focus = lambda window: focus
        out = make_runner(driver).run([{"op": "type", "text": "abc", "window": T3_ID}])
        return out, driver.ops("type_text")

    def test_typing_into_a_button_is_said_but_is_no_failure(self):
        out, typed = self.type_into(("button", "Buscar"))
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["steps"][0]["message"],
                         "typed 3 chars; warning: the focused control is button 'Buscar', not a text field")
        self.assertEqual(len(typed), 1)

    def test_no_warning_without_a_positive_answer(self):
        self.assertEqual(self.type_into(None)[0]["steps"][0]["message"], "typed 3 chars")

    @unittest.skipIf(atspi_focus.GLib is None, "needs gi")
    def test_only_a_focused_control_that_takes_no_text_is_judged(self):
        class Tree(FakeTree):
            heavy: set = set()

            def app_name(self, obj):
                return self.app

            def call(self, o, iface, method, args=None, ms=3000):
                if method == "GetMatches":
                    return ([("app", c) for c, node in self.nodes.items() if FOCUSED in node[3]],)
                return super().call(o, iface, method, args, ms)

        def ask(role, states=(), app="xed"):
            tree = Tree({"/x": (role, "Buscar", [], [FOCUSED, *states])})
            tree.app = app
            return atspi_focus.non_text_focus(tree, Window("w", 1, app, "t"))

        self.assertEqual(ask(43), ("button", "Buscar"))
        self.assertEqual(ask(31), ("list", "Buscar"))
        self.assertIsNone(ask(TEXT, [EDITABLE]))  # a field
        self.assertIsNone(ask(TABLE, [EDITABLE]))  # a spreadsheet
        self.assertIsNone(ask(60))  # terminal / unknown surface
        self.assertIsNone(ask(43, app="soffice"))  # never asked: Calc hangs


class CompletionPopupTest(unittest.TestCase):
    """A file dialog's completion popup swallows the first click outside it (``DISCARD`` is at 2580, 1057)."""

    def click(self, popup, *, escape_closes=True, parent=T3_ID):
        class Driver(ModalDriver):
            def completion_popups(self, window):
                return list(self.popups)

            def keys(self, combo, *, delivery_mode="background"):
                if combo == "Escape" and escape_closes:
                    self.popups.clear()
                return super().keys(combo, delivery_mode=delivery_mode)

        driver = Driver()
        driver.popups = [popup]
        driver.open_dialog(parent=parent, modal=parent is not None, title="Guardar como")
        out = runner_for(driver).run([{"op": "click_text", "match": DISCARD, "window": DIALOG, "confirmed": True}],
                                     return_image="never")
        self.assertTrue(out["ok"], out)
        return driver.inputs(), out["steps"][0]["message"]

    def test_the_popup_is_closed_first_and_the_button_clicked_once(self):
        inputs, message = self.click((2420, 980, 500, 40))
        self.assertEqual(inputs, ["keys", "click_xy"])
        self.assertIn("closed the completion popup first", message)

    def test_a_popup_that_stays_is_said_and_still_one_click(self):
        inputs, message = self.click((2420, 980, 500, 40), escape_closes=False)
        self.assertEqual(inputs, ["keys", "click_xy"])
        self.assertIn("may only have closed it", message)

    def test_a_click_inside_the_popup_or_outside_dialogs_sends_no_escape(self):
        for name, kw in {"inside": dict(popup=(2400, 969, 700, 700)),
                         "not a dialog": dict(popup=(2420, 980, 500, 40), parent=None)}.items():
            with self.subTest(name):
                self.assertEqual(self.click(**kw)[0], ["click_xy"])


class FollowDialogTest(unittest.TestCase):
    def test_keys_then_click_text_follows_and_the_next_read_returns_to_the_parent(self):
        driver = ModalDriver()
        runner = runner_for(driver)
        out = runner.run([FOCUS, {"op": "keys", "combo": "ctrl+w"}, CLICK_DISCARD,
                          {"op": "read_screen", "mode": "ocr"}])
        self.assertTrue(out["ok"], out["steps"])
        self.assertIn(f"modal dialog {DIALOG} in front of {T3_ID}; now bound", out["steps"][2]["message"])
        self.assertEqual(runner.ctx.window_id, T3_ID)
        self.assertIn("Ask anything", out["screen_text"])

    def test_read_screen_follows_and_missing_text_is_reported_on_the_dialog(self):
        driver = ModalDriver()
        driver.open_dialog()
        runner = runner_for(driver)
        out = runner.run([FOCUS, {"op": "read_screen", "mode": "ocr"}, {"op": "click_text", "match": "New chat"}])
        self.assertIn("now bound", out["steps"][1]["message"])
        self.assertEqual(out["error_code"], "text_not_found")
        self.assertIn(DISCARD, out["screen_text"])
        self.assertEqual(runner.ctx.window_id, DIALOG)

    def test_an_explicit_blocked_window_is_read_with_a_warning_and_never_clicked(self):
        driver = ModalDriver()
        driver.open_dialog()
        out = runner_for(driver).run([{"op": "read_screen", "mode": "ocr", "window": T3_ID},
                                      {"op": "click_text", "match": "New chat", "window": T3_ID}])
        self.assertTrue(out["steps"][0]["ok"])
        self.assertIn(f"warning: modal dialog '(untitled)' ({DIALOG})", out["steps"][0]["message"])
        self.assertIn("Ask anything", out["screen_text"])
        self.assertEqual(out["error_code"], "modal_dialog_open")
        self.assertEqual(driver.inputs(), [])

    def test_wait_text_keeps_its_window(self):
        driver = ModalDriver()
        driver.open_dialog()
        runner = runner_for(driver)
        out = runner.run([FOCUS, {"op": "wait_text", "contains": "New chat", "mode": "ocr"}])
        self.assertTrue(out["ok"], out)
        self.assertEqual(runner.ctx.window_id, T3_ID)

    def test_closing_a_dialog_returns_to_a_parent_that_was_open_before_launch(self):
        driver = ModalDriver()
        runner = runner_for(driver)
        launch = driver.list_windows
        out = runner.run([{"op": "launch", "app": "t3code"}, {"op": "keys", "combo": "ctrl+w"},
                          CLICK_DISCARD, {"op": "type", "text": "x"}])
        self.assertIs(driver.list_windows.__func__, launch.__func__)
        self.assertTrue(out["ok"], out["steps"])
        self.assertEqual(runner.ctx.window_id, T3_ID)
        self.assertIn(T3_ID, runner.ctx.launch_before_ids)

    def test_wait_settled_after_the_dialog_closed_does_not_demand_another_change(self):
        driver = ModalDriver()
        driver.open_dialog()
        runner = runner_for(driver)
        out = runner.run([FOCUS, CLICK_DISCARD, {"op": "wait_settled"}])
        self.assertTrue(out["ok"], out["steps"])
        self.assertEqual(runner.ctx.window_id, T3_ID)

    def test_wait_settled_waits_for_a_closing_dialog_to_go_before_choosing_its_window(self):
        driver = ModalDriver()
        driver.open_dialog()
        closing = []

        def click_xy(x, y, **kw):  # the dialog is unmapped a moment after the click
            closing.append(1)
            return OpaqueAppDriver.click_xy(driver, x, y, **kw)

        def sleep(_seconds):
            if closing:
                driver.windows[:] = [w for w in driver.windows if w.id != DIALOG]

        driver.click_xy = click_xy
        runner = runner_for(driver)
        runner._sleep = sleep
        out = runner.run([FOCUS, CLICK_DISCARD, {"op": "wait_settled"}])
        self.assertTrue(out["ok"], out["steps"])
        self.assertEqual(runner.ctx.window_id, T3_ID)

    def test_an_untitled_dialog_is_not_treated_as_a_splash(self):
        driver = ModalDriver()
        driver.open_dialog()
        runner = runner_for(driver)
        out = runner.run([{"op": "focus", "window": DIALOG}, {"op": "wait_ready"}])
        self.assertTrue(out["ok"], out)
        self.assertEqual(runner.ctx.window_id, DIALOG)


class NonReportingDriverParityTest(unittest.TestCase):
    """KDE and GNOME (``reports_modal`` False) behave exactly as before T22c."""

    def test_wait_window_keeps_first_match_that_is_not_pinned(self):
        driver = OpaqueAppDriver()
        driver.windows += [Window("0xa", 7171, APP, "Settings", on_screen=False),
                           dialog(title="Looks modal", focused=True)]
        runner = runner_for(driver)
        out = runner.run([FOCUS, {"op": "wait_window", "app": "t3code", "focus": False}])
        self.assertTrue(out["ok"], out)
        self.assertEqual(runner.ctx.window_id, "0xa")

    def test_wait_window_returns_the_pinned_window_at_once_even_after_input(self):
        for step in ({"op": "type", "text": "x"}, {"op": "keys", "combo": "ctrl+s"},
                     {"op": "click_xy", "x": 1, "y": 1}, {"op": "scroll", "direction": "down"}):
            driver = OpaqueAppDriver()
            runner = runner_for(driver)
            slept = []
            runner._sleep = slept.append
            out = runner.run([FOCUS, step, {"op": "wait_window", "app": "t3code", "timeout_s": 1}])
            self.assertTrue(out["ok"], (step, out["steps"]))
            self.assertEqual((runner.ctx.window_id, slept), (T3_ID, []))

    def test_a_window_flagged_modal_neither_blocks_nor_is_followed(self):
        driver = OpaqueAppDriver()
        driver.windows.append(dialog())
        runner = runner_for(driver)
        slept = []
        runner._sleep = slept.append
        out = runner.run([FOCUS, {"op": "keys", "combo": "ctrl+l"}, {"op": "type", "text": "x"},
                          {"op": "click_text", "match": "New chat"}, {"op": "read_screen", "mode": "ocr"}])
        self.assertTrue(out["ok"], out["steps"])
        self.assertEqual((runner.ctx.window_id, slept), (T3_ID, []))
        self.assertNotIn("modal", " ".join(s["message"] for s in out["steps"]))

    def test_a_click_text_that_loses_its_window_forgets_the_previous_click(self):
        driver = OpaqueAppDriver()
        runner = runner_for(driver)
        runner.run([FOCUS, {"op": "click_text", "match": "New chat"},
                    {"op": "click_text", "match": "New chat", "window": "gone"}], stop_on_error=False)
        self.assertIsNone(runner.ctx.last_click_text)

    def test_list_windows_calls_per_batch_are_unchanged(self):
        driver = OpaqueAppDriver()
        calls, real = [], driver.list_windows
        driver.list_windows = lambda: (calls.append(1), real())[1]
        out = make_runner(driver).run([FOCUS, {"op": "keys", "combo": "ctrl+l"},
                                       {"op": "click_text", "match": "New chat"}, {"op": "type", "text": "x"}])
        self.assertTrue(out["ok"], out)
        self.assertEqual(len(calls), 10)  # measured at fe32b1a


if __name__ == "__main__":
    unittest.main()
