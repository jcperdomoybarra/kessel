"""LibreOffice through AT-SPI: closed menus and a second menu bar that are not on screen, the text of the
document, the files of its own dialogs, and a Calc sheet that must never be asked for its children."""

from __future__ import annotations

import unittest

from kessel.core.types import Window
from kessel.drivers.linux_common import atspi as atspi_mod

FRAME, CHOOSER, BAR, MENU, ITEM, BUTTON, ENTRY, PANEL = 23, 19, 34, 33, 35, 43, 79, 39
DOC, SHEETS, PARA, HEADING, TABLE, CELL, HEADER = 94, 92, 73, 83, 55, 56, 57
SHOWING, SELECTED = 1 << 25, 1 << 23
NO = -(1 << 31)
NULL = ("app", "/org/a11y/atspi/null")


class Office(atspi_mod.AtspiClient):
    """A tree of ``(role, name, box, *children, {options})``; options: text, state, count, table."""

    def __init__(self, *tree, app="soffice"):
        super().__init__()
        self.app, self.nodes, self.asked = app, {}, []
        self._add("/win", tree, None)

    def _add(self, path, spec, parent):
        role, name, box, *rest = spec
        opts = next((r for r in rest if isinstance(r, dict)), {})
        kids = [r for r in rest if not isinstance(r, dict)]
        self.nodes[path] = {"role": role, "name": name, "box": box, "parent": parent, "text": "", "state": SHOWING,
                            "kids": [f"{path}/{i}" for i in range(len(kids))], **opts}
        for i, kid in enumerate(kids):
            self._add(f"{path}/{i}", kid, path)

    def _connect(self):
        pass

    def find_window(self, window):
        return ("app", "/win")

    def app_name(self, obj):
        return self.app

    def many(self, calls, ms=3000):
        self.timed_out = False
        return [self._answer(*c) for c in calls]

    def _answer(self, o, iface, method, args):
        node = self.nodes.get(o[1])
        if node is None:
            return None
        self.asked.append((method, node["role"]))
        arg = args.unpack() if args is not None else ()
        if method == "GetChildren":
            if "count" in node:
                raise AssertionError("asked a sheet for its children")
            return ([("app", k) for k in node["kids"]],)
        if method == "GetInterfaces":
            return ([atspi_mod.A + "Table"] if node["role"] == TABLE else [],)
        cells = [k for k in node["kids"] if self.nodes[k]["role"] == CELL]
        if method == "GetAccessibleAtPoint":
            for i, k in enumerate(cells):
                x, y, w, h = self.nodes[k]["box"]
                if x <= arg[0] < x + w and y <= arg[1] < y + h:
                    return (("app", k),)
            return (NULL,)
        if method == "GetAccessibleAt":
            return (("app", cells[arg[0]]),)
        if method == "GetColumnHeader":
            return (("app", node["kids"][0]),)
        if method == "GetText":
            return (node["text"][:arg[1]],)
        if method != "Get":
            return {"GetRole": (node["role"],), "GetState": ([node["state"], 0],),
                    "GetExtents": (node["box"],)}.get(method)
        siblings = self.nodes[node["parent"]]["kids"] if node["parent"] else []
        return {"Name": (node["name"],), "ChildCount": (node.get("count", len(node["kids"])),),
                "CharacterCount": (len(node["text"]),), "NRows": (len(cells),), "NColumns": (1,),
                "Parent": (("app", node["parent"]),) if node["parent"] else None,
                "Position": ((siblings.index(o[1]) - 1, 0),) if siblings else None}.get(arg[1])

    def read(self, **kw):
        return self.inspect_window_mapped(Window("w", 1, "soffice", "Demo"), **kw)

    def lines(self, **kw):
        return [(e.role, e.label or e.value) for e in self.read(**kw).elements]


def closed(name, y=0, items=30):
    box = (NO, NO, 1, 1)
    return (MENU, name, (0, y, 60, 27), *[(ITEM, f"{name} {i}", box, {"state": 0}) for i in range(items)])


WIN = (0, 0, 1000, 800)


