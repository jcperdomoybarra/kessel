"""Actionable AT-SPI roles the reader dropped, and ``auto`` reads that returned an almost empty screen."""

from __future__ import annotations

import unittest
from dataclasses import replace
from unittest import mock

from kessel.adapters.mcp import server as mcp_server
from kessel.core.safety import RiskGuard
from kessel.core.types import ActionResult, Element, Rect, Window
from kessel.drivers.linux_common import atspi as atspi_mod
from kessel.drivers.linux_common.atspi_actions import is_editable, press_atspi
from tests.unit.test_mtp_runner import ORIGIN, T3_ID, FakeEngram, FakePerception, OpaqueAppDriver, make_runner
from tests.unit.test_stdio_and_hermes_adapter import HAVE_HERMES

# Real AT-SPI ids (gi ``Atspi.Role``)
CHECK_BOX, COLUMN_HEADER, ICON, MENU, MENU_ITEM, PUSH_BUTTON = 7, 10, 26, 33, 35, 43
SLIDER, SPIN_BUTTON, TABLE_CELL, TABLE_COLUMN_HEADER, TREE_ITEM, LABEL = 51, 52, 56, 57, 91, 29
SHOWING = 1 << 25


class FakeBus(atspi_mod.AtspiClient):
    """The reader over a flat list of ``(role_id, name, text, showing)``; no D-Bus."""

    def __init__(self, nodes, *, walked=False):
        super().__init__()
        self.nodes, self.walked_path, self.name_reads = nodes, walked, 0

    def _connect(self):
        pass

    def find_window(self, window):
        return ("app", "/win")

    def app_name(self, obj):
        return "demo"

    def _collect(self, obj, app, seen, max_nodes=350, *, max_bulk=200):
        self.walked = self.walked_path
        return [("app", str(i)) for i in range(len(self.nodes))]

    def many(self, calls, ms=3000):
        self.timed_out = False
        return [self._answer(*c) for c in calls]

    def _answer(self, o, iface, method, args):
        if o[1] == atspi_mod.ROOT[1]:  # no other toplevel: no popup menu
            return None
        if o[1] == "/win":
            return ((0, 0, 1200, 800),)
        if o[1] == "/table":
            return ((0, 0, 400, 300),)
        role, name, text, showing, y = self.nodes[int(o[1])]
        if method == "GetRole":
            return (role,)
        if method == "GetState":
            return ([SHOWING if showing else 0, 0],)
        if method == "GetExtents":
            return ((10, y, 50, 20),)
        if method == "GetText":
            return (text,)
        prop = args.unpack()[1]
        if prop == "Parent":
            return (("app", "/table"),)
        if prop == "Name":
            self.name_reads += 1
            return (name,)
        return (len(text),)  # CharacterCount


def node(role, name="", text="", showing=True, y=50):
    return (role, name, text, showing, y)


