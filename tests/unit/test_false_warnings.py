"""False failures, wrong text choices and misleading messages found in the Qt / GTK QA (task 40)."""

from __future__ import annotations

import base64
import unittest
from unittest import mock

from kessel import perception as P
from kessel.adapters.mcp.server import McpServer
from kessel.core import textmatch
from kessel.core.engine import VISUAL_FALLBACK_NOTE, KesselEngine
from kessel.core.types import ActionResult, Element, Rect, Snapshot
from kessel.drivers.linux_common import atspi as atspi_mod
from kessel.drivers.linux_common.atspi_actions import press_atspi
from tests.unit.test_click_targets import clicked, ocr, run
from tests.unit.test_mcp_opaque_and_launch import _call_tool
from tests.unit.test_mtp_runner import ORIGIN, T3_ID, OpaqueAppDriver, make_runner


class NoReply(RuntimeError):
    """Stands for ``GLib.Error`` of a D-Bus call that timed out."""

    domain, code = "g-io-error-quark", 24

    def __init__(self) -> None:
        super().__init__("g-io-error-quark: Timeout was reached (24)")


class ModalAtspi:
    """``DoAction`` gets no reply, as when the action runs a modal loop; ``answers``: the app still talks."""

    def __init__(self, *, answers: bool = True, error: Exception | None = None) -> None:
        self.answers, self.error, self.sent = answers, error or NoReply(), 0

    def call(self, obj, iface, method, args=None, ms=0):
        if method == "DoAction":
            self.sent += 1
            raise self.error
        if method == "GetState":
            if self.sent and not self.answers:
                raise NoReply()
            return ([0, 0],)
        return (True,)


class NoReplyPressTest(unittest.TestCase):
    def press(self, atspi):
        return press_atspi(atspi, Element(0, "menu item", "Guardar como...", native_ref=("app", "/1")))

    def test_a_modal_that_holds_the_reply_is_not_a_failure(self):
        atspi = ModalAtspi()
        res = self.press(atspi)
        self.assertEqual((res.ok, res.code, atspi.sent), (True, None, 1), res)
        self.assertEqual(res.effect, "unverifiable")
        self.assertIn("do not press it again", res.message)
        self.assertTrue(res.data.get("no_reply"))

    def test_an_app_that_stops_answering_fails_and_says_it_may_have_run(self):
        res = self.press(ModalAtspi(answers=False))
        self.assertEqual((res.ok, res.code), (False, "no_reply"), res)
        self.assertIn("may still run", res.message)

    def test_any_other_error_is_still_a_failure(self):
        res = self.press(ModalAtspi(error=RuntimeError("No such object")))
        self.assertEqual((res.ok, res.code), (False, "action_failed"), res)

    def test_click_text_passes_the_warning_on(self):
        class Silent(OpaqueAppDriver):
            def press(self, element, *, delivery_mode="background"):
                return ActionResult(ok=True, action="press", data={"no_reply": True},
                                    message="Pressed 'Nueva', no reply yet; do not press it again.")

        runner = make_runner(Silent(elements=[item("Nueva", 10, 10)]))
        out = runner.run([{"op": "focus", "window": T3_ID}, {"op": "read_screen", "mode": "structured"},
                          {"op": "click_text", "match": "Nueva"}])
        self.assertTrue(out["ok"], out)
        self.assertIn("do not press it again", out["steps"][2]["message"])
        self.assertEqual(out["steps"][2]["message"].count("Nueva"), 1)


class ReorderedWordsTest(unittest.TestCase):
    def test_a_word_asked_twice_must_be_there_twice(self):
        self.assertEqual(textmatch.best_hits([["0),", "300", "x"]], "0 x 0"), [])

    def test_another_number_is_never_the_extra_word(self):
        self.assertEqual(textmatch.best_hits([["[(0,", "0),", "300", "x", "200]"]], "0 x 0"), [])

    def test_the_same_words_in_another_order_still_match(self):
        hits = textmatch.best_hits([["Usuario", "nombre"]], "nombre usuario")
        self.assertEqual([h.rank for h in hits], [textmatch.REORDERED])
        self.assertEqual(len(textmatch.best_hits([["0", "0", "x"]], "0 x 0")), 1)


def item(label, x, y, w=290, h=26, role="menu item"):
    g = (float(ORIGIN[0] + x), float(ORIGIN[1] + y), float(w), float(h))
    return Element(0, role, label, rect=Rect(*g, global_rect=g))


