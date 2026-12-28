"""Rows and icons that scrolling moved: a name cell inside a boxed cell under the column header, and GtkIconView,
which leaves the scroll out of its items' extents."""

from __future__ import annotations

import unittest

from kessel.core.textmatch import best_hits
from kessel.core.types import Window
from kessel.drivers.linux_common import atspi as atspi_mod

CELL, HEADER, ICON, BUTTON, TABLE, PANE, SCROLL, BAR = 56, 57, 26, 43, 55, 30, 49, 48
SHOWING, HORIZONTAL = 1 << 25, 1 << 14


class Tree(atspi_mod.AtspiClient):
    """``path -> {role, name, box, parent, kids, value, state, index}``; no D-Bus."""

    def __init__(self, nodes):
        super().__init__()
        self.nodes = {"/win": {"role": 23, "box": (0, 0, 600, 400)}, **nodes}

    def _connect(self):
        pass

    def find_window(self, window):
        return ("app", "/win")

    def app_name(self, obj):
        return "demo"

    def _collect(self, obj, app, seen, max_nodes=350, *, max_bulk=200):
        return [("app", p) for p, n in self.nodes.items() if n["role"] in (CELL, HEADER, ICON, BUTTON)]

    def many(self, calls, ms=3000):
        self.timed_out = False
        return [self._answer(*c) for c in calls]

    def _answer(self, o, iface, method, args):
        node = self.nodes.get(o[1])
        if node is None:
            return None
        if method == "Get":
            prop = args.unpack()[1]
            if prop == "Parent":
                return (("app", node["parent"]),) if "parent" in node else None
            if prop == "CurrentValue":
                return (node["value"],) if "value" in node else None
            return (node.get("name", ""),) if prop == "Name" else (0,)
        return {"GetRole": (node["role"],), "GetExtents": (node["box"],) if "box" in node else None,
                "GetState": ([node.get("state", 0) | SHOWING, 0],), "GetIndexInParent": (node.get("index", -1),),
                "GetChildren": ([("app", k) for k in node.get("kids", ())],)}.get(method)

    def rects(self):
        snap = self.inspect_window_mapped(Window("w", 1, "demo", "Demo"))
        return {e.label: e.rect and (e.rect.x, e.rect.y) for e in snap.elements}


def details(*rows):
    """A Thunar-like list: the name cell sits in a nameless cell beside its icon, the size cell does not."""
    nodes = {"/table": {"role": TABLE, "box": (170, 70, 400, 300)},
             "/head": {"role": HEADER, "name": "Nombre", "box": (170, 70, 100, 25), "parent": "/table"}}
    for name, y in rows:
        nodes[f"/{name}/box"] = {"role": CELL, "box": (170, y, 100, 26), "parent": "/table"}
        nodes[f"/{name}/text"] = {"role": CELL, "name": name, "box": (198, y, 72, 26), "parent": f"/{name}/box"}
        nodes[f"/{name}/size"] = {"role": CELL, "name": f"{name} size", "box": (270, y, 80, 26), "parent": "/table"}
    return nodes


def icons(scroll, tops, *, box=(0, 100, 160, 300), first=0, axis=1, bars=True):
    """An icon view whose showing items are at these positions (relative to the view), 100 px high."""
    nodes = {"/pane": {"role": SCROLL, "kids": ["/view", "/h", "/v"] if bars else ["/view"]},
             "/view": {"role": PANE, "box": box, "parent": "/pane"},
             "/h": {"role": BAR, "state": HORIZONTAL, "value": 0.0 if axis else scroll},
             "/v": {"role": BAR, "value": scroll if axis else 0.0}}
    for i, top in enumerate(tops, first):
        x, y = (10, box[1] + top) if axis else (box[0] + top, box[1] + 10)
        nodes[f"/{i}"] = {"role": ICON, "name": f"p{i + 1}", "box": (x, y, 100, 100), "parent": "/view", "index": i}
    return nodes


