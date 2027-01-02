"""LibreOffice Calc cells through safe viewport hit-testing: populated cells are read, blank grid
cells are filtered out, and a Calc sheet is never asked for its children or Collection matches."""

from __future__ import annotations

import unittest

from kessel.core.types import Window
from kessel.drivers.linux_common import atspi as atspi_mod

FRAME, CHOOSER, SHEETS, DOC, PARA, TABLE, CELL, HEADER, BUTTON = 23, 19, 92, 94, 73, 55, 56, 57, 43
SHOWING = 1 << 25
NULL = ("app", "/org/a11y/atspi/null")
WIN = (0, 0, 1000, 800)
SHEET_BOX = (20, 100, 400, 150)
ROWS, COLS, CW, CH = 6, 4, 100, 25


class FakeOffice(atspi_mod.AtspiClient):
    """A tree of ``(role, name, box, *children, {options})`` specs. A table with ``grid`` exposes its
    cells by hit testing/GetAccessibleAt; ``no_children`` makes GetChildren on it a failure."""

    def __init__(self, *tree, app="soffice"):
        super().__init__()
        self.app, self.nodes, self.asked, self.calls = app, {}, [], []
        self._add("/win", tree, None)

    def _add(self, path, spec, parent):
        role, name, box, *rest = spec
        opts = next((r for r in rest if isinstance(r, dict)), {})
        kids = [r for r in rest if not isinstance(r, dict)]
        node = {"role": role, "name": name, "box": box, "parent": parent, "text": "",
                "state": SHOWING, "kids": [], **opts}
        self.nodes[path] = node
        for i, kid in enumerate(kids):
            child = f"{path}/{i}"
            node["kids"].append(child)
            self._add(child, kid, path)
        if "grid" in node:
            rows, cols, cw, ch = node["grid"]
            values = node.get("values", {})
            x0, y0 = box[0], box[1]
            for r in range(rows):
                for c in range(cols):
                    cp = f"{path}/c/{r}/{c}"
                    value = values.get((r, c), {})
                    cell = {"role": CELL, "name": value.get("name", ""),
                            "box": (x0 + c * cw, y0 + r * ch, cw, ch), "parent": path,
                            "text": value.get("text", ""), "state": SHOWING, "kids": [],
                            "row": r, "col": c}
                    if "value" in value:
                        cell["value"] = value["value"]
                    self.nodes[cp] = cell
                    node["kids"].append(cp)

    def _connect(self):
        pass

    def find_window(self, window):
        return ("app", "/win")

    def app_name(self, obj):
        return self.app

    def call(self, o, iface, method, args=None, ms=3000):
        node = self.nodes.get(o[1], {})
        self.calls.append((method, node.get("role"), o[1]))
        if method == "GetMatches" and node.get("role") == TABLE:
            raise AssertionError("asked a sheet for Collection.GetMatches")
        return self._answer(o, iface, method, args)

    def many(self, calls, ms=3000):
        self.timed_out = False
        self.calls.extend((method, self.nodes.get(o[1], {}).get("role"), o[1])
                          for o, _, method, _ in calls)
        return [self._answer(*c) for c in calls]

    def _answer(self, o, iface, method, args):
        node = self.nodes.get(o[1])
        if node is None:
            return None
        self.asked.append((method, node["role"], o[1]))
        arg = args.unpack() if args is not None else ()
        if method == "GetChildren":
            if node.get("no_children"):
                raise AssertionError("asked a Calc sheet for its children")
            return ([("app", k) for k in node["kids"]],)
        if method == "GetMatches":
            if node["role"] == TABLE and node.get("no_children"):
                raise AssertionError("asked a Calc sheet for Collection.GetMatches")
            return ([],)
        if method == "GetInterfaces":
            return ([atspi_mod.A + "Table"] if node["role"] == TABLE else [],)
        if method == "GetRole":
            return (node["role"],)
        if method == "GetState":
            return ([node["state"], 0],)
        if method == "GetExtents":
            return (node["box"],)
        if method == "GetAccessibleAtPoint":
            if node["role"] == TABLE and "grid" in node:
                rows, cols, cw, ch = node["grid"]
                x0, y0 = node["box"][0], node["box"][1]
                x, y = arg[0], arg[1]
                if x0 <= x < x0 + cols * cw and y0 <= y < y0 + rows * ch:
                    return (("app", f"{o[1]}/c/{(y - y0) // ch}/{(x - x0) // cw}"),)
                return (NULL,)
            if node["role"] == TABLE:
                for k in node["kids"]:
                    kid = self.nodes[k]
                    if kid["role"] == CELL:
                        x, y, w, h = kid["box"]
                        if x <= arg[0] < x + w and y <= arg[1] < y + h:
                            return (("app", k),)
            return (NULL,)
        if method == "GetAccessibleAt":
            if node["role"] == TABLE:
                if "grid" in node:
                    rows, cols = node["grid"][:2]
                    r, c = arg[0], arg[1]
                    if 0 <= r < rows and 0 <= c < cols:
                        return (("app", f"{o[1]}/c/{r}/{c}"),)
                    return (NULL,)
                cells = [k for k in node["kids"] if self.nodes[k]["role"] == CELL]
                if 0 <= arg[0] < len(cells):
                    return (("app", cells[arg[0]]),)
            return (NULL,)
        if method == "GetColumnHeader":
            if node["role"] == TABLE:
                for k in node["kids"]:
                    if self.nodes[k]["role"] == HEADER:
                        return (("app", k),)
            return (NULL,)
        if method == "GetText":
            return (node["text"][arg[0]:arg[0] + arg[1]],)
        if method == "Get":
            prop = arg[1]
            parent = node["parent"]
            if prop == "Name":
                return (node["name"],)
            if prop == "Parent":
                return (("app", parent),) if parent else None
            if prop == "ChildCount":
                return (node.get("count", len(node["kids"])),)
            if prop == "Position":
                if "row" in node:
                    return ((node["row"], node["col"]),)
                if node["role"] == CELL and parent:
                    cells = [k for k in self.nodes[parent]["kids"] if self.nodes[k]["role"] == CELL]
                    if o[1] in cells:
                        return ((cells.index(o[1]), 0),)
                return None
            if prop == "NRows":
                if "grid" in node:
                    return (node["grid"][0],)
                if node["role"] == TABLE:
                    return (sum(self.nodes[k]["role"] == CELL for k in node["kids"]),)
                return None
            if prop == "NColumns":
                if "grid" in node:
                    return (node["grid"][1],)
                if node["role"] == TABLE:
                    return (1,)
                return None
            if prop == "CharacterCount":
                return (len(node["text"]),)
            if prop == "CurrentValue":
                return (node["value"],) if "value" in node else None
            if prop == "Description":
                return ("",)
            return None
        return None