# Designer's File menu as tesseract read it: the wanted item carries its icon, the other is cut short.
MENU_LINES = [P.OcrLine("(E) Guardar como...", 10, 130, 130, 20), P.OcrLine("Guardar como plantilla...", 34, 185, 150, 20)]
MENU = [item("Guardar", 6, 103), item("Guardar como...", 6, 129), item("Guardar como plantilla...", 6, 181)]


class ExactControlBeatsFragmentTest(unittest.TestCase):
    CLICK = {"op": "click_text", "match": "Guardar como..."}

    def test_the_only_control_named_so_is_pressed(self):
        out, driver = run(self.CLICK, lines=MENU_LINES, elements=MENU)
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["steps"][1]["message"], "pressed [1] 'Guardar como...' (structured)")
        self.assertEqual(clicked(driver), [])

    def test_a_hit_no_control_explains_stays_ambiguous(self):
        out, driver = run(self.CLICK, lines=MENU_LINES, elements=MENU[:2])
        self.assertEqual(out["error_code"], "ambiguous_match", out)
        self.assertEqual((driver.ops("click_xy"), driver.ops("press")), ([], []))

    def test_two_controls_of_that_name_stay_ambiguous(self):
        out, driver = run(self.CLICK, lines=MENU_LINES, elements=[*MENU, item("Guardar como...", 6, 300)])
        self.assertEqual(out["error_code"], "ambiguous_match", out)
        self.assertEqual((driver.ops("click_xy"), driver.ops("press")), ([], []))

    def test_controls_reported_somewhere_else_prove_nothing(self):
        moved = [item("Guardar como...", 500, 129), MENU[2]]
        out, driver = run(self.CLICK, lines=MENU_LINES, elements=moved)
        self.assertEqual(out["error_code"], "ambiguous_match", out)
        self.assertEqual((driver.ops("click_xy"), driver.ops("press")), ([], []))

    def test_the_risk_check_keeps_the_text_read_around_the_click(self):
        """The controls are read after OCR: what OCR saw beside the hit must still be judged."""
        lines = [P.OcrLine("Vaciar papelera", 40, 130, 110, 20), P.OcrLine("Vaciar lista", 34, 185, 90, 20)]
        elements = [item("Vaciar", 40, 129, w=60), item("Vaciar lista", 6, 181)]
        driver = OpaqueAppDriver(elements=elements)
        runner = make_runner(driver, perception=ocr(lines))
        runner.run([{"op": "focus", "window": T3_ID}])
        runner._read_visual(include_image=False)
        runner.ctx.ocr_from_poor_read = True  # lines that came along with a structured read
        a = {"match": "Vaciar", "confirmed": False, "button": "left", "click_count": 1, "nth": None,
             "delivery_mode": "foreground", "remember_as": None}
        with self.assertRaisesRegex(Exception, "Vaciar papelera"):
            runner._click_ocr(a, "Vaciar", "", "Vaciar", False)
        self.assertEqual((driver.ops("click_xy"), driver.ops("press")), ([], []))

    def test_a_risky_one_still_asks(self):
        lines = [P.OcrLine("(E) Eliminar", 10, 130, 130, 20), P.OcrLine("Eliminar todo", 34, 185, 150, 20)]
        out, driver = run({"op": "click_text", "match": "Eliminar"}, lines=lines,
                          elements=[item("Eliminar", 6, 129), item("Eliminar todo", 6, 181)])
        self.assertEqual(out["error_code"], "confirmation_required", out)
        self.assertEqual((driver.ops("click_xy"), driver.ops("press")), ([], []))


PROSE = P.OcrLine("El archivo ya existe en «home». Si lo reemplaza sobrescribirá su contenido.", 20, 60, 560, 18)


class AnswerInProseTest(unittest.TestCase):
    def test_a_word_of_the_text_is_not_the_yes_button(self):
        out, driver = run({"op": "click_text", "match": "Sí"}, lines=[PROSE])
        self.assertEqual(out["error_code"], "text_not_found", out)
        self.assertEqual(driver.ops("click_xy"), [])

    def test_the_button_beside_that_text_is_the_only_target(self):
        out, driver = run({"op": "click_text", "match": "Sí"}, lines=[PROSE, P.OcrLine("Sí", 300, 120, 20, 18)])
        self.assertTrue(out["ok"], out)
        self.assertEqual(clicked(driver), [(310.0, 129.0)])

    def test_other_words_of_a_sentence_are_still_clickable(self):
        out, _ = run({"op": "click_text", "match": "archivo"}, lines=[PROSE])
        self.assertTrue(out["ok"], out)


LIST_ITEM, LIST_BOX, PANEL, LABEL, FILLER, PUSH_BUTTON = 32, 98, 39, 29, 20, 43
SHOWING = 1 << 25