@unittest.skipIf(atspi_mod.GLib is None, "needs gi")
class BoxedCellTest(unittest.TestCase):
    def test_the_name_of_a_row_under_the_header_is_dropped_as_its_other_cells(self):
        got = Tree(details(("foto_18", 69), ("foto_19", 97))).rects()
        self.assertEqual(sorted(got), ["Nombre", "foto_19", "foto_19 size"])

    def test_a_row_half_under_the_header_stays_while_its_centre_is_clear(self):
        got = Tree(details(("foto_18", 83))).rects()  # centre at 96, the header ends at 95
        self.assertIn("foto_18", got)

    def test_a_row_below_the_table_is_dropped_too(self):
        self.assertEqual(sorted(Tree(details(("foto_40", 360))).rects()), ["Nombre"])


@unittest.skipIf(atspi_mod.GLib is None, "needs gi")
class IconViewScrollTest(unittest.TestCase):
    def test_the_scroll_is_taken_from_the_scroll_bar(self):
        # rows every 120 px from 10; scrolled 260: the third (250..350) is half out, its centre at 40
        got = Tree(icons(260.0, (250, 370, 490), first=2)).rects()
        self.assertEqual(got, {"p3": (10, 90), "p4": (10, 210), "p5": (10, 330)})

    def test_an_icon_whose_centre_is_scrolled_out_is_dropped(self):
        self.assertEqual(sorted(Tree(icons(320.0, (250, 370, 490), first=2)).rects()), ["p4", "p5"])

    def test_unscrolled_and_already_counted_positions_are_kept(self):
        self.assertEqual(Tree(icons(0.0, (10, 130))).rects(), {"p1": (10, 110), "p2": (10, 230)})
        self.assertEqual(Tree(icons(260.0, (-10, 110, 230), first=2)).rects()["p4"], (10, 210))

    def test_a_small_scroll_where_both_readings_fit(self):
        self.assertEqual(Tree(icons(20.0, (10, 130))).rects(), {"p1": (10, 90), "p2": (10, 210)})
        # the first row is gone and the second starts at the edge: these already count the scroll
        self.assertEqual(Tree(icons(95.0, (5, 125), first=1)).rects()["p2"], (10, 105))

    def test_a_view_scrolled_sideways(self):
        got = Tree(icons(200.0, (220, 340), box=(50, 100, 300, 200), axis=0, first=2)).rects()
        self.assertEqual(got, {"p3": (70, 110), "p4": (190, 110)})

    def test_no_rect_where_the_scroll_is_unknown_or_fits_nothing(self):
        nodes = icons(260.0, (250, 370), first=2)
        del nodes["/v"]["value"]
        self.assertEqual(Tree(nodes).rects(), {"p3": None, "p4": None})
        self.assertEqual(Tree(icons(900.0, (250, 370), first=2)).rects(), {"p3": None, "p4": None})

    def test_a_view_without_scroll_bars_is_not_scrolled(self):
        self.assertEqual(Tree(icons(0.0, (10,), bars=False)).rects(), {"p1": (10, 110)})


class OtherNumberTest(unittest.TestCase):
    """The hidden row is not read, and OCR must not offer its neighbour as a misread of it."""

    def test_another_number_is_another_target(self):
        rows = [["foto_19.txt"], ["foto_28.txt"], ["Factura", "2025"]]
        self.assertEqual(best_hits(rows, "foto_18.txt"), [])
        self.assertEqual(best_hits(rows, "Factura 2026"), [])

    def test_misread_letters_and_lookalike_digits_still_match(self):
        for line, query in ((["fofo_18.txt"], "foto_18.txt"), (["foto_l8.txt"], "foto_18.txt"),
                            (["Factvra", "2O26"], "Factura 2026")):
            self.assertEqual(len(best_hits([line], query)), 1, line)


if __name__ == "__main__":
    unittest.main()