def calc_sheet(values=None):
    opts = {"count": 1 << 30, "no_children": True, "grid": (ROWS, COLS, CW, CH),
            "rows": ROWS, "cols": COLS}
    if values is not None:
        opts["values"] = values
    return (TABLE, "Hoja1", SHEET_BOX, opts)


def calc_client(values=None):
    return FakeOffice(
        FRAME, "Calc", WIN,
        (SHEETS, "Demo", WIN, calc_sheet(values)),
        (BUTTON, "Suma", (5, 50, 60, 30)),
    )


def labels(client):
    return [(e.role, e.label or e.value) for e in
            client.inspect_window_mapped(Window("w", 1, "soffice", "Calc")).elements]


@unittest.skipIf(atspi_mod.GLib is None, "needs gi")
class CalcCellsTest(unittest.TestCase):
    def test_visible_populated_cells_are_read_and_blank_cells_are_filtered_out(self):
        values = {
            (0, 0): {"name": "Ventas"},
            (0, 1): {"text": "42"},
            (0, 2): {"value": 7},
            (3, 3): {"name": "Total"},
        }
        client = calc_client(values)
        got = labels(client)
        self.assertEqual(got, [("button", "Suma"), ("table cell", "Ventas"),
                               ("table cell", "42"), ("table cell", "7"),
                               ("table cell", "Total")])
        table_methods = {m for m, role, _ in client.asked if role == TABLE}
        self.assertIn("GetAccessibleAtPoint", table_methods)
        self.assertNotIn("GetChildren", table_methods)
        self.assertNotIn("GetMatches", table_methods)
        self.assertFalse(any(m == "GetMatches" for m, role, _ in client.calls if role == TABLE))

    def test_blank_grid_cells_do_not_flood_the_result(self):
        # Real LibreOffice Calc gives every cell its coordinate ("A1", "D1") as accessible Name
        # even when blank; only cells with Text or Value are populated.
        values = {
            (0, 0): {"name": "A1", "text": "Producto"},
            (0, 3): {"name": "D1"},  # bare coordinate, empty text -> must be filtered out
            (ROWS - 1, COLS - 1): {"name": "H12", "text": "31.40"},
        }
        client = calc_client(values)
        got = labels(client)
        self.assertEqual(got, [
            ("button", "Suma"),
            ("table cell", "A1: Producto"),
            ("table cell", "H12: 31.40"),
        ])
        self.assertFalse(any(e.label in ("", "D1") for e in client.inspect_window_mapped(
            Window("w", 1, "soffice", "Calc")).elements))

    def test_an_expired_deadline_is_honoured(self):
        client = calc_client({(0, 0): {"name": "Ventas"}})
        sheet = next(("app", p) for p, n in client.nodes.items() if n["role"] == TABLE)
        seen = client._cells_in_view(("app", "/win"), [sheet], 200, 0.0, content_only=True)
        self.assertEqual(seen, {})
        self.assertFalse(any(m == "GetAccessibleAtPoint" for m, _, _ in client.calls))


