"""Modal dialogs on Hyprland: it lists no modality, so the application (AT-SPI) or a refused focus tells."""

from __future__ import annotations

import unittest

from kessel.adapters.mcp.runner import MtpRunner
from kessel.core.engine import KesselEngine
from kessel.core.types import ActionResult
from kessel.drivers.hyprland_atspi.driver import HyprlandAtspiDriver
from kessel.drivers.hyprland_atspi.hyprland import HyprlandClient
from kessel.drivers.linux_common import atspi as atspi_mod

MAIN, DLG, DLG2, OTHER, FOREIGN = "0xa1", "0xd1", "0xd2", "0xa2", "0xf1"
MONITOR = {"id": 0, "name": "eDP-1", "x": 0, "y": 0, "width": 1920, "height": 1080, "scale": 1.0, "focused": True}


def client(addr, title, *, pid=10, size=(800, 600), floating=False, history=0, **kw):
    return {"address": addr, "title": title, "pid": pid, "class": "demo", "at": [0, 0], "size": list(size),
            "floating": floating, "focusHistoryID": history, "mapped": True, "hidden": False, "monitor": 0,
            "workspace": {"id": 1, "name": "1"}, **kw}


def dialog(addr=DLG, title="Guardar", **kw):
    return client(addr, title, **{"size": (300, 200), "floating": True, **kw})


class FakeHypr(HyprlandClient):
    """``shadowed``: windows Hyprland itself knows to be behind a modal, so it refuses to focus them."""

    def __init__(self, *clients, active=MAIN, shadowed=()):
        super().__init__("")
        self.items, self.active, self.shadowed, self.focused = list(clients), active, set(shadowed), []

    def clients(self):
        return self.items

    def monitors(self):
        return [MONITOR]

    def active_window(self):
        return next((c for c in self.items if c["address"] == self.active), {})

    def _dispatch(self, expr):
        wid = expr.split("address:")[1].split('"')[0]
        self.focused.append(wid)
        if wid not in self.shadowed:
            self.active = wid
        return "ok"


class FakeAtspi:
    def __init__(self, titles=None):
        self.titles, self.asked = titles or {}, []

    def window_titles(self, pids):
        self.asked.append(set(pids))
        return {p: t for p, t in self.titles.items() if p in pids}


def driver_for(hypr, titles=None):
    return HyprlandAtspiDriver(hypr=hypr, atspi=FakeAtspi(titles), mpris=object())


def modals(drv):
    return {w.id: w.transient_for for w in drv.list_windows() if w.modal}


class ModalMarkTest(unittest.TestCase):
    def test_the_dialog_the_application_calls_modal_is_marked_with_its_parent(self):
        drv = driver_for(FakeHypr(client(MAIN, "Doc"), dialog(), client(FOREIGN, "Guardar", pid=11)),
                         {10: [("Doc", False), ("Guardar", True)]})
        self.assertEqual(modals(drv), {DLG: MAIN})
        self.assertEqual(KesselEngine(drv).blocking_modal(MAIN).id, DLG)
        self.assertIsNone(KesselEngine(drv).blocking_modal(FOREIGN))

    def test_a_dialog_that_is_not_modal_blocks_nothing(self):
        drv = driver_for(FakeHypr(client(MAIN, "Doc"), dialog()), {10: [("Doc", False), ("Guardar", False)]})
        self.assertEqual(modals(drv), {})

    def test_applications_with_one_window_are_not_asked(self):
        drv = driver_for(FakeHypr(client(MAIN, "Doc"), client(FOREIGN, "x", pid=11), dialog(DLG, hidden=True)))
        drv.list_windows()
        self.assertEqual(drv.atspi.asked, [])

    def test_same_or_unknown_title_still_finds_the_dialog(self):
        for title, told in (("Doc", "Doc"), ("", ""), ("demo", "")):
            for order in (1, -1):
                hypr = FakeHypr(*[client(MAIN, "Doc"), dialog(title=title)][::order])
                self.assertEqual(modals(driver_for(hypr, {10: [("Doc", False), (told, True)]})), {DLG: MAIN},
                                 (title, order))

    def test_a_dialog_of_a_dialog_blocks_both(self):
        drv = driver_for(FakeHypr(client(MAIN, "Doc"), dialog(), dialog(DLG2, "¿Seguro?")),
                         {10: [("Doc", False), ("Guardar", True), ("¿Seguro?", True)]})
        self.assertEqual(modals(drv), {DLG: MAIN, DLG2: DLG})
        engine = KesselEngine(drv)
        self.assertEqual([engine.blocking_modal(w).id for w in (MAIN, DLG)], [DLG2, DLG2])

    def test_among_several_windows_the_parent_is_the_last_focused_and_stays(self):
        hypr = FakeHypr(client(OTHER, "Otra", history=2), client(MAIN, "Doc", history=1), dialog(history=0))
        drv = driver_for(hypr, {10: [("Otra", False), ("Doc", False), ("Guardar", True)]})
        self.assertEqual(modals(drv), {DLG: MAIN})
        hypr.items[0]["focusHistoryID"], hypr.items[1]["focusHistoryID"] = 0, 2
        self.assertEqual(modals(drv), {DLG: MAIN})