@unittest.skipIf(atspi_mod.GLib is None, "needs gi")
class RolesReadTest(unittest.TestCase):
    def read(self, nodes, *, walked=False, **kw):
        client = FakeBus(nodes, walked=walked)
        snap = client.inspect_window_mapped(Window("w", 1, "demo", "Demo"), **kw)
        return client, snap

    def test_actionable_roles_are_kept(self):
        _, snap = self.read([node(MENU, "Archivo"), node(MENU_ITEM, "Eliminar"), node(TABLE_CELL, "informe.pdf"),
                             node(TREE_ITEM, "src"), node(TABLE_COLUMN_HEADER, "Nombre", y=0), node(SLIDER, "Volumen"),
                             node(COLUMN_HEADER, "Peso", y=0), node(SPIN_BUTTON, "Copias", "3"), node(ICON, "Fotos"),
                             node(LABEL, "Solo texto")])
        self.assertEqual([(e.role, e.label) for e in snap.elements], [
            ("menu", "Archivo"), ("menu item", "Eliminar"), ("table cell", "informe.pdf"), ("tree item", "src"),
            ("column header", "Nombre"), ("slider", "Volumen"), ("column header", "Peso"),
            ("spin button", "Copias"), ("icon", "Fotos"), ("label", "Solo texto")])
        spin = snap.elements[7]
        self.assertEqual((spin.value, is_editable(spin)), ("3", True))

    def test_unnamed_icon_takes_its_caption_and_unnamed_cells_are_noise(self):
        client, snap = self.read([node(ICON, "", "Musica"), node(TABLE_CELL, ""), node(ICON, "", "")])
        self.assertEqual([e.label for e in snap.elements], ["Musica"])
        client.nodes = [node(ICON, "", "Musica")]
        self.assertEqual(client.verify_fresh(snap.elements[0]), (True, ""))
        client.nodes = [node(ICON, "", "Videos")]
        self.assertFalse(client.verify_fresh(snap.elements[0])[0])

    def test_cells_are_asked_apart_and_capped(self):
        asked = []

        class Bus(atspi_mod.AtspiClient):
            def call(self, o, iface, method, args=None, ms=0):
                rule, _, count, _ = args.unpack()
                roles = {32 * i + b for i, word in enumerate(rule[4]) for b in range(32) if word >> b & 1}
                asked.append((roles, count))
                return ([("app", f"/{len(asked)}")],)

        found = Bus()._collect(("app", "/win"), "demo", True, max_bulk=50)
        self.assertEqual(found, [("app", "/1"), ("app", "/2")])  # controls first, cells after
        (plain, no_cap), (bulk, cap) = asked
        self.assertEqual((no_cap, cap), (0, 50))  # a button after a 5000-row table is still returned
        self.assertIn(PUSH_BUTTON, plain)
        self.assertIn(MENU, plain)
        self.assertNotIn(TABLE_CELL, plain)
        self.assertIn(TABLE_CELL, bulk)

    def test_cells_scrolled_out_of_their_table_are_dropped(self):
        # GTK3 says SHOWING for every row; row 2 sits below the 300 px table (over whatever is there)
        nodes = [node(TABLE_CELL, "arriba", y=-40), node(TABLE_COLUMN_HEADER, "Nombre", y=0),
                 node(TABLE_CELL, "bajo cabecera", y=2), node(TABLE_CELL, "visible", y=100),
                 node(TABLE_CELL, "debajo", y=400)]
        _, snap = self.read(nodes)
        self.assertEqual([e.label for e in snap.elements], ["Nombre", "visible"])

    def test_small_overflow_keeps_buttons_too(self):
        nodes = [node(TABLE_CELL, f"fila {i}") for i in range(8)] + [node(CHECK_BOX, "Ocultos")]
        _, snap = self.read(nodes, max_elements=5)
        self.assertEqual([e.label for e in snap.elements], ["fila 0", "fila 1", "fila 2", "fila 3", "Ocultos"])
        self.assertTrue(snap.truncated)

    def test_walked_tree_drops_hidden_new_roles(self):
        nodes = [node(MENU, "Archivo"), node(TABLE_CELL, "oculta", showing=False), node(TABLE_CELL, "visible")]
        _, snap = self.read(nodes, walked=True)
        self.assertEqual([e.label for e in snap.elements], ["Archivo", "visible"])


class ActionAtspi:
    def __init__(self, actions):
        self.actions, self.done = actions, []

    def call(self, obj, iface, method, args=None, ms=0):
        if method == "GetState":
            return ([0, 0],)
        if method == "GetName":
            return (self.actions[args.unpack()[0] if hasattr(args, "unpack") else args[0]],)
        if method == "DoAction":
            self.done.append(args.unpack()[0] if hasattr(args, "unpack") else args[0])
            return (True,)
        if method == "Get":
            return (len(self.actions),)
        return (True,)


class PressCellTest(unittest.TestCase):
    def press(self, actions, role="table cell"):
        atspi = ActionAtspi(actions)
        return atspi, press_atspi(atspi, Element(0, role, "informe", native_ref=("app", "/1")))

    def test_a_cell_is_activated_never_expanded(self):
        atspi, res = self.press(["expand or contract", "edit", "activate"])
        self.assertTrue(res.ok, res)
        self.assertEqual(atspi.done, [2])

    def test_a_cell_without_a_press_action_fails_instead_of_guessing(self):
        atspi, res = self.press(["expand or contract"], role="tree item")
        self.assertEqual((res.ok, res.code, atspi.done), (False, "action_failed", []))

    def test_other_controls_keep_action_zero(self):
        atspi, res = self.press(["whatever"], role="button")
        self.assertEqual((res.ok, atspi.done), (True, [0]))


