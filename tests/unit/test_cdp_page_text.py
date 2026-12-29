"""CDP page text: the client read, the engine cascade and the runner's text ops (no network, no browser)."""

from __future__ import annotations

import unittest
from unittest import mock

from kessel.adapters.mcp.runner import MtpRunner
from kessel.core.cdp import CdpClient, CdpConfig
from kessel.core.types import Window
from tests.unit.test_cdp import MockCdpServer, TempEnvCase, js_value
from tests.unit.test_cdp_integration import (
    BRAVE,
    KITTY,
    RecordingPerception,
    make_cdp,
    make_engine,
)

ARTICLE = ["Alan Turing", "Alan Mathison Turing (23 June 1912 – 7 June 1954) was an English mathematician."]
WIN = Window("w1", 1, "brave-browser", "Alan Turing - Wikipedia - Brave")


class ClientPageTextTests(TempEnvCase):
    def setUp(self) -> None:
        super().setUp()
        self.srv = MockCdpServer().start()
        self.addCleanup(self.srv.stop)
        self.srv.targets = [self._target("T1", "Alan Turing - Wikipedia"), self._target("T2", "Docs")]
        self.client = CdpClient(config=CdpConfig(enabled=True, port=self.srv.port))
        self.pages: list[dict] = [{"hidden": False, "texts": ARTICLE}]
        self.srv.on_command = lambda method, params, send: js_value(
            self.pages.pop(0) if len(self.pages) > 1 else self.pages[0])

    def _target(self, tid: str, title: str) -> dict:
        return {"id": tid, "type": "page", "title": title, "url": "https://x.example/",
                "webSocketDebuggerUrl": self.srv.ws_url(tid)}

    def test_returns_paragraphs_with_one_read_only_evaluate(self) -> None:
        self.assertEqual(self.client.page_texts(WIN), ARTICLE)
        self.assertEqual([m for m, _ in self.srv.commands], ["Runtime.evaluate"])
        script = self.srv.commands[0][1]["expression"]
        self.assertTrue(script.startswith("/*kessel:page-text*/"))
        for touching in (".click(", ".focus(", "scrollIntoView", "setAttribute", ".value="):
            self.assertNotIn(touching, script)
        self.assertNotIn("userGesture", self.srv.commands[0][1])

    def test_disabled_or_non_browser_makes_no_request(self) -> None:
        off = CdpClient(config=CdpConfig(enabled=False, port=self.srv.port))
        self.assertIsNone(off.page_texts(WIN))
        self.assertIsNone(self.client.page_texts(KITTY))
        self.assertEqual(self.srv.http_paths, [])

    def test_read_but_empty_is_not_the_same_as_unreadable(self) -> None:
        self.pages = [{"hidden": False, "texts": []}]
        self.assertEqual(self.client.page_texts(WIN), [])

    def test_unreadable_is_none(self) -> None:
        self.assertIsNone(CdpClient(config=CdpConfig(enabled=True, port=1)).page_texts(WIN))
        self.assertIsNone(self.client.page_texts(Window("1", 1, "brave", "Nothing Alike - Brave")))
        self.srv.on_command = lambda *a: {"exceptionDetails": {"text": "boom"}}
        self.assertIsNone(self.client.page_texts(WIN))

    def test_same_title_picks_the_tab_on_screen(self) -> None:
        self.srv.targets = [self._target("T1", "Alan Turing - Wikipedia"),
                            self._target("T2", "Alan Turing - Wikipedia")]
        self.pages = [{"hidden": True, "texts": ["background"]}, {"hidden": False, "texts": ["front"]}]
        self.assertEqual(self.client.page_texts(WIN), ["front"])

    def test_window_nobody_sees_still_reads(self) -> None:
        self.pages = [{"hidden": True, "texts": ARTICLE}]
        self.assertEqual(self.client.page_texts(WIN), ARTICLE)


def with_page(cdp: CdpClient, *reads: list[str] | None) -> CdpClient:
    """Successive page reads; the last one repeats."""
    queue = list(reads)
    cdp.page_texts = mock.Mock(side_effect=lambda window: queue.pop(0) if len(queue) > 1 else queue[0])
    return cdp


