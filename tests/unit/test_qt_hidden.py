"""Qt: window coordinates that are the dock's, and SHOWING on what is not on screen (a tabbed dock behind
another one, the list of a combo box)."""

from __future__ import annotations

import unittest

from kessel.core.engine import KesselEngine
from kessel.core.safety import RiskGuard
from kessel.core.types import Rect, Window
from kessel.drivers.linux_common import atspi as atspi_mod
from kessel.drivers.x11_atspi.x11 import map_x11_atspi_rect
from tests.unit.test_gtk4 import Driver, Gtk4, node

BUTTON, COMBO, LIST, ITEM, HEADER, TREE, PANEL, DIALOG = 43, 11, 31, 32, 57, 65, 39, 16
SHOWING, SENSITIVE = 1 << 25, 1 << 24
ON, OFF = SHOWING | SENSITIVE, SENSITIVE
WINDOW = Window("0x1", 7, "demo", "demo", rect=Rect(550, 300, 672, 426, "", (550, 300, 672, 426)), focused=True)


def qt(role, name="", kids=(), *, screen=(560, 310, 20, 20), box=(4, 4, 20, 20), state=ON):
    """``screen``: where it is; ``box``: what Qt calls its window coordinates."""
    return node(role, name, kids, box=box, state=state, screen=screen)


def nodes():
    closed = (-550, -300, 707, 26)
    return {
        "dock": qt(PANEL, kids=["add"]),
        "add": qt(BUTTON, "Add", screen=(960, 340, 30, 29), box=(4, 4, 30, 29)),
        # tabbed behind another dock: Qt parks it outside the window and still says SHOWING
        "parked": qt(PANEL, kids=["new", "col"], screen=(-817, -662, 317, 186)),
        "new": qt(BUTTON, "New", screen=(-813, -638, 30, 29)),
        "col": qt(HEADER, "Sender", screen=(-816, -604, 100, 22)),
        "hidden": qt(TREE, kids=["value"], state=OFF),
        "value": qt(HEADER, "Value", screen=(600, 400, 100, 22)),
        "size": qt(COMBO, "Size", ["sizes"], screen=(917, 606, 281, 26), box=(367, 306, 281, 26)),
        "sizes": qt(LIST, kids=["vga"], screen=(0, 0, 0, 0), state=OFF),
        "vga": qt(ITEM, "VGA", screen=(0, 0, 707, 26), box=closed),
    }


def opened():
    """The same combo box with its list open: a window of its own, taller than the dialog."""
    return {
        "size": qt(COMBO, "Size", ["sizes"], screen=(917, 606, 281, 26)),
        "sizes": qt(LIST, kids=["vga", "wxga", "far"], screen=(918, 557, 279, 442)),
        "vga": qt(ITEM, "VGA", screen=(918, 557, 346, 26)),
        "wxga": qt(ITEM, "WXGA", screen=(918, 973, 346, 26)),
        "far": qt(ITEM, "Far", screen=(918, 1010, 346, 26)),  # scrolled out of the list
    }


