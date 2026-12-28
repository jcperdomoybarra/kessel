"""A table scrolled far down: the capped cell query answers with the first rows, never the visible ones.
And a table so big that the controls query times out: the app is walked carefully from then on."""

from __future__ import annotations

import unittest

from kessel.core.types import Window
from kessel.drivers.linux_common import atspi as atspi_mod

TABLE_CELL, PUSH_BUTTON = 56, 43
ROWS, COLS, TOP_ROW = 50_000, 3, 25_000
ROW_H, HEAD_H, COL_W = 20, 20, 100
WIN, TABLE = (0, 0, 600, 300), (0, 40, 500, 240)  # the last 200 px of the table hold no column
NULL = ("app", "/org/a11y/atspi/null")


def cell(row, col, kind="c"):
    return ("app", f"/{kind}/{row}/{col}")


class FakeTable(atspi_mod.AtspiClient):
    """A GTK3-like table of 50 000 rows showing from row 25 000 on; no D-Bus. With ``boxed`` every cell
    of column 0 is a nameless box holding its renderer, as in a column with an icon and a text."""

    def __init__(self, *, boxed=False, top_row=TOP_ROW, hit_test=True):
        super().__init__()
        self.boxed, self.top_row, self.hit_test = boxed, top_row, hit_test

    def _connect(self):
        pass

    def find_window(self, window):
        return ("app", "/win")

    def app_name(self, obj):
        return "demo"

    def call(self, o, iface, method, args=None, ms=3000):
        rule, _, count, _ = args.unpack()
        if not count:  # the controls
            return ([("app", "/button")],)
        first = []
        for row in range(ROWS):
            for col in range(COLS):
                first.append(cell(row, col))
                if self.boxed and col == 0:
                    first.append(cell(row, col, "r"))
                if len(first) >= count:
                    return (first[:count],)

    def many(self, calls, ms=3000):
        self.timed_out = False
        return [self._answer(*c) for c in calls]

    def _box(self, row, col):
        return (col * COL_W, TABLE[1] + HEAD_H + (row - self.top_row) * ROW_H, COL_W, ROW_H)

    def _answer(self, o, iface, method, args):
        if o[1] == atspi_mod.ROOT[1]:  # the application itself: one window, no popups beside it
            return ([("app", "/win")],)
        kind, *pos = o[1].strip("/").split("/")
        row, col = (int(pos[0]), int(pos[1])) if pos else (0, 0)
        arg = args.unpack() if args is not None else ()
        if kind == "win":
            return (WIN,)
        if method == "GetInterfaces":
            return (["org.a11y.atspi.Table"] if kind == "table" else [],)
        if method == "GetRole":
            return (PUSH_BUTTON if kind == "button" else TABLE_CELL,)
        if method == "GetState":
            return ([1 << 25 | 1 << 24, 0],)  # showing, sensitive
        if method == "GetExtents":
            return ({"button": (10, 5, 80, 25), "table": TABLE}.get(kind) or self._box(row, col),)
        if method == "GetAccessibleAtPoint":
            x, y = arg[0], arg[1] - TABLE[1] - HEAD_H
            hit = self.hit_test and 0 <= x < COLS * COL_W and 0 <= y < TABLE[3] - HEAD_H
            return (cell(self.top_row + y // ROW_H, x // COL_W) if hit else NULL,)
        if method == "GetAccessibleAt":
            return (cell(*arg),)
        if method == "GetChildren":
            return ([cell(row, col, "r")] if self.boxed and kind == "c" and col == 0 else [],)
        prop = arg[1]
        if prop == "Parent":
            return (cell(row, col) if kind == "r" else ("app", "/table"),)
        if prop == "Name":
            if kind == "button":
                return ("Export",)
            return ("" if self.boxed and kind == "c" and col == 0 else f"row {row} col {col}",)
        if prop == "Position":
            return ((row, col),)
        return None


@unittest.skipIf(atspi_mod.GLib is None, "needs gi")
class ScrolledTableTest(unittest.TestCase):
    def labels(self, **kw):
        snap = FakeTable(**kw).inspect_window_mapped(Window("w", 1, "demo", "Demo"))
        return snap, [e.label for e in snap.elements]

    def on_screen(self, top):
        return [f"row {r} col {c}" for r in range(top, top + 11) for c in range(COLS)]

    def test_the_rows_on_screen_are_read(self):
        snap, labels = self.labels()
        self.assertEqual(labels, ["Export", *self.on_screen(TOP_ROW)])
        self.assertTrue(snap.truncated)  # there are far more rows than these

    def test_a_table_at_the_top_reads_the_same_rows_as_before(self):
        self.assertEqual(self.labels(top_row=0)[1], ["Export", *self.on_screen(0)])

    def test_renderers_inside_a_boxed_cell_are_read(self):
        self.assertEqual(self.labels(boxed=True)[1], ["Export", *self.on_screen(TOP_ROW)])

    def test_a_table_that_cannot_be_hit_tested_keeps_the_first_answer(self):
        self.assertEqual(self.labels(top_row=0, hit_test=False)[1], ["Export", *self.on_screen(0)])


SHOWING = 1 << 25
TREE_TABLE, COLUMN_HEADER, FRAME = 66, 57, 23
SIDE, SIDE_ROWS = (500, 40, 100, 240), 8  # a small list beside the big tree


class SlowTree(FakeTable):
    """The same window, where the controls query times out (the app is building 150 000 cells) and a small
    list sits beside the big tree table. Listing the children of either table is a failure."""

    def __init__(self, *, app="demo", big=True, headers=True, **kw):
        super().__init__(**kw)
        self.name, self.big, self.headers, self.asked_tables = app, big, headers, []

    def app_name(self, obj):
        return self.name

    def call(self, o, iface, method, args=None, ms=3000):
        raise atspi_mod.GLib.Error.new_literal(
            atspi_mod.Gio.io_error_quark(), "Timeout was reached", atspi_mod.Gio.IOErrorEnum.TIMED_OUT)

    def _answer(self, o, iface, method, args):
        kind = o[1].strip("/").split("/")[0]
        arg = args.unpack() if args is not None else ()
        prop = arg[1] if iface == "org.freedesktop.DBus.Properties" else None
        tables = [("app", "/table")] * self.big + [("app", "/side")]
        if o[1] == atspi_mod.ROOT[1]:
            return ([("app", "/win")],)
        if method == "GetChildren" and kind == "win":
            return ([("app", "/button"), *tables],)
        if method == "GetChildren" and kind in ("table", "side"):
            raise AssertionError("asked a table for its children")
        if prop == "ChildCount":
            return ({"win": 1 + len(tables), "table": ROWS * COLS + COLS, "side": SIDE_ROWS + 1}.get(kind, 0),)
        if method == "GetState":
            return ([SHOWING if self.headers or kind != "h" else 0, 0],)
        if method == "GetRole" and kind != "c":
            return ({"win": FRAME, "table": TREE_TABLE, "side": atspi_mod.ROLE_TABLE, "h": COLUMN_HEADER,
                     "s": TABLE_CELL, "button": PUSH_BUTTON}[kind],)
        if kind in ("table", "side", "s"):
            self.asked_tables.append(method)
        if method == "GetInterfaces":
            return (["org.a11y.atspi.Table"] if kind in ("table", "side") else [],)
        if prop in ("NRows", "NColumns"):
            big = (ROWS, COLS) if kind == "table" else (SIDE_ROWS, 1)
            return (big[prop == "NColumns"],)
        if method == "GetColumnHeader":
            return (("app", f"/h/{arg[0]}/{int(kind == 'side')}"),)
        if kind == "h":
            col, side = (int(p) for p in o[1].split("/")[2:])
            if method == "GetExtents":
                return ((SIDE[0] if side else col * COL_W, TABLE[1], COL_W, HEAD_H),)
            if prop == "Parent":
                return (("app", "/side" if side else "/table"),)
            return ("Side" if side else f"Col {col}",)
        if prop == "Name" and kind in ("table", "side", "win"):
            return ("",)
        if kind in ("side", "s"):
            y = SIDE[1] + HEAD_H
            if method == "GetExtents":
                return (SIDE if kind == "side" else (SIDE[0], y + int(o[1].split("/")[2]) * ROW_H, COL_W, ROW_H),)
            if method == "GetAccessibleAtPoint":
                row = (arg[1] - y) // ROW_H
                return (("app", f"/s/{row}/0") if 0 <= row < SIDE_ROWS else NULL,)
            if method == "GetAccessibleAt":
                return (("app", f"/s/{arg[0]}/0"),)
            if method == "GetChildren":
                return ([],)
            if prop == "Parent":
                return (("app", "/side"),)
            row = int(o[1].split("/")[2])
            return ((row, 0),) if prop == "Position" else (f"side {row}",)
        return super()._answer(o, iface, method, args)


@unittest.skipIf(atspi_mod.GLib is None, "needs gi")
class TimedOutTableTest(unittest.TestCase):
    side = ["Side", *(f"side {r}" for r in range(SIDE_ROWS))]

    def read_twice(self, client):
        window = Window("w", 1, "demo", "Demo")
        first = client.inspect_window_mapped(window)
        self.assertIn("did not answer", first.note)
        second = client.inspect_window_mapped(window)
        return second, [e.label for e in second.elements]

    def test_the_next_read_has_the_rows_on_screen_of_every_table(self):
        snap, labels = self.read_twice(SlowTree())
        rows = [f"row {r} col {c}" for r in range(TOP_ROW, TOP_ROW + 11) for c in range(COLS)]
        self.assertCountEqual(labels, ["Export", "Col 0", "Col 1", "Col 2", *rows, *self.side])
        self.assertTrue(snap.truncated)

    def test_hidden_column_headers_are_not_read(self):
        labels = self.read_twice(SlowTree(headers=False))[1]
        self.assertNotIn("Col 0", labels)
        self.assertNotIn("Side", labels)
        self.assertIn(f"row {TOP_ROW} col 0", labels)

    def test_a_table_read_whole_is_not_truncated(self):
        snap, labels = self.read_twice(SlowTree(big=False))
        self.assertCountEqual(labels, ["Export", *self.side])
        self.assertFalse(snap.truncated)

    def test_libreoffice_sheets_are_still_left_alone(self):
        client = SlowTree(app="soffice")
        window = Window("w", 1, "soffice", "Demo")
        self.assertEqual([e.label for e in client.inspect_window_mapped(window).elements], ["Export"])
        for method in ("GetInterfaces", "GetAccessibleAtPoint", "GetAccessibleAt", "GetColumnHeader"):
            self.assertNotIn(method, client.asked_tables)


if __name__ == "__main__":
    unittest.main()