class Tree(atspi_mod.AtspiClient):
    """The reader over ``{path: (role_id, name, extents, children)}``; no D-Bus."""

    def __init__(self, nodes, listed):
        super().__init__()
        self.nodes, self.listed, self.queries = nodes, listed, 0

    def _connect(self):
        pass

    def find_window(self, window):
        return ("app", "/win")

    def app_name(self, obj):
        return "demo"

    def _collect(self, obj, app, seen, max_nodes=350, *, max_bulk=200):
        self.walked = False
        return [("app", p) for p in self.listed]

    def call(self, o, iface, method, args=None, ms=3000):
        assert method == "GetMatches", method
        self.queries += 1
        below = list(self.nodes[o[1]][3])
        for path in below:  # grows: every descendant, in tree order
            below += self.nodes[path][3]
        return ([("app", p) for p in below if self.nodes[p][0] == LABEL],)

    def many(self, calls, ms=3000):
        self.timed_out = False
        return [self._answer(*c) for c in calls]

    def _answer(self, o, iface, method, args):
        if o[1] == atspi_mod.ROOT[1]:
            return None
        if o[1] == "/win":
            return ((0, 0, 1200, 800),)
        role, name, ext, kids = self.nodes[o[1]]
        if method == "GetRole":
            return (role,)
        if method == "GetState":
            return ([SHOWING, 0],)
        if method == "GetExtents":
            return (ext,)
        prop = args.unpack()[1]
        if prop == "Parent":
            return (("app", next((p for p, n in self.nodes.items() if o[1] in n[3]), "/win")),)
        if prop == "Name":
            return (name,)
        return ("",) if prop == "Description" else (0,)


def sidebar(holder=LIST_BOX):
    """A GTK 3 places sidebar row: nameless, its text three containers down."""
    box = (0, 0, 160, 700)
    return {
        "/list": (holder, "", box, ["/row"]),
        "/row": (LIST_ITEM, "", (0, 40, 160, 36), ["/a"]),
        "/a": (PANEL, "", (0, 40, 160, 36), ["/b"]),
        "/b": (PANEL, "", (14, 40, 130, 36), ["/c"]),
        "/c": (FILLER, "", (14, 40, 130, 36), ["/label", "/eject"]),
        "/label": (LABEL, "Carpeta personal", (40, 40, 100, 36), []),
        "/eject": (PUSH_BUTTON, "", (-2147483648, -2147483648, 1, 1), []),
    }


@unittest.skipIf(atspi_mod.GLib is None, "needs gi")
class ListBoxRowTest(unittest.TestCase):
    def read(self, nodes):
        window = OpaqueAppDriver().windows[0]
        return Tree(nodes, ["/row"]).inspect_window_mapped(window)

    def test_a_nameless_row_is_named_by_its_label_and_clicked_with_the_pointer(self):
        (row,) = self.read(sidebar()).elements
        self.assertEqual((row.role, row.label), ("list item", "Carpeta personal"))
        self.assertTrue(row.attributes["pointer_only"])
        self.assertEqual(row.attributes["click_at"], (90 / 160, 0.5))
        self.assertEqual(row.attributes["extents"], (0, 40, 160, 36))

    def test_a_nameless_item_outside_a_list_box_stays_out(self):
        self.assertEqual(self.read(sidebar(holder=PANEL)).elements, [])

    def test_what_a_button_of_the_row_says_is_not_its_name(self):
        nodes = sidebar()
        nodes["/c"][3].append("/word")
        nodes["/eject"] = (PUSH_BUTTON, "Expulsar", (130, 46, 24, 24), [])
        nodes["/word"] = (LABEL, "Expulsar", (132, 48, 20, 20), [])
        window = OpaqueAppDriver().windows[0]
        rows = Tree(nodes, ["/row", "/eject"]).inspect_window_mapped(window).elements
        self.assertEqual([e.label for e in rows], ["Carpeta personal", "Expulsar"])

    def test_the_named_row_is_still_fresh(self):
        tree = Tree(sidebar(), ["/row"])
        (row,) = tree.inspect_window_mapped(OpaqueAppDriver().windows[0]).elements
        self.assertEqual(tree.verify_fresh(row), (True, ""))


CHECKBOX, RADIO_BUTTON, TREE_ITEM, TABLE_CELL, TABLE, LIST_BOX_ROLE = 7, 44, 91, 56, 55, 98