class EnginePageTextTests(unittest.TestCase):
    def _engine(self, page):
        engine, driver = make_engine(with_page(make_cdp(), page))
        driver.page_texts = mock.Mock(return_value=["from AT-SPI"])
        return engine, driver

    def test_cdp_text_skips_the_driver(self) -> None:
        engine, driver = self._engine(ARTICLE)
        self.assertEqual(engine.page_texts(BRAVE), ARTICLE)
        driver.page_texts.assert_not_called()

    def test_driver_answers_when_cdp_does_not(self) -> None:
        for page in (None, []):
            engine, _ = self._engine(page)
            self.assertEqual(engine.page_texts(BRAVE), ["from AT-SPI"])

    def test_thorough_reads_both(self) -> None:
        engine, _ = self._engine(ARTICLE)
        self.assertEqual(engine.page_texts(BRAVE, thorough=True), [*ARTICLE, "from AT-SPI"])


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def make_runner(*reads, lines=None, empty: bool = True):
    """A CDP browser window with, by default, no interactive elements and no accessible controls."""
    cdp = with_page(make_cdp(pages=[["Search"]], empty=empty), *reads)
    engine, driver = make_engine(cdp, elements=[])
    perception = RecordingPerception(lines)
    clock = Clock()
    runner = MtpRunner(engine, perception=perception, sleep_fn=clock.sleep, clock_fn=clock)
    return runner, driver, perception, clock


class RunnerPageTextTests(unittest.TestCase):
    def assertNoOcrNoPng(self, out, driver, perception) -> None:
        self.assertEqual(perception.calls, [])
        self.assertEqual(driver.calls_named("capture_visual"), [])
        self.assertIsNone(out["image_b64"])

    def test_wait_text_finds_article_text_without_ocr(self) -> None:
        for empty in (True, False):
            runner, driver, perception, clock = make_runner(ARTICLE, empty=empty)
            out = runner.run([{"op": "wait_text", "contains": "Alan Mathison Turing", "window": "brave-browser"}])
            self.assertTrue(out["ok"], out)
            self.assertEqual(clock.now, 0.0)
            self.assertNoOcrNoPng(out, driver, perception)

    def test_wait_text_on_a_loading_page_polls_the_dom_not_ocr(self) -> None:
        loading = [[]] * 12
        runner, driver, perception, clock = make_runner(*loading, ARTICLE)
        out = runner.run([{"op": "wait_text", "contains": "Alan Mathison Turing", "window": "brave-browser"}])
        self.assertTrue(out["ok"], out)
        self.assertGreater(clock.now, 1.0)  # past the interval that would OCR a non-CDP window
        self.assertNoOcrNoPng(out, driver, perception)

    def test_wait_text_still_ocrs_what_the_dom_lacks(self) -> None:
        runner, _, perception, clock = make_runner(ARTICLE, lines=[{"text": "Canvas only", "cx": 5, "cy": 5}])
        out = runner.run([{"op": "wait_text", "contains": "Canvas only", "window": "brave-browser",
                           "timeout_s": 8}])
        self.assertTrue(out["ok"], out)
        self.assertIn("ocr_png", perception.calls)
        self.assertGreaterEqual(clock.now, 5.0)

    def test_assert_text_uses_page_text(self) -> None:
        runner, driver, perception, _ = make_runner(ARTICLE)
        out = runner.run([{"op": "focus", "window": "brave-browser"},
                          {"op": "assert_text", "contains": "English mathematician"}])
        self.assertTrue(out["ok"], out)
        self.assertNoOcrNoPng(out, driver, perception)

    def test_read_screen_text_mode_returns_paragraphs(self) -> None:
        runner, driver, perception, _ = make_runner(ARTICLE, empty=False)
        out = runner.run([{"op": "read_screen", "mode": "text", "window": "brave-browser"}])
        self.assertEqual(out["steps"][0]["message"], "text: 2 blocks")
        self.assertEqual(out["screen_text"].splitlines()[2:], ARTICLE)
        runner.engine.cdp.inspect_window.assert_not_called()
        self.assertEqual(driver.calls_named("inspect"), [])
        self.assertNoOcrNoPng(out, driver, perception)

    def test_read_screen_text_mode_without_page_text_reads_normally(self) -> None:
        runner, *_ = make_runner(None, empty=False)
        out = runner.run([{"op": "read_screen", "mode": "text", "window": "brave-browser"}])
        self.assertEqual(out["steps"][0]["message"], "cdp: 1 elements")

    def test_read_screen_auto_without_controls_returns_page_text(self) -> None:
        runner, driver, perception, _ = make_runner(ARTICLE)
        out = runner.run([{"op": "read_screen", "window": "brave-browser"}])
        self.assertEqual(out["steps"][0]["message"], "auto: 0 elements -> page text (2 blocks)")
        self.assertIn(ARTICLE[1], out["screen_text"])
        self.assertNoOcrNoPng(out, driver, perception)


if __name__ == "__main__":
    unittest.main()
