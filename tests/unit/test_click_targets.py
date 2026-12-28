"""click_text must never report OK after acting on a different control than the one asked for.

Each case reproduces a failure seen in the live QA sweep on XFCE (xed, Thunar, calculator, settings).
"""

from __future__ import annotations

import types
import unittest

from kessel import perception as P
from kessel.adapters.mcp.runner import normalize_text
from kessel.core.types import Element, Rect
from tests.unit.test_mtp_runner import ORIGIN, T3_ID, OpaqueAppDriver, make_runner
from tests.unit.test_perception import TSV_HEADER, tsv_row

# xed's menubar as tesseract reports it: one line, one box per word (line centre = 276,16).
MENUBAR = (("Archivo", 10, 52), ("Editar", 80, 46), ("Ver", 143, 28), ("Buscar", 189, 50),
           ("Herramientas", 257, 96), ("Documentos", 371, 90), ("Ayuda", 479, 63))


def menubar_tsv() -> str:
    rows = [tsv_row(1, 1, 1, i, left, 8, width, 16, 95, word) for i, (word, left, width) in enumerate(MENUBAR, 1)]
    return "\n".join([TSV_HEADER, *rows])


def ocr(lines):
    """Real kessel.perception matching over a fixed OCR result."""
    fns = {name: getattr(P, name) for name in ("find_text_match", "find_text_matches") if hasattr(P, name)}
    return types.SimpleNamespace(ocr_png=lambda png: (lines, "tesseract"), **fns)


def run(*steps, lines=(), elements=None):
    driver = OpaqueAppDriver(elements=elements)
    out = make_runner(driver, perception=ocr(list(lines))).run([{"op": "focus", "window": T3_ID}, *steps])
    return out, driver


def clicked(driver):
    return [(x - ORIGIN[0], y - ORIGIN[1]) for _, x, y in driver.ops("click_xy")]


class OcrWordTargetTest(unittest.TestCase):
    def test_menubar_word_is_clicked_not_the_line_centre(self):
        lines = P._parse_tesseract_tsv(menubar_tsv(), 0.4)
        out, driver = run({"op": "click_text", "match": "Ayuda"}, lines=lines)
        self.assertTrue(out["ok"], out)
        self.assertEqual(clicked(driver), [(510.5, 16.0)])
        self.assertEqual(out["steps"][1]["message"], "clicked 'Ayuda' at (510.5,16) (ocr)")

    def test_line_without_word_boxes_still_aims_inside_the_matched_words(self):
        out, driver = run({"op": "click_text", "match": "Ayuda"},
                          lines=[P.OcrLine("Archivo Editar Ayuda", 0, 0, 200, 10)])
        self.assertTrue(out["ok"], out)
        self.assertEqual(clicked(driver), [(175.0, 5.0)])

    def test_fragment_of_a_longer_label_is_not_a_match(self):
        lines = [P.OcrLine("Gestor de", 220, 60, 56, 16), P.OcrLine("Gestor de ventanas", 400, 60, 110, 16)]
        out, driver = run({"op": "click_text", "match": "Gestor de energía"}, lines=lines)
        self.assertEqual(out["error_code"], "text_not_found", out)
        self.assertEqual(clicked(driver), [])

    def test_one_word_is_one_target(self):
        for text, query in (("Bananarama", "ana"), ("barbarbar", "barb"), ("Abri x", "abrir")):
            with self.subTest(text=text):
                self.assertLessEqual(len(P.find_text_matches([P.OcrLine(text, 0, 0, 90, 10)], query)), 1)

    def test_tied_ocr_hits_are_reported_not_guessed(self):
        lines = [P.OcrLine("Aceptar", 10, 10, 60, 10), P.OcrLine("Aceptar", 10, 90, 60, 10)]
        out, driver = run({"op": "click_text", "match": "Aceptar"}, lines=lines)
        self.assertEqual(out["error_code"], "ambiguous_match", out)
        message = out["steps"][1]["message"]
        self.assertIn("'Aceptar' at 10,10 60x10", message)
        self.assertIn("'Aceptar' at 10,90 60x10", message)
        self.assertEqual(clicked(driver), [])

        out, driver = run({"op": "click_text", "match": "Aceptar", "nth": 2}, lines=lines)
        self.assertTrue(out["ok"], out)
        self.assertEqual(clicked(driver), [(40.0, 95.0)])


