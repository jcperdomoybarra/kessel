"""Read-only static labels/text in structured snapshots: useful results/status/messages, never noise."""

from __future__ import annotations

import unittest

from kessel.adapters.mcp.runner import MtpRunner, _poor_read
from kessel.core.engine import KesselEngine
from kessel.core.safety import RiskGuard
from kessel.core.types import Element, Rect, Snapshot, Window
from kessel.drivers.linux_common import atspi as atspi_mod
from tests.unit.stdio_mock import make_driver

PUSH_BUTTON, ENTRY, LABEL, STATIC, PANE = 43, 79, 29, 116, 39
SHOWING = 1 << 25
WIN = (0, 0, 1200, 800)


class FakeBus(atspi_mod.AtspiClient):
    """Flat AT-SPI window over ``(role, name, text, showing, (x, y, w, h))`` nodes; no D-Bus."""

    def __init__(self, nodes):
        super().__init__()
        self.nodes, self.batches = nodes, []

    def _connect(self):
        pass

    def find_window(self, window):
        return ("app", "/win")

    def app_name(self, obj):
        return "demo"

    def _collect(self, obj, app, seen, max_nodes=350, *, max_bulk=200):
        self.walked = False
        return [("app", str(i)) for i in range(len(self.nodes))]

    def many(self, calls, ms=3000):
        self.timed_out = False
        self.batches.append(calls)
        return [self._answer(*c) for c in calls]

    def _answer(self, o, iface, method, args):
        if o[1] == atspi_mod.ROOT[1]:
            return None
        if o[1] == "/win":
            return (WIN,)
        role, name, text, showing, box = self.nodes[int(o[1])]
        if method == "GetRole":
            return (role,)
        if method == "GetState":
            return ([SHOWING if showing else 0, 0],)
        if method == "GetExtents":
            return (box,)
        if method == "GetText":
            return (text,)
        if method == "GetRelationSet":
            return ([],)
        if method == "GetAttributes":
            return ({},)
        prop = args.unpack()[1]
        if prop == "Name":
            return (name,)
        if prop == "Description":
            return ("",)
        if prop == "CharacterCount":
            return (len(text),)
        if prop == "Parent":
            return None
        return None


def node(role, name="", *, text="", showing=True, box=(10, 50, 120, 20)):
    return (role, name, text, showing, box)


def button(label, x=10, y=50):
    return node(PUSH_BUTTON, label, box=(x, y, 80, 24))


def read(nodes, **kw):
    client = FakeBus(nodes)
    snap = client.inspect_window_mapped(Window("w", 1, "demo", "Demo"), **kw)
    return client, snap