class RiskRolesTest(unittest.TestCase):
    def test_destructive_new_roles_need_confirmation(self):
        for role in ("menu", "radio menu item", "table cell", "tree item", "icon", "desktop icon",
                     "column header", "row header"):
            self.assertEqual(RiskGuard().is_risky(Element(0, role, "Eliminar")), (True, "eliminar"), role)


class HybridIgnoresMenuHeadersTest(unittest.TestCase):
    """A menu bar says nothing about the canvas below it: it must not switch the screenshot off."""

    ROLES = ["menu"] * 6 + ["button"] * 3

    def test_menu_bar_does_not_count(self):
        els = [Element(0, r, "x") for r in self.ROLES]
        self.assertTrue(mcp_server.needs_visual_supplement(els, 1920, 1056))

    @unittest.skipUnless(HAVE_HERMES, "needs Hermes")
    def test_menu_bar_does_not_count_in_the_hermes_adapter(self):
        from kessel.adapters import hermes as hermes_adapter

        els = [{"role": r, "label": "x"} for r in self.ROLES]
        self.assertTrue(hermes_adapter.needs_visual_supplement(els, 1920, 1056))


def button(label, dx=10, role="button"):
    g = (ORIGIN[0] + dx, ORIGIN[1] + 20.0, 80.0, 24.0)
    return Element(0, role, label, rect=Rect(*g, global_rect=g))


def read(elements, *steps, engram=None, size=None, mode="auto", **runner_kw):
    driver = OpaqueAppDriver(elements=elements)
    if size:
        driver.windows[0].rect = Rect(*ORIGIN, *size, global_rect=(*map(float, ORIGIN), *map(float, size)))
    runner = make_runner(driver, engram=engram, **runner_kw)
    out = runner.run([{"op": "focus", "window": T3_ID}, {"op": "read_screen", "mode": mode}, *steps],
                     return_image="never")
    return driver, runner, out


class PoorReadTest(unittest.TestCase):
    def test_one_control_on_a_large_window_also_returns_the_ocr_text(self):
        engram = FakeEngram()
        driver, runner, out = read([button("Ayuda")], engram=engram)
        text = out["screen_text"]
        self.assertIn("source: structured snapshot_id=", text)
        self.assertIn("[0] btn|Ayuda", text)
        self.assertIn("btn=button", text)
        self.assertIn("Ask anything@200,715", text)
        self.assertNotIn("[0] New chat", text)  # OCR lines carry no index to confuse with press
        self.assertIn("ocr", out["steps"][1]["message"])
        self.assertEqual(driver.captures, 1)
        self.assertEqual(engram.profile, {"com.t3tools.T3Code": [1]})  # never marked skip_structured
        self.assertFalse(engram.should_skip_structured("com.t3tools.T3Code"))

    def test_structured_index_and_target_still_work(self):
        driver, _, out = read([button("Ayuda")], {"op": "press", "index": 0},
                              {"op": "read_screen"}, {"op": "click_text", "match": "Ayuda"})
        self.assertTrue(out["ok"], out)
        self.assertIn("(structured)", out["steps"][-1]["message"])
        self.assertEqual(driver.ops("click_xy"), [])

    def test_click_text_reaches_text_only_ocr_sees(self):
        driver, _, out = read([button("Ayuda")], {"op": "click_text", "match": "New chat"})
        self.assertTrue(out["ok"], out)
        self.assertIn("(ocr)", out["steps"][-1]["message"])

    def test_not_triggered(self):
        cases = {
            "rich": dict(elements=[button(f"b{i}", 90 * i) for i in range(4)]),
            "small dialog": dict(elements=[button("Si"), button("No", 100)], size=(420, 180)),
            "structured mode": dict(elements=[button("Ayuda")], mode="structured"),
            "no ocr": dict(elements=[button("Ayuda")], perception=None),
        }
        for name, kw in cases.items():
            with self.subTest(name):
                driver, _, out = read(kw.pop("elements"), **kw)
                self.assertTrue(out["ok"], out)
                self.assertEqual(driver.captures, 0)

    def test_menu_headers_alone_are_a_poor_read(self):
        driver, _, _ = read([button(n, 90 * i, "menu") for i, n in enumerate(("Archivo", "Editar", "Ver", "Ayuda"))])
        self.assertEqual(driver.captures, 1)

    def test_cdp_read_is_left_alone(self):
        driver = OpaqueAppDriver(elements=[])
        runner = make_runner(driver)
        inspect = runner.engine.inspect

        def as_cdp(*a, **k):
            snap = inspect(*a, **k)
            snap.elements, snap.mode = [button("Ayuda")], "cdp"
            return snap

        with mock.patch.object(runner.engine, "inspect", as_cdp):
            out = runner.run([{"op": "focus", "window": T3_ID}, {"op": "read_screen"}], return_image="never")
        self.assertTrue(out["ok"], out)
        self.assertEqual(driver.captures, 0)

    def test_stale_ocr_of_a_poor_read_does_not_survive_a_rich_one(self):
        driver, runner, _ = read([button("Ayuda")])
        self.assertTrue(runner.ctx.last_ocr_lines)
        driver.elements[:] = [button(f"b{i}", 90 * i) for i in range(5)]
        runner._read("auto")
        self.assertEqual(runner.ctx.last_ocr_lines, [])


