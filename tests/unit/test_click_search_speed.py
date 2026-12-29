"""click_text / failed text search latency: no redundant structured rereads or OCR passes."""

from __future__ import annotations

import unittest
from unittest import mock

from kessel import perception as P
from kessel.adapters.mcp.runner import default_find_text_matches
from kessel.core.types import Element
from tests.unit.test_mtp_runner import ORIGIN, T3_ID, FakePerception, OpaqueAppDriver, make_runner


def _line(text: str, x: float = 10, y: float = 10) -> dict:
    return {"text": text, "x": x, "y": y, "w": 80.0, "h": 20.0}


class CountingPerception(FakePerception):
    """Records every OCR engine call; default auto mode is simulated as having used ``used_engine``."""

    def __init__(self, used_engine: str, *, found_by: str | None = None) -> None:
        super().__init__()
        self.used_engine = used_engine
        self.found_by = found_by
        self.ocr_calls: list[str | None] = []

    def ocr_png(self, png_bytes, engine=None):
        self.ocr_calls.append(engine)
        if self.found_by is not None and engine == self.found_by:
            return [_line("Guardar", 40, 50)], engine
        if engine is None:
            return [_line("Otra")], self.used_engine
        return [_line("Otra")], engine

    def find_text_matches(self, lines, query):
        return default_find_text_matches(lines, query)


class RereadReuseTest(unittest.TestCase):
    def test_failed_search_with_fresh_snapshot_does_not_reread_controls(self):
        elements = [Element(0, "push button", label) for label in ("Nuevo", "Abrir", "Guardar", "Ayuda")]
        driver = OpaqueAppDriver(elements=elements)
        perception = CountingPerception("tesseract")
        inspected = []
        runner = make_runner(driver, perception=perception)
        real_inspect = runner.engine.inspect
        runner.engine.inspect = lambda *a, **kw: inspected.append(1) or real_inspect(*a, **kw)

        out = runner.run([{"op": "focus", "window": T3_ID},
                          {"op": "read_screen", "mode": "structured"},
                          {"op": "click_text", "match": "No existe"}], return_image="never")
        self.assertEqual(out["error_code"], "text_not_found")
        self.assertEqual(len(inspected), 1)  # only the first read; the OCR miss does not re-inspect
        self.assertEqual(driver.captures, 1)  # one visual capture is still needed for OCR
        self.assertEqual(perception.ocr_calls, [None, "rapidocr", "tesseract_x2"])

    def test_multiple_ocr_hits_with_fresh_snapshot_do_not_reread_controls(self):
        driver = OpaqueAppDriver(elements=[])
        perception = CountingPerception("tesseract")
        perception.ocr_png = lambda png: ([
            {"text": "(E) Guardar como...", "x": 10, "y": 130, "w": 130.0, "h": 20.0},
            {"text": "Guardar como plantilla...", "x": 34, "y": 185, "w": 150.0, "h": 20.0},
        ], "tesseract")
        inspected = []
        runner = make_runner(driver, perception=perception)
        real_inspect = runner.engine.inspect
        runner.engine.inspect = lambda *a, **kw: inspected.append(1) or real_inspect(*a, **kw)

        out = runner.run([{"op": "focus", "window": T3_ID},
                          {"op": "read_screen", "mode": "structured"},
                          {"op": "click_text", "match": "Guardar como..."}], return_image="never")
        self.assertEqual(out["error_code"], "ambiguous_match")
        self.assertEqual(len(inspected), 1)  # no structured read just to disambiguate cached OCR lines
        self.assertEqual(driver.captures, 2)  # OCR search + the failure view of ambiguous_match


class OcrEngineDedupeTest(unittest.TestCase):
    def test_successful_click_text_skips_repeating_the_engine_auto_already_used(self):
        driver = OpaqueAppDriver(screen="home")
        perception = CountingPerception("rapidocr", found_by="tesseract_x2")
        out = make_runner(driver, perception=perception).run(
            [{"op": "focus", "window": T3_ID}, {"op": "click_text", "match": "Guardar"}],
            return_image="never")
        self.assertTrue(out["ok"], out)
        self.assertEqual(perception.ocr_calls, [None, "tesseract_x2"])  # not rapidocr a second time
        self.assertEqual(len(driver.ops("click_xy")), 1)
        self.assertEqual(driver.ops("click_xy")[0][1:3], (ORIGIN[0] + 80.0, ORIGIN[1] + 60.0))
        self.assertEqual(driver.captures, 1)

    def test_failed_search_skips_repeating_the_engine_auto_already_used(self):
        driver = OpaqueAppDriver(screen="home")
        perception = CountingPerception("rapidocr")
        out = make_runner(driver, perception=perception).run(
            [{"op": "focus", "window": T3_ID}, {"op": "click_text", "match": "No existe"}],
            return_image="never")
        self.assertEqual(out["error_code"], "text_not_found")
        self.assertEqual(perception.ocr_calls, [None, "tesseract_x2"])
        self.assertEqual(driver.captures, 1)

    def test_fresh_ocr_read_is_reused_by_click_text_without_another_capture(self):
        driver = OpaqueAppDriver(screen="home")
        perception = CountingPerception("tesseract")
        perception.ocr_png = lambda png: ([_line("New chat", 20, 30), _line("Ask anything", 100, 700)],
                                          "tesseract")
        out = make_runner(driver, perception=perception).run(
            [{"op": "focus", "window": T3_ID}, {"op": "read_screen", "mode": "ocr"},
             {"op": "click_text", "match": "Ask anything"}], return_image="never")
        self.assertTrue(out["ok"], out)
        self.assertEqual(driver.captures, 1)  # shared between the read and the click
        self.assertEqual(len(driver.ops("click_xy")), 1)


class ColouredFillReuseTest(unittest.TestCase):
    def test_tesseract_x2_fallback_reuses_the_coloured_scan_of_the_same_frame(self):
        calls = []
        line = P.OcrLine("Listo", 10, 10, 40, 12, 0.95)

        def coloured(png_bytes, tesseract_bin):
            calls.append(1)
            return [(line, (0, 0, 50, 30))]

        png = b"speed-test-frame-png"
        with mock.patch.object(P, "_ocr_coloured", coloured), \
                mock.patch.object(P, "_ocr_tesseract_raw", return_value=[]), \
                mock.patch.object(P, "_enlarged", lambda data: data):
            first, _ = P.ocr_png(png, engine="tesseract")
            second, _ = P.ocr_png(png, engine="tesseract_x2")
        self.assertEqual(len(calls), 1)  # the coloured rectangles are read once per frame
        self.assertEqual([l.text for l in first], ["Listo"])
        self.assertEqual([l.text for l in second], ["Listo"])


if __name__ == "__main__":
    unittest.main()
