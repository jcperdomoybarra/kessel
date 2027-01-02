"""Reproducible benchmark for reading a huge folder (20 000 rows) in a GTK3 file manager like Thunar.

The fake AT-SPI application models a very large GtkTreeView (a table with boxed name cells), a toolbar
and a small amount of window chrome.  Every D-Bus call costs a realistic amount of wall time and a
``Collection.GetMatches`` over the whole tree costs time proportional to the number of accessible nodes
it walks, as GTK 3 does in the real application.  The test checks the visible rows are read and keeps the
number of D-Bus calls / walked nodes bounded so the optimisation cannot silently regress.
"""

from __future__ import annotations

import time
import unittest

from kessel.core.types import Window
from kessel.drivers.linux_common import atspi as atspi_mod

ROOT_PATH = atspi_mod.ROOT[1]
FRAME, PANEL, PUSH_BUTTON, SCROLL_PANE = 23, 39, 43, 49
TREE_TABLE, TABLE_CELL, COLUMN_HEADER = 66, 56, 57
SHOWING, SENSITIVE = 1 << 25, 1 << 24
STATE = [SHOWING | SENSITIVE, 0]
NULL = ("app", "/org/a11y/atspi/null")

ROWS, COLS, TOP_ROW = 20_000, 3, 5_000
WIN = (0, 0, 800, 600)
TABLE = (0, 80, 800, 500)
HEAD_H, ROW_H = 24, 24
COL_W = TABLE[2] // COLS
VISIBLE_ROWS = (TABLE[3] - HEAD_H) // ROW_H  # 19 full rows; the 20th half-row is still centred inside
# Centres inside the table: row i stands at 104 + i * 24, centre at 116 + i * 24 < 580 -> i <= 19 (20 rows).
VISIBLE = 20
HEADERS = ("Name", "Size", "Date")

# Wall-time model (seconds).  A D-Bus call round trip is ~0.2 ms and walking one accessible node in
# GTK's Collection.GetMatches implementation is ~3 µs (160 000 walked nodes ~ 0.48 s).
CALL_S = 0.0002
NODE_S = 0.000003


def cell(row: int, col: int) -> tuple[str, str]:
    return ("app", f"/c/{row}/{col}")


def renderer(row: int, col: int) -> tuple[str, str]:
    return ("app", f"/r/{row}/{col}")


def header(col: int) -> tuple[str, str]:
    return ("app", f"/h/{col}")