@unittest.skipIf(atspi_mod.GLib is None, "needs gi")
class StaticTextReadTest(unittest.TestCase):
    def test_visible_static_text_is_returned(self):
        for role, text in ((STATIC, "42"), (LABEL, "Guardado"), (STATIC, "¿Borrar el archivo?")):
            with self.subTest(role=role, text=text):
                _, snap = read([button("Aceptar"), node(role, text, box=(100, 200, 300, 30))])
                labels = [e for e in snap.elements if e.role == "label"]
                self.assertEqual([e.label for e in labels], [text])
                r = labels[0].rect
                self.assertEqual((r.x, r.y, r.w, r.h), (100.0, 200.0, 300.0, 30.0))

    def test_empty_hidden_and_offscreen_static_text_is_skipped(self):
        cases = (
            node(STATIC, "   ", box=(10, 100, 100, 20)),
            node(STATIC, "oculto", showing=False, box=(10, 100, 100, 20)),
            node(STATIC, "fuera", box=(5000, 100, 100, 20)),
            node(STATIC, "sin tamaño", box=(10, 100, 0, 0)),
        )
        _, snap = read([button("Aceptar"), *cases])
        self.assertEqual([e.label for e in snap.elements], ["Aceptar"])

    def test_duplicate_control_labels_values_and_repeated_text_are_skipped(self):
        _, snap = read([
            button("Guardar"),
            node(ENTRY, "Nombre", text="hola", box=(300, 50, 150, 30)),
            node(STATIC, "Guardar", box=(10, 120, 100, 20)),  # same as the button
            node(STATIC, "hola", box=(10, 150, 100, 20)),  # same as the field value
            node(STATIC, "Listo", box=(10, 180, 100, 20)),
            node(STATIC, "Listo", box=(10, 210, 100, 20)),  # repeated
        ])
        labels = [e.label for e in snap.elements if e.role == "label"]
        self.assertEqual(labels, ["Listo"])

    def test_a_label_used_to_name_a_field_is_not_listed_as_static_text(self):
        _, snap = read([
            node(ENTRY, "", box=(100, 50, 150, 30)),
            node(LABEL, "Nombre", box=(30, 55, 60, 20)),
        ])
        self.assertEqual([(e.role, e.label) for e in snap.elements], [("entry", "Nombre")])

    def test_actionable_controls_keep_priority_over_static_text(self):
        nodes = [node(STATIC, f"texto {i}", box=(10, 100 + i * 20, 200, 16)) for i in range(60)]
        nodes += [button(f"b{i}", 100 * i, 50) for i in range(4)]
        _, snap = read(nodes, max_elements=4)
        self.assertEqual([e.role for e in snap.elements], ["button", "button", "button", "button"])

        _, snap = read(nodes, max_elements=10)
        controls = [e for e in snap.elements if e.role == "button"]
        labels = [e for e in snap.elements if e.role == "label"]
        self.assertEqual(len(controls), 4)  # every actionable control is kept
        self.assertLessEqual(len(labels), atspi_mod.MAX_STATIC_TEXTS)
        self.assertLessEqual(len(labels), 10 - 4)  # only the remaining capacity
        self.assertEqual(len(snap.elements), 4 + len(labels))

    def test_static_text_adds_no_extra_dbus_batch(self):
        without = read([button(f"b{i}", 100 * i) for i in range(5)])[0]
        with_text = read([button(f"b{i}", 100 * i) for i in range(5)]
                         + [node(STATIC, f"nota {i}", box=(10, 100 + i * 20, 150, 16)) for i in range(5)])[0]
        self.assertEqual(len(with_text.batches), len(without.batches))  # no extra round-trip

    def test_token_overhead_of_static_text_stays_small(self):
        window = Window("w", 1, "demo", "Demo", rect=Rect(*WIN, global_rect=WIN))
        runner = MtpRunner(KesselEngine(make_driver()))
        runner.ctx.window, runner.ctx.origin, runner.ctx.size = window, (0.0, 0.0), (WIN[2], WIN[3])

        def snap_of(elements):
            snap = Snapshot("s", window, elements, width=WIN[2], height=WIN[3], mode="ax")
            runner.engine.snapshots.register(snap)
            return snap

        controls = [Element(i, "button", f"b{i}", rect=Rect(10 + i * 20, 10, 80, 24,
                                                           global_rect=(10 + i * 20, 10, 80, 24)))
                    for i in range(20)]
        old = len(runner._structured_text(snap_of([Element(i, e.role, e.label, rect=e.rect,
                                                            attributes=dict(e.attributes))
                                                   for i, e in enumerate(controls)])))
        with_text = controls + [
            Element(20 + i, "label", f"Status message {i}", rect=Rect(10, 100 + i * 20, 150, 16,
                                                                      global_rect=(10, 100 + i * 20, 150, 16)))
            for i in range(atspi_mod.MAX_STATIC_TEXTS)]
        new = len(runner._structured_text(snap_of(with_text)))
        self.assertLess((new - old) / 4, 400)  # under ~400 tokens for the capped static text

    def test_static_label_is_not_an_actionable_control(self):
        guard = RiskGuard()
        self.assertEqual(guard.is_risky(Element(0, "label", "Eliminar todo")), (False, ""))

    def test_poor_read_still_triggers_with_only_a_couple_of_controls_and_labels(self):
        window = Window("w", 1, "demo", "Demo", rect=Rect(*WIN, global_rect=WIN))
        elements = [Element(0, "button", "Aceptar"), Element(1, "button", "Cancelar"),
                    Element(2, "label", "Guardado"), Element(3, "label", "Listo")]
        snap = Snapshot("s", window, elements, width=WIN[2], height=WIN[3], mode="ax")
        self.assertTrue(_poor_read(snap))


if __name__ == "__main__":
    unittest.main()