class StructuredTargetTest(unittest.TestCase):
    THUNAR = ("Atrás", "Adelante", "Abrir la carpeta superior", "Carpeta personal")

    def elements(self, *labels):
        return [Element(0, "push button", label) for label in labels]

    def test_short_query_never_matches_inside_a_word(self):
        out, driver = run({"op": "read_screen", "mode": "structured"}, {"op": "click_text", "match": "Ir"},
                          lines=[P.OcrLine("Ir", 187, 8, 13, 14)], elements=self.elements(*self.THUNAR))
        self.assertTrue(out["ok"], out)
        self.assertEqual(driver.ops("press"), [])
        self.assertEqual(out["steps"][2]["message"], "clicked 'Ir' at (193.5,15) (ocr)")

    def test_whole_word_beats_prefix_and_substring(self):
        out, _ = run({"op": "read_screen", "mode": "structured"}, {"op": "click_text", "match": "carpeta"},
                     elements=self.elements("Carpetas", "Abrir la carpeta", "Subcarpeta"))
        self.assertEqual(out["steps"][2]["message"], "pressed [1] 'Abrir la carpeta' (structured)", out)

    def test_tied_controls_are_reported_not_guessed(self):
        elements = self.elements("Copiar ruta", "Copiar archivo")
        out, driver = run({"op": "read_screen", "mode": "structured"}, {"op": "click_text", "match": "Copiar"},
                          elements=elements)
        self.assertEqual(out["error_code"], "ambiguous_match", out)
        self.assertIn("'Copiar ruta'", out["steps"][2]["message"])
        self.assertIn("'Copiar archivo'", out["steps"][2]["message"])
        self.assertEqual(driver.ops("press"), [])

    def test_single_symbol_buttons_are_pressed_exactly(self):
        for symbol in ("×", "÷", "=", "+", "−", "%"):
            with self.subTest(symbol=symbol):
                self.assertTrue(normalize_text(symbol))
                out, _ = run({"op": "read_screen", "mode": "structured"}, {"op": "click_text", "match": symbol},
                             elements=self.elements("7", "×", "÷", "=", "+", "−", "%", "6"))
                self.assertTrue(out["ok"], out)
                self.assertIn(f"'{symbol}' (structured)", out["steps"][2]["message"])

    def test_symbol_text_assertions_check_the_symbol(self):
        out, _ = run({"op": "assert_text", "contains": "="}, lines=[P.OcrLine("7 × 6", 0, 0, 50, 10)])
        self.assertEqual(out["error_code"], "assertion_failed", out)
        out, _ = run({"op": "assert_text", "contains": "×"}, lines=[P.OcrLine("7 × 6", 0, 0, 50, 10)])
        self.assertTrue(out["ok"], out)


if __name__ == "__main__":
    unittest.main()


