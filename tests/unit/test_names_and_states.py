"""Names for the controls that publish none (a label beside them, a tooltip) and the states worth telling."""

from __future__ import annotations

import unittest

from kessel.adapters.mcp.runner import MtpRunner
from kessel.adapters.mcp.server import McpServer
from kessel.core.types import Window
from kessel.drivers.linux_common import atspi as atspi_mod
from kessel.drivers.linux_common.atspi import nearest_label, state_words
from tests.unit.test_mtp_runner import T3_ID, OpaqueAppDriver, make_runner

BUTTON, TOGGLE, ENTRY, TEXT, COMBO, LABEL, CHECK, TAB, PANEL = 43, 62, 79, 61, 11, 29, 7, 37, 39
SENSITIVE, CHECKED, SELECTED, FOCUSED, PRESSED, MULTI = 1 << 24, 1 << 4, 1 << 23, 1 << 12, 1 << 20, 1 << 17
SHOWING = 1 << 25


class Form(atspi_mod.AtspiClient):
    """``path -> {role, name, desc, box, parent, by, attrs, state}``; no D-Bus. ``walked``: a GTK4-like tree,
    whose labels come with the controls; else they are asked for apart."""

    def __init__(self, walked=False, **nodes):
        super().__init__()
        self.nodes = {"/" + k: v for k, v in nodes.items()}
        self.nodes["/win"] = {"role": 23, "box": (0, 0, 600, 400)}
        self.walk, self.label_queries, self.batches = walked, 0, []

    def _connect(self):
        pass

    def find_window(self, window):
        return ("app", "/win")

    def app_name(self, obj):
        return "demo"

    def _objs(self, *roles):
        return [("app", p) for p, n in self.nodes.items() if p != "/win" and (not roles or n["role"] in roles)]

    def _collect(self, obj, app, seen, max_nodes=350, *, max_bulk=200):
        self.walked = self.walk
        return self._objs() if self.walk else [o for o in self._objs() if self.nodes[o[1]]["role"] != LABEL]

    def call(self, o, iface, method, args=None, ms=3000):
        self.label_queries += 1
        return (self._objs(LABEL),)

    def many(self, calls, ms=3000):
        self.timed_out = False
        self.batches.append([c[2] for c in calls])
        return [self._answer(*c) for c in calls]

    def _answer(self, o, iface, method, args):
        node = self.nodes.get(o[1])
        if node is None:
            return None
        if method == "Get":
            return {"Name": (node.get("name", ""),), "Description": (node.get("desc", ""),), "CharacterCount": (0,),
                    "Parent": (("app", "/" + node["parent"]),) if "parent" in node else None}.get(args.unpack()[1])
        by = [(2, [("app", "/" + node["by"])])] if "by" in node else []
        return {"GetRole": (node["role"],), "GetExtents": (node.get("box", (0, 0, 0, 0)),),
                "GetState": ([node.get("state", 0) | node.get("shown", SHOWING) | SENSITIVE, 0],),
                "GetRelationSet": (by,), "GetAttributes": (node.get("attrs", {}),)}.get(method)

    def read(self):
        return self.inspect_window_mapped(Window("w", 1, "demo", "Demo")).elements

    def names(self):
        return [(e.role, e.label) for e in self.read()]


def field(y, x=100, **kw):
    return {"role": TEXT, "box": (x, y, 120, 30), **kw}


def label(name, x, y, w=60, **kw):
    return {"role": LABEL, "name": name, "box": (x, y, w, 20), **kw}


@unittest.skipIf(atspi_mod.GLib is None, "needs gi")
class FieldNamesTest(unittest.TestCase):
    def test_the_label_it_points_to_or_its_combo_box_does(self):
        # xed's find bar: the relation is on the combo box, not on the entry inside it
        form = Form(combo={"role": COMBO, "box": (100, 40, 150, 30), "by": "l2"}, a=field(0, by="l1"),
                    b=field(40, parent="combo"), l1=label("Nombre", 400, 300), l2=label("Buscar: ", 400, 340))
        self.assertEqual(form.names(), [("text", "Nombre"), ("text", "Buscar:")])
        self.assertEqual(form.label_queries, 0)  # nothing left to guess

    def test_placeholder_and_description(self):
        form = Form(a=field(0, attrs={"placeholder-text": "Correo"}), b=field(40, desc="Tu ciudad"))
        self.assertEqual(form.names(), [("text", "Correo"), ("text", "Tu ciudad")])

    def test_the_label_beside_it_is_the_last_resort(self):
        for walked in (False, True):
            form = Form(walked, a=field(0), b=field(80), l1=label("Nombre", 30, 5), l2=label("Notas", 100, 58),
                        l3=label("Oculta", 35, 5, shown=0) if walked else label("Lejos", 400, 300))
            self.assertEqual(form.names(), [("text", "Nombre"), ("text", "Notas")], walked)
            self.assertEqual([e.attributes["label_from"] for e in form.read()], ["beside", "beside"])

    def test_a_field_with_a_name_or_of_many_lines_is_not_guessed(self):
        form = Form(a=field(0, name="Propio"), b=field(40, state=MULTI), l=label("Texto", 30, 45))
        self.assertEqual(form.names(), [("text", "Propio"), ("text", "")])
        self.assertEqual(form.label_queries, 0)

    def test_nearest_label(self):
        box = (100, 100, 120, 30)
        left, above, far = ("Izq", (30, 105, 60, 20)), ("Arriba", (100, 78, 60, 20)), ("Lejos", (0, 300, 60, 20))
        self.assertEqual(nearest_label(box, [far, above, left], []), "Izq")
        self.assertEqual(nearest_label(box, [far, above], []), "Arriba")
        self.assertEqual(nearest_label(box, [far, ("Der", (230, 105, 60, 20))], []), "")
        between = (92, 100, 6, 30)  # the label belongs to the control next to it
        self.assertEqual(nearest_label(box, [left], [between]), "")
        self.assertEqual(nearest_label(box, [left], [(100, 100, 150, 30)]), "Izq")  # the combo box around it