class RichTree(Tree):
    """``Tree`` that also answers relations, children and attributes, like a real AT-SPI peer."""

    def __init__(self, nodes, listed, relations=None):
        super().__init__(nodes, listed)
        self.relations = relations or {}

    def _answer(self, o, iface, method, args):
        if method == "GetRelationSet":
            target = self.relations.get(o[1])
            return ([(RELATION_LABELLED_BY, [("app", target)])],) if target else ([],)
        if method == "GetChildren":
            return ([("app", p) for p, n in self.nodes.items() if o[1] in n[3]],)
        if method == "GetAttributes":
            return ({},)
        return super()._answer(o, iface, method, args)


RELATION_LABELLED_BY = 2
WINDOW = OpaqueAppDriver().windows[0]


@unittest.skipIf(atspi_mod.GLib is None, "needs gi")
class ListAndMarkNamesTest(unittest.TestCase):
    def read(self, nodes, listed, relations=None):
        return RichTree(nodes, listed, relations).inspect_window_mapped(WINDOW).elements

    def test_a_checkbox_takes_the_label_it_points_to(self):
        nodes = {"/cb": (CHECKBOX, "", (10, 10, 20, 20), []),
                 "/l": (LABEL, "Acepto los términos", (40, 10, 150, 20), [])}
        (cb,) = self.read(nodes, ["/cb"], {"/cb": "/l"})
        self.assertEqual((cb.role, cb.label), ("checkbox", "Acepto los términos"))
        self.assertEqual(cb.attributes["label_from"], "label")

    def test_a_radio_button_takes_a_sibling_label_on_either_side(self):
        for lx in (40, 0):
            with self.subTest(lx=lx):
                nodes = {
                    "/box": (PANEL, "", (0, 0, 260, 80), ["/r", "/l"]),
                    "/r": (RADIO_BUTTON, "", (120, 20, 20, 20), []),
                    "/l": (LABEL, "Opción única", (lx, 20, 100, 20), []),
                }
                (radio,) = self.read(nodes, ["/r"])
                self.assertEqual((radio.role, radio.label), ("radio button", "Opción única"))

    def test_a_checkbox_takes_a_child_label_inside_it(self):
        nodes = {
            "/box": (PANEL, "", (0, 0, 260, 80), ["/cb"]),
            "/cb": (CHECKBOX, "", (10, 20, 160, 24), ["/l"]),
            "/l": (LABEL, "Recordarme", (30, 22, 100, 20), []),
        }
        (cb,) = self.read(nodes, ["/cb"])
        self.assertEqual((cb.role, cb.label), ("checkbox", "Recordarme"))

    def test_a_list_item_takes_a_sibling_label(self):
        nodes = {
            "/list": (LIST_BOX, "", (0, 0, 300, 200), ["/row", "/l"]),
            "/row": (LIST_ITEM, "", (0, 40, 160, 36), []),
            "/l": (LABEL, "Documentos", (170, 40, 90, 36), []),
        }
        (row,) = self.read(nodes, ["/row"])
        self.assertEqual((row.role, row.label), ("list item", "Documentos"))
        self.assertTrue(row.attributes["pointer_only"])

    def test_tree_and_table_rows_take_child_or_labelled_by_labels(self):
        for role in (TREE_ITEM, TABLE_CELL):
            with self.subTest(role=role):
                nodes = {
                    "/table": (TABLE, "", (0, 0, 300, 200), ["/row", "/l"]),
                    "/row": (role, "", (10, 20, 220, 24), []),
                    "/l": (LABEL, "Fila con texto", (30, 22, 120, 20), []),
                }
                (row,) = self.read(nodes, ["/row"])
                self.assertEqual(row.label, "Fila con texto")
                self.assertTrue(row.attributes.get("row_text"))

    def test_a_table_cell_takes_the_label_it_points_to(self):
        nodes = {
            "/table": (TABLE, "", (0, 0, 300, 200), ["/cell"]),
            "/cell": (TABLE_CELL, "", (10, 20, 220, 24), []),
            "/l": (LABEL, "Nombre", (30, 22, 120, 20), []),
        }
        (cell,) = self.read(nodes, ["/cell"], {"/cell": "/l"})
        self.assertEqual(cell.label, "Nombre")
        self.assertEqual(cell.attributes["label_from"], "label")