class CropPerception(FakePerception):
    """``content_crop`` hands the whole PNG back as the crop; ``blank`` boxes have nothing drawn."""

    def __init__(self, blank=()):
        super().__init__()
        self.blank, self.asked = list(blank), []

    def content_crop(self, png, box):
        self.asked.append(box)
        return None if box in self.blank else (png, box[:2])


def bare(role="text", label="Vista de iconos", value="", box=(0, 100, 720, 600)):
    g = (ORIGIN[0] + box[0], ORIGIN[1] + box[1], box[2], box[3])
    return Element(0, role, label, value, rect=Rect(*g, global_rect=g))


def toolbar():
    return [button(f"b{i}", 90 * i) for i in range(5)]


class UnexplainedAreaTest(unittest.TestCase):
    """Content that no control tells about is OCRed, and nothing is said to be missing before OCR agrees."""

    def read(self, elements, *steps, blank=()):
        perception = CropPerception(blank)
        driver, runner, out = read(elements, *steps, perception=perception)
        return driver, runner, out, perception

    def test_a_bare_area_is_read_and_its_lines_are_placed_in_the_window(self):
        driver, runner, out, perception = self.read([*toolbar(), bare()])
        x, y, w, h = perception.asked[-1]
        self.assertGreater(w * h, 0.5 * 720 * 786)
        self.assertIn("ocr (area without readable controls;", out["screen_text"])
        self.assertIn(f"Ask anything@{200 + x},{715 + y}", out["screen_text"])
        self.assertIn("+ ocr (2 lines)", out["steps"][1]["message"])

    def test_a_blank_area_is_not_read(self):
        _, _, out, _ = self.read([*toolbar(), bare()], blank=[(0, 100, 720, 600), (0, 48, 720, 736)])
        self.assertEqual(out["steps"][1]["message"], "structured: 6 elements")

    def test_a_control_that_carries_its_content_needs_no_ocr(self):
        driver, _, out, _ = self.read([*toolbar(), bare(label="", value="Informe anual", box=(0, 50, 720, 736))])
        self.assertEqual((driver.captures, out["steps"][1]["message"]), (0, "structured: 6 elements"))

    def test_click_text_reads_the_whole_window_not_just_that_area(self):
        driver, _, out, _ = self.read([*toolbar(), bare()], {"op": "click_text", "match": "New chat"})
        self.assertTrue(out["ok"], out)
        self.assertEqual(driver.ops("click_xy")[0][1:3], (ORIGIN[0] + 65, ORIGIN[1] + 40))
        self.assertEqual(driver.captures, 2)

    def test_assert_text_asks_ocr_before_failing(self):
        for step in ({"op": "assert_text", "contains": "Ask anything"},
                     {"op": "wait_text", "contains": "Ask anything", "mode": "structured", "timeout_s": 0}):
            with self.subTest(step["op"]):
                driver = OpaqueAppDriver(elements=toolbar())
                out = make_runner(driver).run([{"op": "focus", "window": T3_ID}, step], return_image="never")
                self.assertTrue(out["ok"], out)
                self.assertEqual(driver.captures, 1)

    def test_a_text_the_controls_show_costs_no_capture(self):
        driver = OpaqueAppDriver(elements=toolbar())
        out = make_runner(driver).run([{"op": "focus", "window": T3_ID}, {"op": "assert_text", "contains": "b3"},
                                       {"op": "wait_text", "contains": "b3"}], return_image="never")
        self.assertTrue(out["ok"], out)
        self.assertEqual(driver.captures, 0)

    def test_until_gone_is_not_said_while_ocr_still_sees_it(self):
        driver = OpaqueAppDriver(elements=toolbar())
        runner = make_runner(driver)
        ticks = iter(range(10_000))
        runner._clock = lambda: next(ticks) * 0.5
        out = runner.run([{"op": "focus", "window": T3_ID},
                          {"op": "wait_text", "until_gone": "Ask anything", "timeout_s": 4}], return_image="never")
        self.assertEqual(out["error_code"], "wait_text_timeout", out)