class DataLossRiskTest(unittest.TestCase):
    """T24: discarding or overwriting asks first. T31a: selecting a file with a risky word in its name does not."""

    OVERWRITE = (P.OcrLine("Ya existe un archivo llamado «lista.txt». ¿Quiere", 150, 10, 420, 16),
                 P.OcrLine("Cancelar", 120, 115, 70, 16), P.OcrLine("Reemplazar", 420, 115, 80, 16))
    FIND_BAR = (P.OcrLine("Buscar:", 130, 380, 60, 16), P.OcrLine("Reemplazar", 380, 430, 80, 16),
                P.OcrLine("Reemplazar todo", 500, 430, 115, 16))

    def click(self, match, lines=(), elements=None, *, dialog=False, mode="ocr", **step):
        driver = OpaqueAppDriver(elements=elements)
        driver.reports_modal = True
        press = driver.press  # the mock does not record presses
        driver.press = lambda el, **kw: driver.calls.append(("press", el.label)) or press(el, **kw)
        if dialog:
            driver.windows[0].title, driver.windows[0].modal = "", True
        read = [{"op": "read_screen", "mode": "structured"}] if mode == "structured" else []
        out = make_runner(driver, perception=ocr(list(lines))).run(
            [{"op": "focus", "window": T3_ID}, *read, {"op": "click_text", "match": match, **step}])
        return out, driver

    def acted(self, driver):
        return len(driver.ops("click_xy")) + len(driver.ops("press"))

    def assert_asks(self, match, lines=(), elements=None, **kw):
        out, driver = self.click(match, lines, elements, **kw)
        self.assertEqual(out["error_code"], "confirmation_required", (match, out["steps"]))
        self.assertEqual(self.acted(driver), 0)
        out, driver = self.click(match, lines, elements, confirmed=True, **kw)
        self.assertTrue(out["ok"], out["steps"])
        self.assertEqual(self.acted(driver), 1)

    def assert_clicks(self, match, lines=(), elements=None, **kw):
        out, driver = self.click(match, lines, elements, **kw)
        self.assertTrue(out["ok"], (match, out["steps"]))
        self.assertEqual(self.acted(driver), 1)

    def test_replace_in_the_overwrite_dialog_asks(self):
        self.assert_asks("Reemplazar", self.OVERWRITE, dialog=True)
        buttons = [Element(0, "push button", "Cancelar"), Element(0, "push button", "Reemplazar todo"),
                   Element(0, "push button", "Reemplazar")]
        for match in ("Reemplazar", "Reemplazar todo"):
            self.assert_asks(match, elements=buttons, dialog=True, mode="structured")

    def test_replace_in_the_find_bar_and_the_find_dialog_does_not_ask(self):
        for match in ("Reemplazar todo", "Reemplazar"):
            self.assert_clicks(match, self.FIND_BAR)
            self.assert_clicks(match, self.FIND_BAR, dialog=True)
            buttons = [Element(0, "push button", "Buscar todo"), Element(0, "push button", "Reemplazar"),
                       Element(0, "push button", "Reemplazar todo")]
            self.assert_clicks(match, elements=buttons, dialog=True, mode="structured")

    def test_discard_buttons_ask(self):
        for label in ("Cerrar sin guardar", "No guardar", "Don't Save"):
            self.assert_asks(label, [P.OcrLine(label, 100, 100, 130, 16)], dialog=True)
            self.assert_asks(label, elements=[Element(0, "push button", label)], dialog=True, mode="structured")
        buttons = [Element(0, "push button", t) for t in ("No guardar", "Cancelar", "Guardar")]
        for label in ("Guardar", "Cancelar"):
            self.assert_clicks(label, elements=buttons, dialog=True, mode="structured")

    def test_selecting_a_file_named_with_a_risky_word_does_not_ask(self):
        for name in ("borrar.txt", "delete-me.pdf"):
            self.assert_clicks(name, [P.OcrLine(name, 500, 150, 70, 16)])
            for role in ("table cell", "icon"):
                rect = Rect(0, 0, 10, 10, global_rect=(ORIGIN[0] + 10.0, ORIGIN[1] + 10.0, 60.0, 20.0))
                self.assert_clicks(name, elements=[Element(0, role, name, rect=rect)], mode="structured")
            self.assert_clicks(name, elements=[Element(0, "list item", name)], mode="structured")

    def test_a_button_that_deletes_a_named_file_still_asks(self):
        for match in ("Eliminar informe.txt", "informe.txt"):
            self.assert_asks(match, [P.OcrLine("Eliminar informe.txt", 100, 100, 150, 16)])
            self.assert_asks(match, elements=[Element(0, "menu item", "Eliminar informe.txt")], mode="structured")