@unittest.skipIf(atspi_mod.GLib is None, "needs gi")
class GhostMenusTest(unittest.TestCase):
    def test_closed_menus_are_not_read_and_do_not_use_up_the_walk(self):
        bar = (BAR, "", (0, 0, 1000, 27), *[closed(f"Menu {i}") for i in range(30)])
        deep = (PANEL, "", WIN, (PANEL, "", WIN, (PANEL, "", WIN, (BUTTON, "Negrita", (5, 60, 30, 30)))))
        lines = Office(FRAME, "Demo", WIN, bar, deep).lines()
        self.assertEqual(lines, [*[("menu", f"Menu {i}") for i in range(30)], ("button", "Negrita")])

    def test_a_level_the_walk_did_not_reach_is_not_taken_for_visible(self):
        many = [(PANEL, "", WIN, *[(BUTTON, f"b{i}.{j}", (NO, NO, 1, 1), {"state": 0}) for j in range(40)])
                for i in range(30)]
        self.assertEqual(Office(FRAME, "Demo", WIN, *many).lines(), [])

    def test_the_items_of_an_open_menu_are_read(self):
        items = [(ITEM, n, (0, y, 200, 27)) for n, y in (("Copiar", 27), ("Pegar", 54))]
        bar = (BAR, "", (0, 0, 1000, 27), (MENU, "Editar", (0, 0, 60, 27), *items, {"state": SHOWING | SELECTED}))
        self.assertEqual(Office(FRAME, "Demo", WIN, bar).lines(),
                         [("menu", "Editar"), ("menu item", "Copiar"), ("menu item", "Pegar")])

    def test_the_menu_bar_without_a_height_is_not_the_one_on_screen(self):
        ghost = (BAR, "", (0, 0, 1000, 0), (MENU, "Editar", (61, 0, 51, 22)))
        real = (PANEL, "", WIN, (BAR, "", (0, 0, 1000, 27), (MENU, "Editar", (62, 0, 52, 27))))
        snap = Office(FRAME, "Demo", WIN, ghost, real).read()
        self.assertEqual([(e.label, e.rect.x) for e in snap.elements], [("Editar", 62)])
        self.assertEqual(Office(FRAME, "Demo", WIN, ghost).lines(), [("menu", "Editar")])  # the only one there is

    def test_only_what_says_it_is_nowhere_is_dropped(self):
        lines = Office(FRAME, "Demo", WIN, (BUTTON, "oculto", (NO, NO, 1, 1)),
                       (BUTTON, "sin tamaño", (0, 0, 0, 0))).lines()
        self.assertEqual(lines, [("button", "sin tamaño")])  # DoAction needs no coordinates


@unittest.skipIf(atspi_mod.GLib is None, "needs gi")
class DocumentTextTest(unittest.TestCase):
    def para(self, text, y=100, role=PARA, **kw):
        return (role, "", (10, y, 500, 20), {"text": text, **kw})

    def test_the_text_on_screen_is_a_value_not_a_label(self):
        doc = (DOC, "Demo", WIN, self.para("Informe", role=HEADING), self.para("Hola\nqué tal"), self.para(""),
               self.para("otra página", state=0))
        snap = Office(FRAME, "Demo", WIN, doc).read()
        self.assertEqual([(e.role, e.label, e.value, e.attributes["editable"]) for e in snap.elements],
                         [("heading", "", "Informe", False), ("paragraph", "", "Hola qué tal", False)])
        self.assertFalse(snap.truncated)

    def test_long_paragraphs_are_cut_and_many_are_capped(self):
        doc = (DOC, "Demo", WIN, self.para("x" * 5000), *[self.para(f"p{i}") for i in range(60)])
        snap = Office(FRAME, "Demo", WIN, doc).read()
        self.assertEqual(len(snap.elements), atspi_mod.MAX_PARAGRAPHS)
        self.assertEqual(snap.elements[0].value, "x" * atspi_mod.PARAGRAPH_CHARS + "…")
        self.assertTrue(snap.truncated)

    def test_a_text_table_gives_its_paragraphs_without_its_cells(self):
        cell = (CELL, "A1", (10, 100, 80, 20), self.para("Celda uno"))
        self.assertEqual(Office(FRAME, "Demo", WIN, (DOC, "Demo", WIN, (TABLE, "Tabla1", WIN, cell))).lines(),
                         [("paragraph", "Celda uno")])

    def test_paragraphs_outside_a_document_are_not_listed(self):
        self.assertEqual(Office(FRAME, "Demo", WIN, (PANEL, "", WIN, self.para("suelto"))).lines(), [])


@unittest.skipIf(atspi_mod.GLib is None, "needs gi")
class SheetsAndFilesTest(unittest.TestCase):
    def files(self, root, **opts):
        return Office(root, "Abrir", WIN, (BUTTON, "Cancelar", (900, 760, 90, 30)), (
            TABLE, "Archivos", (100, 100, 600, 300), (HEADER, "Nombre", (100, 100, 600, 25)),
            *[(CELL, n, (100, 125 + 25 * i, 600, 25)) for i, n in enumerate(("docs", "informe.odt"))], opts))

    def test_the_files_of_its_file_dialog_are_read(self):
        self.assertEqual(self.files(CHOOSER).lines(), [
            ("button", "Cancelar"), ("column header", "Nombre"), ("table cell", "docs"), ("table cell", "informe.odt")])

    def test_a_table_in_any_other_window_is_left_alone(self):
        client = self.files(FRAME)
        self.assertEqual(client.lines(), [("button", "Cancelar")])
        self.assertNotIn(("GetInterfaces", TABLE), client.asked)

    def test_a_sheet_is_not_asked_for_its_children(self):
        sheet = (TABLE, "Hoja1", WIN, {"count": 1 << 30})
        client = Office(FRAME, "Demo", WIN, (SHEETS, "Demo", WIN, sheet), (BUTTON, "Suma", (5, 60, 30, 30)))
        self.assertEqual(client.lines(), [("button", "Suma")])
        table_methods = {m for m, role in client.asked if role == TABLE}
        self.assertLessEqual(table_methods, {"Get", "GetRole", "GetState", "GetExtents", "GetAccessibleAtPoint"})
        self.assertNotIn("GetChildren", table_methods)  # never: it hangs LibreOffice
        self.assertNotIn("GetMatches", table_methods)


if __name__ == "__main__":
    unittest.main()