class ReadAheadTest(unittest.TestCase):
    """A slow read OCRs, meanwhile, the area the last one needed; the text is used only for that very crop."""

    def runs(self, *areas, slow=True):
        """``(OCR calls, captures, last message)`` of one read of the window per element list in ``areas``."""
        perception = CropPerception()
        driver, runner, _ = read([*toolbar(), *areas[0]], {"op": "focus", "window": T3_ID}, perception=perception)
        ticks = iter(range(10_000))
        runner._clock = lambda: next(ticks) * (0.2 if slow else 0.0001)
        seen = []
        for elements in areas:
            driver.elements[:] = [*toolbar(), *elements]
            before = (perception.calls.count("ocr_png"), driver.captures)
            out = runner.run([{"op": "focus", "window": T3_ID}, {"op": "read_screen"}], return_image="never")
            seen.append((perception.calls.count("ocr_png") - before[0], driver.captures - before[1],
                         out["steps"][1]["message"]))
        return runner, seen

    def test_the_same_area_is_ocred_once_and_reads_the_same(self):
        runner, seen = self.runs([bare()], [bare()], [bare()])
        self.assertEqual([s[:2] for s in seen], [(1, 1)] * 3)
        self.assertEqual({s[2] for s in seen}, {"structured: 6 elements + ocr (2 lines)"})
        self.assertIn(T3_ID, runner._gap_areas)

    def test_another_area_is_ocred_again(self):
        moved = [bare(), bare(value="Informe anual", box=(0, 50, 720, 300))]  # what is left to explain is lower
        _, seen = self.runs([bare()], moved, moved)
        self.assertEqual([s[:2] for s in seen], [(1, 1), (2, 1), (1, 1)])

    def test_no_area_any_more_forgets_it(self):
        runner, seen = self.runs([bare()], [bare(value="Informe anual", box=(0, 50, 720, 736))])
        self.assertEqual(seen[-1][2], "structured: 6 elements")
        self.assertEqual(runner._gap_areas, {})

    def test_a_quick_read_captures_after_it_as_before(self):
        runner, seen = self.runs([bare()], [bare()], slow=False)
        self.assertEqual(runner._gap_areas, {})