class RefusedFocusTest(unittest.TestCase):
    """Qt does not call its dialogs modal, but Hyprland refuses to focus the window behind them."""

    def make(self, active=DLG):
        hypr = FakeHypr(client(MAIN, "Doc"), dialog(), client(FOREIGN, "x", pid=11), active=active, shadowed=[MAIN])
        return hypr, driver_for(hypr, {10: [("Doc", False), ("Guardar", False)]})

    def test_a_refused_focus_is_reported_and_remembered(self):
        for active in (DLG, FOREIGN):
            hypr, drv = self.make(active)
            res = drv.focus_window(MAIN)
            self.assertEqual((res.ok, res.code, res.data["dialog"]), (False, "modal_dialog_open", DLG), active)
            self.assertIn(DLG, res.message)
            self.assertEqual(modals(drv), {DLG: MAIN})

    def test_it_is_forgotten_once_the_window_can_be_focused(self):
        hypr, drv = self.make()
        drv.focus_window(MAIN)
        hypr.shadowed.clear()
        self.assertTrue(drv.focus_window(MAIN).ok)
        self.assertEqual(modals(drv), {})

    def test_a_focus_that_fails_for_another_reason_blames_no_window(self):
        hypr = FakeHypr(client(MAIN, "Doc"), client(OTHER, "Otra"), active=OTHER, shadowed=[MAIN])
        drv = driver_for(hypr, {10: [("Doc", False), ("Otra", False)]})
        self.assertTrue(drv.focus_window(MAIN).ok)  # as before: two plain windows, no dialog
        self.assertEqual(modals(drv), {})