class Qt(Gtk4):
    """As Qt: Collection answers, so the tree is not walked and no parent is known."""

    def __init__(self, tree, *top, toolkit=("Qt", "6.12.1")):
        super().__init__(tree, toolkit=toolkit, title="demo")
        self.nodes["/win"] = qt(DIALOG, "demo", top or [k for k in ("dock", "parked", "hidden", "size") if k in tree],
                                screen=(550, 300, 672, 426), box=(0, 0, 672, 426))

    def call(self, o, iface, method, args=None, ms=3000):
        if method != "GetMatches":
            return super().call(o, iface, method, args, ms)
        words, roles = args.unpack()[0][0], args.unpack()[0][4]
        return ([("app", p) for p, n in self.nodes.items()
                 if p != "/win" and roles[n["role"] // 32] >> n["role"] % 32 & 1
                 and (not words[0] or n["state"] & SHOWING)],)

    def _answer(self, o, iface, method, args):
        if method == "Get" and args.unpack()[1] == "Parent":
            return next(((("app", p),) for p, n in self.nodes.items() if o[1][1:] in n["kids"]), None)
        if method == "GetExtents" and o[1] in self.nodes:
            n = self.nodes[o[1]]
            return (n["screen"],) if args.unpack()[0] == 0 else (n["box"],)
        return super()._answer(o, iface, method, args)

    def read(self, **kw):
        return self.inspect_window_mapped(
            WINDOW, map_rect=lambda e, w: map_x11_atspi_rect(e, w, WINDOW, []), **kw)


def rects(snap):
    return {e.label: e.rect and tuple(e.rect.global_rect) for e in snap.elements}


def by_label(snap, label):
    return next(e for e in snap.elements if e.label == label)


@unittest.skipIf(atspi_mod.GLib is None, "needs gi")
class QtPlaceTest(unittest.TestCase):
    def test_a_control_in_a_dock_is_where_it_is_on_screen(self):
        self.assertEqual(rects(Qt(nodes()).read())["Add"], (960, 340, 30, 29))

    def test_only_what_is_on_screen_is_listed(self):
        self.assertEqual(sorted(rects(Qt(nodes()).read())), ["Add", "Size"])

    def test_without_seen_only_everything_is_listed(self):
        self.assertEqual(sorted(rects(Qt(nodes()).read(seen_only=False))),
                         ["Add", "New", "Sender", "Size", "VGA", "Value"])

    def test_without_real_screen_coordinates_the_window_ones_are_kept(self):
        client = Qt(nodes())
        client.screen_coords = False
        self.assertEqual(rects(client.read())["Add"], (554, 304, 30, 29))

    def test_another_toolkit_is_left_alone(self):
        found = rects(Qt(nodes(), toolkit=("other", "1")).read())
        self.assertEqual(found["Add"], (554, 304, 30, 29))
        self.assertIn("VGA", found)


@unittest.skipIf(atspi_mod.GLib is None, "needs gi")
class QtComboTest(unittest.TestCase):
    def press(self, client, snap, label, delivery="foreground"):
        driver = Driver(client)
        engine = KesselEngine(driver, RiskGuard("enforce"))
        engine.snapshots.register(snap)
        res = engine.press(by_label(snap, label).index, snapshot_id=snap.snapshot_id, delivery_mode=delivery)
        return res, driver

    def test_an_item_of_a_closed_combo_box_is_not_pressed(self):
        client = Qt(nodes())
        res, driver = self.press(client, client.read(seen_only=False), "VGA")
        self.assertEqual((res.code, driver.pressed, driver.clicks), ("stale_element", [], []))

    def test_nor_after_the_list_it_was_read_in_closed(self):
        client = Qt(opened())
        snap = client.read()
        client.nodes["/sizes"].update(state=OFF, screen=(0, 0, 0, 0))
        res, driver = self.press(client, snap, "VGA")
        self.assertEqual((res.code, driver.pressed, driver.clicks), ("stale_element", [], []))

    def test_the_open_list_is_listed_past_the_window_and_cut_to_its_own_box(self):
        found = rects(Qt(opened()).read())
        self.assertEqual(found["WXGA"], (918, 973, 279, 26))  # the dialog ends at y 726
        self.assertNotIn("Far", found)

    def test_an_item_of_the_open_list_is_picked_with_the_pointer(self):
        client = Qt(opened())
        res, driver = self.press(client, client.read(), "WXGA")
        self.assertTrue(res.ok, res.message)
        self.assertEqual((driver.clicks, driver.pressed), ([(1057.5, 986)], []))  # its action only highlights

    def test_without_real_screen_coordinates_it_does_not_claim_to_have_picked(self):
        client = Qt(opened())  # Wayland: nowhere to point, and the item's action only highlights it
        client.screen_coords = False
        snap = client.read()
        from kessel.drivers.linux_common.atspi_actions import press_atspi
        res = press_atspi(client, by_label(snap, "WXGA"))
        self.assertEqual((res.ok, res.code), (False, "highlight_only"))

    def test_never_with_the_pointer_in_the_background(self):
        client = Qt(opened())
        res, driver = self.press(client, client.read(), "WXGA", delivery="background")
        self.assertEqual((res.code, driver.clicks, driver.pressed), ("foreground_required", [], []))

    def test_a_destructive_item_still_asks_first(self):
        tree = opened()
        tree["wxga"]["name"] = "Delete all"
        client = Qt(tree)
        res, driver = self.press(client, client.read(), "Delete all")
        self.assertEqual((res.code, driver.clicks, driver.pressed), ("confirmation_required", [], []))

    def test_click_text_may_click_it_outside_the_window(self):
        from tests.unit.test_mtp_runner import OpaqueAppDriver, make_runner
        runner = make_runner(OpaqueAppDriver())
        runner.ctx.origin, runner.ctx.size = (550, 300), (672, 426)
        self.assertEqual(runner._pointer_point(by_label(Qt(opened()).read(), "WXGA")), (1057.5, 986))


if __name__ == "__main__":
    unittest.main()