class ListedOnOcrMissTest(unittest.TestCase):
    """``click_text`` with no read before it: what OCR does not find is asked to the controls once."""

    def click(self, elements, match, **args):
        driver = OpaqueAppDriver(elements=elements)
        runner = make_runner(driver)
        asked = []
        inspect = runner.engine.inspect
        runner.engine.inspect = lambda *a, **kw: asked.append(1) or inspect(*a, **kw)
        out = runner.run([{"op": "focus", "window": T3_ID}, {"op": "click_text", "match": match, **args}],
                         return_image="never")
        return driver, out, len(asked)

    def test_a_field_ocr_cannot_see_is_clicked_where_it_is(self):
        driver, out, asked = self.click([button("Buscar", 100, "entry")], "Buscar")
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["steps"][1]["message"], "clicked [0] 'Buscar' (structured)")
        self.assertEqual(driver.ops("click_xy")[0][1:3], (ORIGIN[0] + 140, ORIGIN[1] + 32))
        self.assertEqual(asked, 1)

    def test_a_risky_control_found_that_way_still_asks(self):
        driver, out, _ = self.click([button("Eliminar cuenta", 100)], "cuenta")
        self.assertEqual(out["error_code"], "confirmation_required", out)
        self.assertEqual((driver.ops("click_xy"), driver.ops("press")), ([], []))

    def test_replace_found_that_way_in_an_overwrite_question_asks(self):
        class Overwrite(OpaqueAppDriver):
            reports_modal = True

            def list_windows(self):
                return [replace(w, modal=w.id == T3_ID, title="Ya existe el archivo") for w in super().list_windows()]

        driver = Overwrite(elements=[button("Reemplazar", 100)])
        double_click = {"op": "click_text", "match": "Reemplazar", "click_count": 2}  # goes to the pointer
        out = make_runner(driver).run([{"op": "focus", "window": T3_ID}, double_click], return_image="never")
        self.assertEqual(out["error_code"], "confirmation_required", out)
        self.assertEqual((driver.ops("click_xy"), driver.ops("press")), ([], []))

    def test_found_nowhere_keeps_the_ocr_text(self):
        _, out, asked = self.click([button("Ayuda")], "Zzz")
        self.assertEqual((out["error_code"], asked), ("text_not_found", 1))
        self.assertIn("source: ocr", out["screen_text"])

    def test_a_click_that_hits_by_ocr_reads_no_controls(self):
        _, out, asked = self.click([button("Ayuda")], "New chat")
        self.assertTrue(out["ok"], out)
        self.assertEqual(asked, 0)


class CellClickTest(unittest.TestCase):
    """``click_text`` on a cell / icon is a real click where it is: its AT-SPI action is not a click."""

    def cells(self, *extra):
        return [button(f"b{i}", 90 * i) for i in range(4)] + list(extra)

    def test_cell_gets_a_pointer_click_with_the_asked_button(self):
        cell = button("informe.pdf", 100, "table cell")
        with mock.patch.object(OpaqueAppDriver, "click_xy", autospec=True,
                               return_value=ActionResult(True, "click_xy")) as click:
            _, _, out = read(self.cells(cell), {"op": "click_text", "match": "informe.pdf", "button": "right"})
        self.assertTrue(out["ok"], out)
        self.assertIn("(structured)", out["steps"][-1]["message"])
        self.assertEqual(click.call_args.args[1:3], (ORIGIN[0] + 140, ORIGIN[1] + 32))
        self.assertEqual(click.call_args.kwargs["button"], "right")

    def test_right_click_on_a_column_header_is_not_a_press(self):
        header = button("Nombre", 100, "column header")
        driver, _, out = read(self.cells(header), {"op": "click_text", "match": "Nombre", "button": "right"})
        self.assertTrue(out["ok"], out)
        self.assertEqual(driver.ops("click_xy")[0][1:3], (ORIGIN[0] + 140, ORIGIN[1] + 32))

    def test_classic_controls_win_over_cells(self):
        driver, _, out = read(self.cells(button("Documentos", 100, "table cell"), button("Abrir Documentos", 400)),
                              {"op": "click_text", "match": "Documentos"})
        self.assertTrue(out["ok"], out)
        self.assertIn("Abrir Documentos", out["steps"][-1]["message"])
        self.assertEqual(driver.ops("click_xy"), [])

    def test_destructive_cell_needs_confirmation(self):
        driver, _, out = read(self.cells(button("Eliminar cuenta", 100, "table cell")),
                              {"op": "click_text", "match": "cuenta"})
        self.assertEqual(out["error_code"], "confirmation_required")
        self.assertEqual(driver.ops("click_xy"), [])

    def test_after_an_action_the_old_cell_position_is_not_trusted(self):
        driver, _, out = read(self.cells(button("New chat", 500, "table cell")),
                              {"op": "press", "index": 0}, {"op": "click_text", "match": "New chat"})
        self.assertTrue(out["ok"], out)
        self.assertIn("(ocr)", out["steps"][-1]["message"])


if __name__ == "__main__":
    unittest.main()