class RunnerOnHyprlandTest(unittest.TestCase):
    def run_steps(self, hypr, titles, *steps):
        drv = driver_for(hypr, titles)
        sent = []
        drv.type_text = lambda text, **kw: sent.append(text) or ActionResult(True, "type_text")
        runner = MtpRunner(KesselEngine(drv), sleep_fn=lambda s: None)
        out = runner.run([{"op": "focus", "window": MAIN}, *steps], return_image="never")
        return runner, out, sent

    def test_nothing_is_typed_behind_a_dialog(self):
        cases = ({10: [("Doc", False), ("Guardar", True)]}, ()), ({10: [("Doc", False), ("Guardar", False)]}, [MAIN])
        for titles, shadowed in cases:  # GTK tells; with Qt only the refused focus does
            hypr = FakeHypr(client(MAIN, "Doc"), dialog(), active=DLG, shadowed=shadowed)
            _, out, sent = self.run_steps(hypr, titles, {"op": "type", "text": "x"})
            self.assertEqual((out["error_code"], sent), ("modal_dialog_open", []), out["steps"])
            self.assertIn(DLG, out["steps"][1]["message"])

    def test_a_dialog_on_its_way_is_waited_for_and_nothing_else_is(self):
        for opens in (True, False):
            hypr = FakeHypr(client(MAIN, "Doc"))
            titles = {10: [("Doc", False)]}
            drv, sent, slept = driver_for(hypr, titles), [], []
            drv.type_text = lambda text, **kw: sent.append(text) or ActionResult(True, "type_text")

            def keys(combo, **kw):
                if opens:  # the application has it at once, Hyprland two polls later
                    titles[10] = [("Doc", False), ("Guardar", True)]
                return ActionResult(True, "keys")

            def sleep(s):
                slept.append(s)
                if opens and len(slept) == 2:
                    hypr.items.append(dialog())

            drv.keys = keys
            now = iter(range(100_000))
            runner = MtpRunner(KesselEngine(drv), sleep_fn=sleep, clock_fn=lambda: next(now) * 0.001)
            out = runner.run([{"op": "focus", "window": MAIN}, {"op": "keys", "combo": "ctrl+w"},
                              {"op": "type", "text": "x"}], return_image="never")
            self.assertEqual((out["error_code"], len(slept)), ("modal_dialog_open", 2) if opens else (None, 1))
            self.assertLess(sum(slept), 0.05)

    def test_wait_window_without_a_dialog_still_answers_with_the_bound_window(self):
        runner, out, _ = self.run_steps(FakeHypr(client(MAIN, "Doc")), {10: [("Doc", False)]},
                                        {"op": "type", "text": "x"}, {"op": "wait_window", "app": "demo", "timeout_s": 1})
        self.assertTrue(out["ok"], out["steps"])
        self.assertEqual(runner.ctx.window_id, MAIN)

    def test_focusing_the_window_behind_raises_its_dialog_instead(self):
        hypr = FakeHypr(client(MAIN, "Doc"), dialog(), client(FOREIGN, "x", pid=11), active=FOREIGN, shadowed=[MAIN])
        runner, out, _ = self.run_steps(hypr, {})
        self.assertTrue(out["ok"], out["steps"])
        self.assertIn(DLG, out["steps"][0]["message"])
        self.assertEqual((runner.ctx.window_id, hypr.active), (MAIN, DLG))


@unittest.skipIf(atspi_mod.GLib is None, "needs gi")
class WindowTitlesTest(unittest.TestCase):
    class Bus(atspi_mod.AtspiClient):
        SHOWING, MODAL = 1 << 25, 1 << 16

        def __init__(self, slow=()):
            super().__init__()
            self.slow, self.sent = slow, []

        def _connect(self):
            pass

        def _pid_of(self, bus):
            return {"a": 10, "b": 11}[bus]

        def many(self, calls, ms=3000):
            self.sent += [c[0][0] for c in calls]
            return [None if c[0][0] in self.slow else self.answer(*c) for c in calls]

        def answer(self, o, iface, method, args):
            if o == atspi_mod.ROOT:
                return ([("a", "/root"), ("b", "/root")],)
            if method == "GetChildren":
                return ([(o[0], "/main"), (o[0], "/dlg"), (o[0], "/old")],)
            if method == "GetState":
                return ([{"/main": self.SHOWING, "/dlg": self.SHOWING | self.MODAL}.get(o[1], self.MODAL), 0],)
            return (o[1].strip("/"),)

    def test_showing_windows_of_the_asked_applications(self):
        bus = self.Bus()
        self.assertEqual(bus.window_titles({10}), {10: [("main", False), ("dlg", True)]})
        self.assertNotIn("b", bus.sent)

    def test_an_application_that_does_not_answer_is_left_alone_for_a_while(self):
        bus = self.Bus(slow=("a",))
        self.assertEqual(bus.window_titles({10, 11}), {11: [("main", False), ("dlg", True)]})
        bus.sent.clear()
        bus.window_titles({10, 11})
        self.assertNotIn("a", bus.sent)


if __name__ == "__main__":
    unittest.main()