@unittest.skipIf(atspi_mod.GLib is None, "needs gi")
class TruncatedReadMessageTest(unittest.TestCase):
    def test_a_cut_walk_that_found_nothing_does_not_say_no_controls_exist(self):
        class Cut(Tree):
            def _collect(self, obj, app, seen, max_nodes=350, *, max_bulk=200):
                self.walked, self.bulk_cut, self.cut, self.tree = True, False, True, {}
                return []

        snap = Cut({}, []).inspect_window_mapped(WINDOW)
        self.assertTrue(snap.truncated)
        self.assertEqual(snap.note, atspi_mod.PARTIAL_NOTE)
        self.assertNotIn("no controls exposed", snap.note)

    def test_a_read_that_was_skipped_says_so_in_the_screen_and_the_step(self):
        class Skipped(OpaqueAppDriver):
            def inspect(self, window=None, *, seen_only=True, max_elements=200):
                return Snapshot("", window, [], note="demo did not answer within 1.5s; skipped")

        for mode in ("structured", "auto"):
            with self.subTest(mode=mode):
                out = make_runner(Skipped()).run(
                    [{"op": "focus", "window": T3_ID}, {"op": "read_screen", "mode": mode}],
                    return_image="never")
                self.assertIn("skipped", out["steps"][1]["message"])
                self.assertNotIn("0 accessible elements", out["steps"][1]["message"])
                if mode == "structured":
                    self.assertIn("skipped", out["screen_text"])

    def test_a_missing_click_reports_that_controls_were_not_read(self):
        class Skipped(OpaqueAppDriver):
            def inspect(self, window=None, *, seen_only=True, max_elements=200):
                return Snapshot("", window, [], note="demo did not answer within 1.5s; skipped")

        out = make_runner(Skipped()).run(
            [{"op": "focus", "window": T3_ID}, {"op": "click_text", "match": "Zzz"}],
            return_image="never")
        self.assertEqual(out["error_code"], "text_not_found")
        self.assertIn("skipped", out["steps"][1]["message"])

    def test_the_fallback_note_does_not_blame_a_partial_or_slow_read_on_the_app(self):
        for why in ("partial: the window is too big to read whole; some controls are missing",
                    "demo answered slowly; result may be partial"):
            with self.subTest(why=why):
                note = CaptureMessageTest.fallback_note(self, why)
                self.assertNotIn("did not expose", note)
                self.assertIn(why, note)


class PressFailureMessageTest(unittest.TestCase):
    def test_a_pointer_press_that_fails_says_which_control_failed(self):
        class Driver:
            reports_modal = False

            def list_windows(self):
                return [WINDOW]

            def verify_element_fresh(self, element):
                return True, ""

            def focus_window(self, window_id):
                return ActionResult(True, "focus_window")

            def click_xy(self, x, y, **kw):
                return ActionResult(False, "click_xy", code="pointer_failed", message="XTest refused")

        engine = KesselEngine(Driver())
        g = (10.0, 20.0, 100.0, 30.0)
        el = Element(1, "list item", "Acepto", rect=Rect(*g, global_rect=g),
                     attributes={"pointer_only": True, "click_at": (0.5, 0.5)})
        snap = engine.snapshots.register(Snapshot("s", WINDOW, [el]))
        res = engine.press(0, snapshot_id=snap.snapshot_id, delivery_mode="foreground")
        self.assertFalse(res.ok)
        self.assertEqual((res.action, res.code), ("press", "pointer_failed"))
        self.assertIn("'Acepto'", res.message)
        self.assertIn("XTest refused", res.message)


class CaptureMessageTest(unittest.TestCase):
    def test_a_screenshot_does_not_say_the_window_has_no_controls(self):
        server = McpServer(KesselEngine(OpaqueAppDriver()), sleep_fn=lambda _: None)
        result = _call_tool(server, "kessel_capture", {"window": T3_ID})
        text = result["content"][0]["text"]
        self.assertNotIn("no accessible controls", text)
        self.assertIn("controls were not read", text)

    def test_an_inspect_that_found_none_still_says_so(self):
        server = McpServer(KesselEngine(OpaqueAppDriver()), sleep_fn=lambda _: None)
        text = _call_tool(server, "kessel_inspect", {"window": T3_ID})["content"][0]["text"]
        self.assertIn("opaque_ui: no accessible controls", text)

    def fallback_note(self, why):
        driver = OpaqueAppDriver()
        png = base64.b64encode(b"PNG:home").decode()
        with mock.patch.object(driver, "inspect", lambda *a, **kw: Snapshot("", None, [], note=why)), \
                mock.patch.object(driver, "capture_visual", lambda *a, **kw: Snapshot("", None, [], image_b64=png)):
            return KesselEngine(driver).inspect(T3_ID).note

    def test_the_fallback_note_blames_the_app_only_when_it_exposed_nothing(self):
        self.assertEqual(self.fallback_note("no controls exposed by AT-SPI").split(" no controls")[0],
                         VISUAL_FALLBACK_NOTE)
        note = self.fallback_note("window not found in the AT-SPI tree")
        self.assertNotIn("did not expose", note)
        self.assertIn("window not found in the AT-SPI tree", note)


if __name__ == "__main__":
    unittest.main()