@unittest.skipIf(atspi_mod.GLib is None, "needs gi")
class CalcKeepsOtherLibreOfficeReadsTest(unittest.TestCase):
    def para(self, text, y=100, role=PARA):
        return (role, "", (10, y, 500, 20), {"text": text})

    def test_writer_document_paragraphs_are_still_values(self):
        doc = (DOC, "Doc", WIN, self.para("Informe"),
               (TABLE, "Tabla1", WIN,
                (CELL, "A1", (10, 130, 80, 20), self.para("Celda uno", y=130))))
        client = FakeOffice(FRAME, "Writer", WIN, doc)
        snap = client.inspect_window_mapped(Window("w", 1, "soffice", "Writer"))
        self.assertEqual([(e.role, e.label, e.value) for e in snap.elements],
                         [("paragraph", "", "Informe"), ("paragraph", "", "Celda uno")])
        table_methods = {m for m, role, _ in client.asked if role == TABLE}
        self.assertNotIn("GetAccessibleAtPoint", table_methods)

    def test_file_dialog_table_cells_are_still_read(self):
        files = lambda root: FakeOffice(
            root, "Abrir", WIN, (BUTTON, "Cancelar", (900, 760, 90, 30)),
            (TABLE, "Archivos", (100, 100, 600, 300), (HEADER, "Nombre", (100, 100, 600, 25)),
             (CELL, "docs", (100, 125, 600, 25)),
             (CELL, "informe.odt", (100, 150, 600, 25))))
        self.assertEqual(
            labels(files(CHOOSER)),
            [("button", "Cancelar"), ("column header", "Nombre"),
             ("table cell", "docs"), ("table cell", "informe.odt")])
        self.assertEqual(labels(files(FRAME)), [("button", "Cancelar")])


if __name__ == "__main__":
    unittest.main()