class LargeFolder(atspi_mod.AtspiClient):
    """A 20 000-row GTK3 tree table, scrolled to row 5 000; no real bus."""

    def __init__(self):
        super().__init__()
        self.roundtrips = 0
        self.objects: set[tuple[str, str]] = set()
        self.walked = 0
        self.table_children_read = False

    # -- instrumentation ---------------------------------------------------
    def _spend(self, n_calls: int) -> None:
        self.roundtrips += n_calls
        if n_calls:
            time.sleep(CALL_S * n_calls)

    def _spend_walk(self, nodes: int) -> None:
        self.walked += nodes
        if nodes:
            time.sleep(NODE_S * nodes)

    # -- D-Bus -------------------------------------------------------------
    def _connect(self):
        pass

    def call(self, o, iface, method, args=None, ms=3000):
        self.objects.add(tuple(o))
        self._spend(1)
        if method == "GetMatches":
            return self._matches(args)
        return self._answer(o, iface, method, args)

    def many(self, calls, ms=3000):
        self.timed_out = False
        self.objects.update(tuple(c[0]) for c in calls)
        self._spend(len(calls))
        return [self._answer(o, iface, method, args) for o, iface, method, args in calls]

    def _answer(self, o, iface, method, args):
        if o[1] == ROOT_PATH:
            if method == "Get":
                prop = args.unpack()[1]
                if prop == "ToolkitName":
                    return ("gtk",)
                if prop == "Version":
                    return ("3.24.49",)
                if prop == "Name":
                    return ("thunar",)
                return ("",)
            if method == "GetChildren":
                return ([("app", "/win")],)
            if method == "GetRole":
                return (atspi_mod.ROLE_APPLICATION,)
            if method == "GetState":
                return (STATE,)
            if method == "GetExtents":
                return (WIN,)
            return None
        path = o[1]
        if path == "/win":
            if method == "GetApplication":
                return (("app", ROOT_PATH),)
            if method == "GetRole":
                return (FRAME,)
            if method == "GetState":
                return (STATE,)
            if method == "GetExtents":
                return (WIN,)
            if method == "GetChildren":
                return ([("app", "/toolbar"), ("app", "/scroller")],)
            if method == "Get" and args.unpack()[1] == "ChildCount":
                return (2,)
            if method == "Get" and args.unpack()[1] == "Name":
                return ("files",)
            if method == "Get" and args.unpack()[1] == "Parent":
                return None
            if method == "GetInterfaces":
                return ([],)
            return None
        if path == "/toolbar":
            if method == "GetRole":
                return (PANEL,)
            if method == "GetState":
                return (STATE,)
            if method == "GetExtents":
                return ((0, 0, 800, 40),)
            if method == "GetChildren":
                return ([("app", "/button")],)
            if method == "Get" and args.unpack()[1] == "ChildCount":
                return (1,)
            if method == "Get" and args.unpack()[1] == "Parent":
                return (("app", "/win"),)
            if method == "GetInterfaces":
                return ([],)
            return None
        if path == "/button":
            if method == "GetRole":
                return (PUSH_BUTTON,)
            if method == "GetState":
                return (STATE,)
            if method == "GetExtents":
                return ((10, 6, 80, 28),)
            if method == "GetChildren":
                return ([],)
            if method == "Get" and args.unpack()[1] == "ChildCount":
                return (0,)
            if method == "Get" and args.unpack()[1] == "Parent":
                return (("app", "/toolbar"),)
            if method == "Get" and args.unpack()[1] == "Name":
                return ("Export",)
            if method == "GetInterfaces":
                return ([],)
            return None
        if path == "/scroller":
            if method == "GetRole":
                return (SCROLL_PANE,)
            if method == "GetState":
                return (STATE,)
            if method == "GetExtents":
                return ((0, 40, 800, 560),)
            if method == "GetChildren":
                return ([("app", "/table")],)
            if method == "Get" and args.unpack()[1] == "ChildCount":
                return (1,)
            if method == "Get" and args.unpack()[1] == "Parent":
                return (("app", "/win"),)
            if method == "GetInterfaces":
                return ([],)
            return None
        if path == "/table":
            if method == "GetRole":
                return (TREE_TABLE,)
            if method == "GetState":
                return (STATE,)
            if method == "GetExtents":
                return (TABLE,)
            if method == "GetChildren":
                self.table_children_read = True
                raise AssertionError("listed the 20 000 children of the table")
            if method == "GetInterfaces":
                return ([atspi_mod.A + "Table"],)
            if method == "Get":
                prop = args.unpack()[1]
                if prop == "ChildCount":
                    return (ROWS * (COLS + 1) + COLS,)
                if prop == "Parent":
                    return (("app", "/scroller"),)
                if prop in ("NRows", "NColumns"):
                    return (ROWS if prop == "NRows" else COLS,)
                if prop == "Name":
                    return ("",)
                return None
            if method == "GetAccessibleAtPoint":
                return self._at_point(*args.unpack()[:2])
            if method == "GetAccessibleAt":
                r, c = args.unpack()
                if 0 <= r < ROWS and 0 <= c < COLS:
                    return (cell(r, c),)
                return (NULL,)
            if method == "GetColumnHeader":
                (c,) = args.unpack()
                return (header(c),) if 0 <= c < COLS else (NULL,)
            return None
        if path.startswith("/h/"):
            c = int(path.rsplit("/", 1)[1])
            if method == "GetRole":
                return (COLUMN_HEADER,)
            if method == "GetState":
                return (STATE,)
            if method == "GetExtents":
                return ((c * COL_W, TABLE[1], COL_W, HEAD_H),)
            if method == "GetChildren":
                return ([],)
            if method == "GetInterfaces":
                return ([],)
            if method == "Get":
                prop = args.unpack()[1]
                if prop == "Name":
                    return (HEADERS[c],)
                if prop == "Parent":
                    return (("app", "/table"),)
                if prop == "ChildCount":
                    return (0,)
                return None
            return None
        parts = path.strip("/").split("/")
        if parts[0] in ("c", "r") and len(parts) == 3:
            kind, row, col = parts[0], int(parts[1]), int(parts[2])
            box = self._cell_box(row, col)
            if method == "GetRole":
                return (TABLE_CELL,)
            if method == "GetState":
                return (STATE,)
            if method == "GetExtents":
                return (box,)
            if method == "GetInterfaces":
                return ([],)
            if method == "GetChildren":
                if kind == "c" and col == 0:
                    return ([renderer(row, col)],)
                return ([],)
            if method == "Get":
                prop = args.unpack()[1]
                if prop == "Name":
                    if kind == "r":
                        return (f"file_{row}.txt",)
                    if kind == "c" and col == 0:
                        return ("",)
                    return (f"{row} KB" if col == 1 else f"date {row}",)
                if prop == "Parent":
                    return (("app", "/table") if kind == "c" and col != 0 else cell(row, col),)
                if prop == "ChildCount":
                    return (1 if kind == "c" and col == 0 else 0,)
                if prop == "Position" and kind == "c":
                    return ((row, col),)
                if prop == "Description":
                    return ("",)
                return None
            return None
        return None

    def _cell_box(self, row: int, col: int):
        y = TABLE[1] + HEAD_H + (row - TOP_ROW) * ROW_H
        return (col * COL_W, y, COL_W, ROW_H)

    def _at_point(self, x, y):
        tx, ty, tw, th = TABLE
        if not (tx <= x < tx + tw and ty + HEAD_H <= y < ty + th):
            return (NULL,)
        row = TOP_ROW + (y - (ty + HEAD_H)) // ROW_H
        col = min(COLS - 1, max(0, (x - tx) // COL_W))
        if row >= ROWS:
            return (NULL,)
        return (cell(row, col),)

    def _matches(self, args):
        rule, _, count, _ = args.unpack()
        roles = {32 * i + b for i, word in enumerate(rule[4]) for b in range(32) if word >> b & 1}
        limit = int(count)
        matches: list = []
        visited = 0

        def visit(path, role):
            nonlocal visited
            visited += 1
            if role in roles:
                matches.append(("app", path))
                return bool(limit and len(matches) >= limit)
            return False

        stop = False
        for path, role in (("/win", FRAME), ("/toolbar", PANEL), ("/button", PUSH_BUTTON),
                           ("/scroller", SCROLL_PANE), ("/table", TREE_TABLE)):
            if visit(path, role):
                stop = True
                break
        if not stop:
            for c in range(COLS):
                if visit(f"/h/{c}", COLUMN_HEADER):
                    stop = True
                    break
        if not stop:
            for row in range(ROWS):
                for col in range(COLS):
                    if visit(f"/c/{row}/{col}", TABLE_CELL):
                        stop = True
                        break
                    if col == 0 and visit(f"/r/{row}/{col}", TABLE_CELL):
                        stop = True
                        break
                if stop:
                    break
        self._spend_walk(visited)
        return (matches,)


ICON, LAYERED_PANE = 26, 30
ICONS_PER_ROW, ICON_PITCH, ICON_W, ICON_H = 6, 130, 100, 100
ICON_TOP_ROW = 5_000
VIEW = (0, 80, 800, 500)
VIEW_ROWS = 4
VIEW_COLS = 6


class LargeIconFolder(LargeFolder):
    """The same file manager in GtkIconView (layered pane) mode with 20 000 icons."""

    def _answer(self, o, iface, method, args):
        path = o[1]
        if path == "/scroller":
            if method == "GetChildren":
                return ([("app", "/view")],)
            if method == "Get" and args.unpack()[1] == "ChildCount":
                return (1,)
            if method == "Get" and args.unpack()[1] == "Parent":
                return (("app", "/win"),)
            if method == "GetInterfaces":
                return ([],)
            if method == "Get":
                return None
            return super()._answer(o, iface, method, args)
        if path == "/view":
            if method == "GetRole":
                return (LAYERED_PANE,)
            if method == "GetState":
                return (STATE,)
            if method == "GetExtents":
                return (VIEW,)
            if method == "GetChildren":
                self.table_children_read = True
                raise AssertionError("listed the 20 000 icons of the icon view")
            if method == "GetInterfaces":
                return ([],)
            if method == "Get":
                prop = args.unpack()[1]
                if prop == "ChildCount":
                    return (ICON_TOP_ROW * ICONS_PER_ROW + VIEW_ROWS * ICONS_PER_ROW,)
                if prop == "Parent":
                    return (("app", "/scroller"),)
                if prop == "Name":
                    return ("",)
                return None
            if method == "GetAccessibleAtPoint":
                arg = args.unpack()
                return self._icon_at(arg[0], arg[1])
            return None
        if path.startswith("/i/"):
            idx = int(path.rsplit("/", 1)[1])
            row, col = divmod(idx, ICONS_PER_ROW)
            if method == "GetRole":
                return (ICON,)
            if method == "GetState":
                return (STATE,)
            if method == "GetExtents":
                return ((col * ICON_PITCH, VIEW[1] + (row - ICON_TOP_ROW) * ICON_PITCH, ICON_W, ICON_H),)
            if method == "GetChildren":
                return ([],)
            if method == "GetInterfaces":
                return ([],)
            if method == "Get":
                prop = args.unpack()[1]
                if prop == "Name":
                    return (f"file_{idx}.txt",)
                if prop == "Parent":
                    return (("app", "/view"),)
                if prop == "ChildCount":
                    return (0,)
                return None
            return None
        return super()._answer(o, iface, method, args)

    def _icon_at(self, x, y):
        if not (VIEW[0] <= x < VIEW[0] + VIEW[2] and VIEW[1] <= y < VIEW[1] + VIEW[3]):
            return (NULL,)
        col = (x - VIEW[0]) // ICON_PITCH
        row = ICON_TOP_ROW + (y - VIEW[1]) // ICON_PITCH
        if col >= ICONS_PER_ROW or row - ICON_TOP_ROW >= VIEW_ROWS:
            return (NULL,)
        return (("app", f"/i/{row * ICONS_PER_ROW + col}"),)


@unittest.skipIf(atspi_mod.GLib is None, "needs gi")
class LargeFolderTreeTest(unittest.TestCase):
    def read(self):
        client = LargeFolder()
        window = Window("atspi:app:/win", 1, "thunar", "files")
        t0 = time.perf_counter()
        snap = client.inspect_window_mapped(window)
        elapsed = time.perf_counter() - t0
        return client, snap, elapsed

    def test_visible_rows_are_read_and_the_rest_is_not(self):
        client, snap, elapsed = self.read()
        labels = [e.label for e in snap.elements]
        expected = ["Export", *HEADERS]
        for i in range(VISIBLE):
            row = TOP_ROW + i
            expected += [f"file_{row}.txt", f"{row} KB", f"date {row}"]
        self.assertCountEqual(labels, expected)
        self.assertFalse(client.table_children_read)
        self.assertTrue(snap.truncated)
        # No excess row of the 20 000-row table was even asked its name.
        names = [o for o in client.objects if o[1].startswith(("/c/", "/r/"))]
        self.assertLessEqual(len(names), VISIBLE * (COLS + 1) + 10)
        self.assertLess(client.roundtrips, 600, client.roundtrips)
        self.assertLess(client.walked, 10_000, client.walked)
        self.assertLess(elapsed, 0.35, f"{elapsed:.3f}s")
        print(f"\nlarge folder: roundtrips={client.roundtrips} objects={len(client.objects)} "
              f"walked={client.walked} elapsed={elapsed:.3f}s")
        self.assertNotIn("did not answer", snap.note)

    def test_huge_icon_view_has_its_visible_icons_sampled(self):
        client = LargeIconFolder()
        t0 = time.perf_counter()
        snap = client.inspect_window_mapped(Window("atspi:app:/win", 1, "thunar", "files"))
        elapsed = time.perf_counter() - t0
        labels = [e.label for e in snap.elements]
        expected = ["Export"] + [
            f"file_{(ICON_TOP_ROW + r) * ICONS_PER_ROW + c}.txt"
            for r in range(VIEW_ROWS) for c in range(VIEW_COLS)
        ]
        self.assertCountEqual(labels, expected)
        self.assertFalse(client.table_children_read)
        self.assertTrue(snap.truncated)
        self.assertLess(client.roundtrips, 500, client.roundtrips)
        self.assertLess(elapsed, 0.35, f"{elapsed:.3f}s")


if __name__ == "__main__":
    unittest.main()