@unittest.skipIf(atspi_mod.GLib is None, "needs gi")
class ButtonNamesTest(unittest.TestCase):
    def test_an_icon_button_takes_its_description(self):
        form = Form(a={"role": BUTTON, "desc": "Guardar el archivo actual"}, b={"role": TOGGLE, "desc": "En bucle"},
                    c={"role": BUTTON, "name": "Abrir", "desc": "Abrir un archivo"}, d={"role": BUTTON},
                    e={"role": TAB, "desc": "no es un botón"})
        self.assertEqual(form.names(), [
            ("button", "Guardar el archivo actual"), ("toggle button", "En bucle"), ("button", "Abrir")])

    def test_borrowed_names_stay_fresh_until_the_control_changes(self):
        form = Form(a={"role": BUTTON, "desc": "Reproducir"}, b=field(0), l=label("Nombre", 30, 5))
        play, name = form.read()
        self.assertEqual([form.verify_fresh(e)[0] for e in (play, name)], [True, True])
        form.nodes["/a"]["desc"] = "Pausa"  # the same button does something else now
        form.nodes["/b"]["name"] = "Otro"
        self.assertEqual([form.verify_fresh(e)[0] for e in (play, name)], [False, False])


class StatesTest(unittest.TestCase):
    def test_only_what_says_something(self):
        for role, bits, words in (
                (BUTTON, SENSITIVE, []), (BUTTON, 1 << 8, ["disabled"]), (CHECK, SENSITIVE | CHECKED, ["checked"]),
                (TOGGLE, SENSITIVE | PRESSED, ["checked"]), (BUTTON, SENSITIVE | PRESSED, []),
                (TAB, SENSITIVE | SELECTED | FOCUSED, ["selected", "focused"]),
                (73, SHOWING, [])):  # LibreOffice's paragraphs are never sensitive
            self.assertEqual(state_words(role, [bits, 0]), words, (role, bits))
        self.assertEqual(state_words(BUTTON, None), [])
        self.assertEqual(state_words(BUTTON, [0, 0]), [])  # an empty state is no state at all

    @unittest.skipIf(atspi_mod.GLib is None, "needs gi")
    def test_they_are_read_in_one_batch(self):
        form = Form(**{f"b{i}": {"role": BUTTON, "name": f"b{i}", "state": CHECKED} for i in range(20)})
        self.assertEqual(form.read()[0].attributes["states"], ["checked"])
        self.assertEqual(sum("GetState" in b for b in form.batches), 1)

    def test_both_texts_append_them_after_the_token(self):
        from kessel.core.types import Element, Snapshot
        els = [Element(1, "checkbox", "Acepto", token="t1", attributes={"states": ["disabled", "checked"]}),
               Element(2, "entry", "Buscar:", token="t2", attributes={"editable": True, "states": ["focused"]}),
               Element(3, "button", "Abrir", token="t3")]
        snap = Snapshot("s", None, els)
        driver = OpaqueAppDriver()
        runner = make_runner(driver)
        self.assertIsInstance(runner, MtpRunner)
        runner.run([{"op": "focus", "window": T3_ID}])
        self.assertEqual(runner._structured_text(snap).splitlines()[-3:], [
            "[1] checkbox | Acepto |  | - | t1 | disabled,checked", "[2] entry | Buscar: |  | - | t2 | focused",
            "[3] button | Abrir |  | - | t3"])
        self.assertEqual(McpServer(runner.engine)._describe(snap, None, (0, 0)).splitlines()[-3:], [
            "[1] checkbox | Acepto |  | - | token=t1 | disabled,checked",
            "[2] entry | Buscar: |  | - | token=t2 | editable | focused", "[3] button | Abrir |  | - | token=t3"])


if __name__ == "__main__":
    unittest.main()
