"""click_text / failed text search latency: no redundant structured rereads or OCR passes."""

from __future__ import annotations

import hashlib
import threading
import time
import unittest
from unittest import mock

from kessel import perception as P
from kessel.adapters.mcp.runner import default_find_text_matches
from kessel.core.types import Element
from tests.unit.test_mtp_runner import (
    ORIGIN, T3_ID, FakePerception, MaximizeDriver, OpaqueAppDriver, make_runner)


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


class SlowFallbackPerception(FakePerception):
    """Simulates slow fallback engines; counts invocations safely from worker threads."""

    def __init__(self, handler):
        super().__init__()
        self.handler = handler
        self.calls: list[str] = []
        self._lock = threading.Lock()

    def ocr_png(self, png_bytes, engine=None):
        if engine is None:
            return [_line("Otra")], "tesseract"
        with self._lock:
            self.calls.append(engine)
        return self.handler(engine)

    def find_text_matches(self, lines, query):
        return default_find_text_matches(lines, query)


def _fallback_runner(handler):
    runner = make_runner(OpaqueAppDriver(screen="home"), perception=SlowFallbackPerception(handler))
    runner.ctx.last_png_bytes = b"frame"
    return runner


class ConcurrentFallbackTest(unittest.TestCase):
    def test_two_slow_fallback_engines_overlap_and_both_results_are_cached(self):
        def handler(engine):
            time.sleep(0.1)
            x = 40 if engine == "rapidocr" else 70
            return [_line("Guardar", x, 50)], engine

        runner = _fallback_runner(handler)
        perception = runner.perception
        t0 = time.monotonic()
        hits = runner._find_with_fallback("Guardar")
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 0.18, f"fallback ran sequentially ({elapsed:.3f}s)")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["x"], 40.0)
        self.assertEqual(perception.calls, ["rapidocr", "tesseract_x2"])
        digest = hashlib.blake2b(b"frame", digest_size=16).digest()
        for engine in ("rapidocr", "tesseract_x2"):
            entry = runner.ctx.ocr_cache[(digest, engine)]
            self.assertEqual(entry[1], engine)
            self.assertEqual(entry[0][0]["text"], "Guardar")

    def test_rapidocr_wins_even_when_tesseract_x2_finishes_first(self):
        def handler(engine):
            time.sleep(0.02 if engine == "tesseract_x2" else 0.08)
            x = 70 if engine == "tesseract_x2" else 40
            return [_line("Guardar", x, 50)], engine

        runner = _fallback_runner(handler)
        hits = runner._find_with_fallback("Guardar")
        self.assertEqual(hits[0]["x"], 40.0)  # deterministic priority, not completion order
        self.assertEqual(set(runner.perception.calls), {"rapidocr", "tesseract_x2"})

    def test_concurrent_ocr_cache_writes_preserve_both_engines_and_reuse_them(self):
        def handler(engine):
            return [_line("Guardar" if engine == "rapidocr" else "Guardar \u00b7", 40, 50)], engine

        runner = _fallback_runner(handler)
        barrier = threading.Barrier(2)

        def run(engine):
            barrier.wait()
            runner._ocr(b"frame", engine=engine)

        threads = [threading.Thread(target=run, args=(engine,)) for engine in ("rapidocr", "tesseract_x2")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        digest = hashlib.blake2b(b"frame", digest_size=16).digest()
        self.assertEqual(runner.ctx.ocr_cache[(digest, "rapidocr")][1], "rapidocr")
        self.assertEqual(runner.ctx.ocr_cache[(digest, "tesseract_x2")][1], "tesseract_x2")
        runner.ctx.last_ocr_lines, runner.ctx.last_ocr_raw = [], []
        runner.perception.calls.clear()
        hits = runner._find_with_fallback("Guardar")
        self.assertEqual(hits[0]["x"], 40.0)
        self.assertEqual(runner.perception.calls, [])  # both cached engines were reused without re-running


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


RICH_LINES = [
    _line("Nuevo", 20, 30),
    _line("Abrir", 20, 60),
    _line("Guardar como", 20, 90),
]


class TimedRichPerception(FakePerception):
    """Simulated latency per OCR engine, with rich realistic lines so plain-word searches can be judged."""

    def __init__(self, responses):
        super().__init__()
        self.responses = responses
        self.ocr_calls: list[str | None] = []
        self._lock = threading.Lock()

    def ocr_png(self, png_bytes, engine=None):
        key = engine or "auto"
        with self._lock:
            self.ocr_calls.append(engine)
        lines, used, delay = self.responses.get(key, self.responses["auto"])
        if delay:
            time.sleep(delay)
        return [dict(line) for line in lines], used

    def find_text_matches(self, lines, query):
        return default_find_text_matches(lines, query)


class FailedSearchMetricsTest(unittest.TestCase):
    """Exact captures, OCR passes and simulated latency on a failed click_text search: BEFORE vs AFTER."""

    def _run(self, match, *, auto_used="tesseract", rapid_lines=None, x2_lines=None, x2_delay=0.35):
        driver = OpaqueAppDriver(elements=[Element(0, "push button", label)
                                           for label in ("Nuevo", "Abrir", "Guardar", "Ayuda")])
        perception = TimedRichPerception({
            "auto": (RICH_LINES, auto_used, 0.01),
            "rapidocr": (RICH_LINES if rapid_lines is None else rapid_lines, "rapidocr", 0.01),
            "tesseract_x2": (RICH_LINES if x2_lines is None else x2_lines, "tesseract_x2", x2_delay),
        })
        inspected = []
        runner = make_runner(driver, perception=perception)
        real_inspect = runner.engine.inspect
        runner.engine.inspect = lambda *a, **kw: inspected.append(1) or real_inspect(*a, **kw)
        start = time.monotonic()
        out = runner.run([{"op": "focus", "window": T3_ID},
                          {"op": "read_screen", "mode": "structured"},
                          {"op": "click_text", "match": match}], return_image="never")
        elapsed = time.monotonic() - start
        return out, driver, perception, inspected, elapsed

    def test_failed_plain_search_metrics_before_vs_after(self):
        # AFTER: the screen was clearly read and the query is plain ASCII words: RapidOCR alone, no enlarged
        # tesseract pass -> 1 capture, 1 inspect, 2 OCR passes, simulated latency ~0.02 s instead of ~0.36 s.
        after, driver_after, perception_after, inspected_after, elapsed_after = self._run("NonExistent")
        self.assertEqual(after["error_code"], "text_not_found")
        self.assertEqual(driver_after.captures, 1)
        self.assertEqual(len(inspected_after), 1)
        self.assertEqual(len(perception_after.ocr_calls), 2)
        self.assertEqual(perception_after.ocr_calls, [None, "rapidocr"])

        # BEFORE-equivalent path: a query with a digit/symbol still needs tesseract_x2 (tiny numbers/units),
        # so it pays 3 OCR passes and its simulated latency; everything else is identical.
        before, driver_before, perception_before, inspected_before, elapsed_before = self._run("NonExistent 5")
        self.assertEqual(before["error_code"], "text_not_found")
        self.assertEqual(driver_before.captures, 1)
        self.assertEqual(len(inspected_before), 1)
        self.assertEqual(len(perception_before.ocr_calls), 3)
        self.assertEqual(perception_before.ocr_calls, [None, "rapidocr", "tesseract_x2"])

        self.assertLess(elapsed_after, 0.25, f"plain miss took {elapsed_after:.3f}s")
        self.assertGreater(elapsed_before, 0.30, f"enlarged fallback miss took {elapsed_before:.3f}s")
        self.assertGreater(elapsed_before, elapsed_after + 0.20)

    def test_plain_words_already_scanned_by_rapidocr_skip_the_enlarged_pass(self):
        out, driver, perception, _, elapsed = self._run("NonExistent", auto_used="rapidocr")
        self.assertEqual(out["error_code"], "text_not_found")
        self.assertEqual(driver.captures, 1)
        self.assertEqual(perception.ocr_calls, [None])  # no tesseract_x2 on the same frame
        self.assertLess(elapsed, 0.25)

    def test_enlarged_pass_still_runs_for_tiny_numbers_and_units(self):
        found = [*RICH_LINES, _line("15 %", 40, 50)]
        out, driver, perception, _, _ = self._run("15 %", x2_lines=found, x2_delay=0.01)
        self.assertTrue(out["ok"], out)
        self.assertEqual(perception.ocr_calls, [None, "rapidocr", "tesseract_x2"])
        self.assertEqual(len(driver.ops("click_xy")), 1)
        self.assertEqual(driver.ops("click_xy")[0][2], ORIGIN[1] + 60.0)
        # A short unit token is also kept on the enlarged path even with a rich screen.
        found_unit = [*RICH_LINES, _line("15 mm", 40, 50)]
        out, _, perception, _, _ = self._run("mm", x2_lines=found_unit, x2_delay=0.01)
        self.assertTrue(out["ok"], out)
        self.assertIn("tesseract_x2", perception.ocr_calls)

    def test_sparse_rapidocr_miss_still_falls_through_to_enlarged_tesseract(self):
        found = [*RICH_LINES, _line("NonExistent", 40, 50)]
        out, _, perception, _, _ = self._run("NonExistent", rapid_lines=[_line("Otra")], x2_lines=found,
                                             x2_delay=0.01)
        self.assertTrue(out["ok"], out)
        self.assertEqual(perception.ocr_calls, [None, "rapidocr", "tesseract_x2"])


class OcrReuseAndMaximizeTest(unittest.TestCase):
    def test_wait_text_does_not_capture_twice_to_check_ocr(self):
        driver = OpaqueAppDriver(elements=[Element(0, "push button", label)
                                           for label in ("Nuevo", "Abrir", "Guardar", "Ayuda")])
        perception = TimedRichPerception({
            "auto": ([_line("Found target", 20, 30)], "tesseract", 0.0),
        })
        runner = make_runner(driver, perception=perception)
        clock = type("Clock", (), {"t": 0.0,
                                   "now": lambda self: self.t,
                                   "sleep": lambda self, s: setattr(self, "t", self.t + s)})()
        runner._clock, runner._sleep = clock.now, clock.sleep
        out = runner.run([{"op": "focus", "window": T3_ID},
                          {"op": "wait_text", "contains": "Found target", "mode": "auto",
                           "timeout_s": 5.0, "poll_ms": 400}], return_image="never")
        self.assertTrue(out["ok"], out)
        self.assertEqual(driver.captures, 1)  # one frame: the capture reused for the OCR check
        self.assertEqual(perception.ocr_calls, [None])

    def test_ocr_only_narrow_miss_does_not_trigger_maximize_retry(self):
        driver = MaximizeDriver()  # narrow tiled window with a working toggle_maximize
        perception = TimedRichPerception({
            "auto": (RICH_LINES, "tesseract", 0.0),
            "rapidocr": (RICH_LINES, "rapidocr", 0.0),
            "tesseract_x2": (RICH_LINES, "tesseract_x2", 0.0),
        })
        out = make_runner(driver, perception=perception).run(
            [{"op": "focus", "window": T3_ID}, {"op": "click_text", "match": "NonExistent"}],
            return_image="never")
        self.assertEqual(out["error_code"], "text_not_found")
        self.assertEqual(driver.ops("toggle_maximize"), [])
        self.assertEqual(driver.captures, 1)

    def test_fresh_ocr_frame_with_no_lines_is_not_recaptured_by_click_text(self):
        driver = OpaqueAppDriver(screen="blank")
        perception = TimedRichPerception({
            "auto": ([], "tesseract", 0.0),
            "rapidocr": ([], "rapidocr", 0.0),
            "tesseract_x2": ([], "tesseract_x2", 0.0),
        })
        out = make_runner(driver, perception=perception).run(
            [{"op": "focus", "window": T3_ID}, {"op": "read_screen", "mode": "ocr"},
             {"op": "click_text", "match": "NonExistent"}], return_image="never")
        self.assertEqual(out["error_code"], "text_not_found")
        self.assertEqual(driver.captures, 1)  # the fresh read's blank-OCR frame is reused, not re-shot


if __name__ == "__main__":
    unittest.main()
