"""T15b: CDP wired into KesselEngine, MtpRunner and the ``kessel cdp`` CLI (no network, no browser)."""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest import mock

from kessel.adapters.mcp.runner import MtpRunner, default_find_text_match
from kessel.cli.main import main
from kessel.core import cdp as cdp_mod
from kessel.core.cdp import CdpClient, CdpConfig, CdpError
from kessel.core.engine import KesselEngine
from kessel.core.types import ActionResult, Element, Rect, Snapshot, Window
from tests.unit.stdio_mock import StdioMockDriver
from tests.unit.test_core import button
from tests.unit.test_mtp_runner import FakeEngram

BRAVE = Window("0xb1", 300, "brave-browser", "Example Page - Brave", workspace="1", focused=True)
KITTY = Window("0xk1", 200, "kitty", "~/Projects", workspace="1")


def cdp_element(index: int, label: str, role: str = "button") -> Element:
    return Element(
        index, role, label, rect=Rect(10, 10 + index * 30, 80, 20),
        attributes={"backend": "cdp", "cdp_ws_url": "ws://127.0.0.1:9222/devtools/page/T",
                    "cdp_kessel_id": f"k{index + 1}"},
    )


def cdp_snapshot(window: Window, labels: list[str]) -> Snapshot:
    return Snapshot("", window, [cdp_element(i, lb) for i, lb in enumerate(labels)], mode="cdp",
                    width=1200, height=800, note=f"cdp: {len(labels)} interactive DOM elements")


def make_cdp(enabled: bool = True, pages: list[list[str]] | None = None, *, empty: bool = False) -> CdpClient:
    """Real CdpClient (gate + window matching) whose DOM/network layer is replaced by mocks."""
    client = CdpClient(config=CdpConfig(enabled=enabled))
    pages = pages if pages is not None else [["Next", "Search"]]
    calls = {"n": 0}

    def inspect_window(window, *, seen_only=True, max_elements=200):
        if empty:
            return None
        page = pages[min(calls["n"], len(pages) - 1)]
        calls["n"] += 1
        return cdp_snapshot(window, page)

    client.inspect_window = mock.Mock(side_effect=inspect_window)
    client.page_texts = mock.Mock(return_value=None)  # no network
    client.verify_element_fresh = mock.Mock(return_value=(True, ""))
    client.press = mock.Mock(return_value=ActionResult(True, "press", path="cdp", delivery_mode="background"))
    client.fill = mock.Mock(return_value=ActionResult(True, "fill", path="cdp", delivery_mode="background"))
    return client


def make_engine(cdp: CdpClient, windows: list[Window] | None = None, elements=None) -> tuple[KesselEngine, StdioMockDriver]:
    driver = StdioMockDriver(elements if elements is not None else [button("AT-SPI button")],
                             [replace(w) for w in (windows if windows is not None else [BRAVE, KITTY])])
    return KesselEngine(driver, cdp=cdp), driver


class EngineCascadeTests(unittest.TestCase):
    def test_default_cdp_client_and_helper(self):
        engine = KesselEngine(StdioMockDriver([]))
        self.assertIsInstance(engine.cdp, CdpClient)
        self.assertTrue(engine.is_cdp_element(cdp_element(0, "x")))
        self.assertFalse(engine.is_cdp_element(button("x")))

    def test_disabled_uses_atspi_and_never_touches_cdp(self):
        cdp = make_cdp(enabled=False)
        engine, driver = make_engine(cdp)
        snap = engine.inspect("brave-browser")
        self.assertEqual(snap.elements[0].label, "AT-SPI button")
        self.assertNotEqual(snap.mode, "cdp")
        cdp.inspect_window.assert_not_called()
        self.assertEqual(len(driver.calls_named("inspect")), 1)

    def test_enabled_browser_window_returns_cdp_snapshot_without_atspi_or_png(self):
        cdp = make_cdp()
        engine, driver = make_engine(cdp)
        snap = engine.inspect("brave-browser", seen_only=False, max_elements=50)
        self.assertEqual(snap.mode, "cdp")
        self.assertEqual([e.label for e in snap.elements], ["Next", "Search"])
        cdp.inspect_window.assert_called_once_with(BRAVE, seen_only=False, max_elements=50)
        self.assertEqual(driver.calls_named("inspect"), [])
        self.assertEqual(driver.calls_named("capture_visual"), [])
        self.assertEqual(engine.snapshots.latest_snapshot_id, snap.snapshot_id)

    def test_enabled_non_browser_window_uses_atspi(self):
        cdp = make_cdp()
        engine, driver = make_engine(cdp)
        snap = engine.inspect("kitty")
        self.assertEqual(snap.elements[0].label, "AT-SPI button")
        cdp.inspect_window.assert_not_called()
        self.assertEqual(len(driver.calls_named("inspect")), 1)

    def test_empty_cdp_result_falls_back_to_atspi(self):
        cdp = make_cdp(empty=True)
        engine, driver = make_engine(cdp)
        snap = engine.inspect("brave-browser")
        cdp.inspect_window.assert_called_once()
        self.assertEqual(snap.elements[0].label, "AT-SPI button")
        self.assertEqual(len(driver.calls_named("inspect")), 1)

    def test_empty_cdp_and_empty_atspi_falls_back_to_visual(self):
        cdp = make_cdp(empty=True)
        engine, driver = make_engine(cdp, elements=[])
        snap = engine.inspect("brave-browser")
        self.assertEqual(snap.mode, "visual")
        self.assertEqual(len(driver.calls_named("capture_visual")), 1)

    def test_cdp_snapshot_with_no_elements_is_ignored(self):
        cdp = make_cdp()
        cdp.inspect_window = mock.Mock(return_value=cdp_snapshot(BRAVE, []))
        engine, _ = make_engine(cdp)
        self.assertEqual(engine.inspect("brave-browser").elements[0].label, "AT-SPI button")

    def test_press_and_fill_dispatch_to_cdp_with_cdp_freshness(self):
        cdp = make_cdp(pages=[["Next", "Search"]])
        engine, driver = make_engine(cdp)
        driver.fresh = (False, "driver must not be asked")
        snap = engine.inspect("brave-browser")
        res = engine.press(0, token=snap.elements[0].token, snapshot_id=snap.snapshot_id)
        self.assertTrue(res.ok)
        self.assertEqual(res.path, "cdp")
        cdp.press.assert_called_once()
        self.assertEqual(cdp.press.call_args.args[0].label, "Next")
        res = engine.fill(1, "hello", token=snap.elements[1].token, snapshot_id=snap.snapshot_id, submit=True)
        self.assertTrue(res.ok)
        cdp.fill.assert_called_once()
        self.assertEqual(cdp.fill.call_args.args[1], "hello")
        self.assertTrue(cdp.fill.call_args.kwargs["submit"])
        self.assertEqual(cdp.verify_element_fresh.call_count, 2)

    def test_stale_cdp_element_is_rejected_by_cdp_verifier(self):
        cdp = make_cdp()
        cdp.verify_element_fresh = mock.Mock(return_value=(False, "element no longer present in the page"))
        engine, _ = make_engine(cdp)
        snap = engine.inspect("brave-browser")
        res = engine.press(0, token=snap.elements[0].token, snapshot_id=snap.snapshot_id)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, "stale_element")
        self.assertIn("no longer present", res.message)
        cdp.press.assert_not_called()

    def test_risk_guard_still_blocks_risky_cdp_buttons(self):
        cdp = make_cdp(pages=[["Delete account"]])
        engine, _ = make_engine(cdp)
        snap = engine.inspect("brave-browser")
        res = engine.press(0, token=snap.elements[0].token, snapshot_id=snap.snapshot_id)
        self.assertEqual((res.ok, res.code), (False, "confirmation_required"))
        cdp.press.assert_not_called()
        res = engine.press(0, token=snap.elements[0].token, snapshot_id=snap.snapshot_id, confirmed=True)
        self.assertTrue(res.ok)
        cdp.press.assert_called_once()

    def test_atspi_elements_still_use_the_driver(self):
        cdp = make_cdp(enabled=False)
        engine, driver = make_engine(cdp)
        snap = engine.inspect("brave-browser")
        with mock.patch.object(driver, "press", wraps=driver.press) as drv_press:
            res = engine.press(0, token=snap.elements[0].token, snapshot_id=snap.snapshot_id)
        self.assertTrue(res.ok)
        drv_press.assert_called_once()
        cdp.press.assert_not_called()
        cdp.verify_element_fresh.assert_not_called()

    def test_input_fence_and_hooks_apply_to_cdp_elements(self):
        cdp = make_cdp()
        engine, _ = make_engine(cdp)
        rects: list[Any] = []
        engine.hooks.emit_action_rect = lambda rect, action, label: rects.append((action, label))
        snap = engine.inspect("brave-browser")

        def fence():
            from kessel.core.safety import InputInterruptedError

            raise InputInterruptedError("user moved the mouse")

        res = engine.press(0, token=snap.elements[0].token, snapshot_id=snap.snapshot_id, input_fence=fence)
        self.assertEqual(res.code, "input_interrupted")
        cdp.press.assert_not_called()
        engine.press(0, token=snap.elements[0].token, snapshot_id=snap.snapshot_id)
        self.assertEqual(rects, [("press", "Next")])


class EngineDoctorTests(unittest.TestCase):
    def _check(self, cdp: CdpClient):
        engine, _ = make_engine(cdp)
        checks = engine.doctor()
        self.assertEqual(checks[0].name, "mock")  # driver checks first, untouched
        self.assertEqual([c.name for c in checks].count("cdp"), 1)
        return checks[-1]

    def test_disabled(self):
        check = self._check(CdpClient(config=CdpConfig(enabled=False)))
        self.assertEqual((check.name, check.ok), ("cdp", True))
        self.assertEqual(check.detail, "disabled (default; opt-in via kessel cdp on)")

    def test_enabled_and_reachable(self):
        client = CdpClient(config=CdpConfig(enabled=True, port=9333))
        with mock.patch.object(CdpClient, "_targets", return_value=[{"id": "a"}, {"id": "b"}]):
            check = self._check(client)
        self.assertTrue(check.ok)
        self.assertEqual(check.detail, "enabled (127.0.0.1:9333, 2 tabs)")

    def test_enabled_but_unreachable_is_not_a_required_failure(self):
        client = CdpClient(config=CdpConfig(enabled=True, port=9333))
        with mock.patch.object(CdpClient, "_targets", side_effect=CdpError("refused")):
            check = self._check(client)
        self.assertFalse(check.ok)
        self.assertEqual(check.detail, "enabled but 127.0.0.1:9333 is not reachable (run kessel cdp launch)")
        self.assertFalse(check.required)  # an opt-in feature must not fail `kessel doctor`


# -- MtpRunner -----------------------------------------------------------------------


class RecordingPerception:
    """OCR that always 'sees' the given lines; records calls so tests can prove OCR was (not) used."""

    def __init__(self, lines: list[dict[str, Any]] | None = None) -> None:
        self.lines = lines or []
        self.calls: list[str] = []

    def ocr_png(self, png_bytes):
        self.calls.append("ocr_png")
        return [dict(ln) for ln in self.lines], "fake"

    def find_text_match(self, lines, query):
        return default_find_text_match(lines, query)


def make_runner(cdp: CdpClient, *, perception=None, engram=None) -> tuple[MtpRunner, StdioMockDriver]:
    engine, driver = make_engine(cdp, elements=[])
    runner = MtpRunner(engine, perception=perception, engram=engram, sleep_fn=lambda s: None)
    return runner, driver


class RunnerCdpTests(unittest.TestCase):
    def test_cdp_bypasses_engram_skip_structured(self):
        cdp = make_cdp(pages=[["Next"]])
        engram = FakeEngram(skip=True)
        runner, driver = make_runner(cdp, perception=RecordingPerception(), engram=engram)
        out = runner.run([{"op": "read_screen", "window": "brave-browser"}])
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["steps"][0]["message"], "cdp: 1 elements")
        cdp.inspect_window.assert_called_once()
        self.assertEqual(driver.calls_named("capture_visual"), [])

    def test_engram_skip_still_applies_when_cdp_disabled(self):
        cdp = make_cdp(enabled=False)
        engram = FakeEngram(skip=True)
        perception = RecordingPerception([{"text": "Hello", "x": 1, "y": 1, "w": 5, "h": 5}])
        runner, _ = make_runner(cdp, perception=perception, engram=engram)
        out = runner.run([{"op": "read_screen", "window": "brave-browser"}])
        self.assertIn("engram skip_structured", out["steps"][0]["message"])
        cdp.inspect_window.assert_not_called()

    def test_engram_skip_still_applies_to_non_browser_when_cdp_enabled(self):
        cdp = make_cdp()
        engram = FakeEngram(skip=True)
        runner, _ = make_runner(cdp, perception=RecordingPerception(), engram=engram)
        out = runner.run([{"op": "read_screen", "window": "kitty"}])
        self.assertIn("engram skip_structured", out["steps"][0]["message"])
        cdp.inspect_window.assert_not_called()

    def test_multi_step_click_text_refreshes_dirty_cdp_snapshot_and_stays_in_cdp(self):
        cdp = make_cdp(pages=[["Next"], ["Continue"], ["Done"]])
        perception = RecordingPerception()
        runner, driver = make_runner(cdp, perception=perception)
        out = runner.run([
            {"op": "read_screen", "window": "brave-browser"},
            {"op": "click_text", "match": "Next", "delivery_mode": "background"},
            {"op": "click_text", "match": "Continue", "delivery_mode": "background"},
            {"op": "assert_text", "contains": "Done"},
        ])
        self.assertTrue(out["ok"], out)
        msgs = [s["message"] for s in out["steps"]]
        self.assertEqual(msgs[1], "pressed [0] 'Next' (cdp)")
        self.assertEqual(msgs[2], "pressed [0] 'Continue' (cdp)")
        self.assertEqual([c.args[0].label for c in cdp.press.call_args_list], ["Next", "Continue"])
        self.assertEqual(cdp.inspect_window.call_count, 3)  # initial read + one refresh per dirty click + assert
        self.assertEqual(perception.calls, [])  # zero OCR
        self.assertEqual(driver.calls_named("capture_visual"), [])
        self.assertEqual(driver.calls_named("click_xy"), [])
        self.assertEqual(driver.calls_named("focus_window"), [])  # background: no focus stealing

    def test_foreground_click_text_on_cdp_element_still_focuses_window(self):
        cdp = make_cdp(pages=[["Next"]])
        runner, driver = make_runner(cdp, perception=RecordingPerception())
        driver.windows[0].focused = False
        out = runner.run([{"op": "read_screen", "window": "brave-browser"},
                          {"op": "click_text", "match": "Next"}])
        self.assertTrue(out["ok"], out)
        self.assertTrue(out["steps"][1]["message"].endswith("(cdp)"))
        self.assertEqual(len(driver.calls_named("focus_window")), 1)

    def test_click_text_not_in_cdp_falls_back_to_ocr(self):
        cdp = make_cdp(pages=[["Next"]])
        perception = RecordingPerception([{"text": "Canvas Button", "cx": 50, "cy": 60}])
        runner, driver = make_runner(cdp, perception=perception)
        out = runner.run([
            {"op": "read_screen", "window": "brave-browser"},
            {"op": "click_text", "match": "Canvas Button"},
        ])
        self.assertTrue(out["ok"], out)
        self.assertTrue(out["steps"][1]["message"].endswith("(ocr)"))
        cdp.press.assert_not_called()
        self.assertEqual(len(driver.calls_named("click_xy")), 1)
        self.assertIn("ocr_png", perception.calls)

    def test_ocr_fallback_still_requires_foreground(self):
        cdp = make_cdp(pages=[["Next"]])
        perception = RecordingPerception([{"text": "Canvas Button", "cx": 50, "cy": 60}])
        runner, driver = make_runner(cdp, perception=perception)
        out = runner.run([
            {"op": "read_screen", "window": "brave-browser"},
            {"op": "click_text", "match": "Canvas Button", "delivery_mode": "background"},
        ])
        self.assertFalse(out["ok"])
        self.assertEqual(out["error_code"], "foreground_required")
        self.assertIn("not in the page DOM", out["steps"][1]["message"])  # not a misleading "use foreground"
        self.assertEqual(driver.calls_named("click_xy"), [])

    def test_first_step_click_text_reads_dom_and_presses_in_background(self):
        cdp = make_cdp(pages=[["Customise", "Reject All", "Accept All"]])
        perception = RecordingPerception()
        runner, driver = make_runner(cdp, perception=perception)
        out = runner.run([{"op": "click_text", "match": "Reject All", "delivery_mode": "background",
                           "window": "brave-browser"}])
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["steps"][0]["message"], "pressed [1] 'Reject All' (cdp)")
        self.assertEqual(perception.calls, [])  # no OCR (tesseract misses white-on-orange buttons)
        self.assertEqual(driver.calls_named("click_xy"), [])

    def test_click_text_after_ocr_read_switches_to_cdp(self):
        cdp = make_cdp(pages=[["Reject All"]])
        perception = RecordingPerception([{"text": "Cookies Consent", "cx": 50, "cy": 60}])
        runner, driver = make_runner(cdp, perception=perception)
        out = runner.run([{"op": "read_screen", "mode": "ocr", "window": "brave-browser"},
                          {"op": "click_text", "match": "Reject All"}])
        self.assertTrue(out["ok"], out)
        self.assertTrue(out["steps"][1]["message"].endswith("(cdp)"))
        self.assertEqual(driver.calls_named("click_xy"), [])

    def test_background_click_text_without_cdp_snapshot_is_rejected(self):
        runner, _ = make_runner(make_cdp(enabled=False), perception=RecordingPerception())
        out = runner.run([{"op": "click_text", "match": "Next", "delivery_mode": "background",
                           "window": "brave-browser"}])
        self.assertEqual(out["error_code"], "foreground_required")

    def test_risky_cdp_click_text_needs_confirmation(self):
        cdp = make_cdp(pages=[["Delete account"]])
        runner, _ = make_runner(cdp, perception=RecordingPerception())
        out = runner.run([{"op": "read_screen", "window": "brave-browser"},
                          {"op": "click_text", "match": "Delete account", "delivery_mode": "background"}])
        self.assertEqual(out["error_code"], "confirmation_required")
        cdp.press.assert_not_called()

    def test_wait_text_and_corpus_see_cdp_elements(self):
        cdp = make_cdp(pages=[["Loading"], ["Loading"], ["Welcome back"]])
        runner, _ = make_runner(cdp, perception=RecordingPerception())
        out = runner.run([{"op": "wait_text", "contains": "welcome back", "window": "brave-browser",
                           "timeout_s": 5, "poll_ms": 50}])
        self.assertTrue(out["ok"], out)
        self.assertEqual(cdp.inspect_window.call_count, 3)
        self.assertIn("Welcome back", out["screen_text"])
        self.assertIn("welcome back", runner._screen_corpus())

    def test_narrow_window_auto_maximizes_even_when_zoomed_css_width_exceeds_1000(self):
        """A 960px tiled window with browser zoom < 100% reports snap.width > 1000 CSS px; auto-maximize must
        judge narrowness from the compositor window width (win.rect.w), not CSS pixels."""
        cdp = make_cdp(pages=[["Menu"], ["Menu", "Products"]])
        runner, driver = make_runner(cdp, perception=RecordingPerception())
        # Narrow compositor window (960px), but zoomed CDP snapshot reports 1060 CSS px.
        narrow = Window("0xb1", 10, "brave-browser", "GitHub", rect=Rect(0, 0, 960, 1056))
        wide = Window("0xb1", 10, "brave-browser", "GitHub", rect=Rect(0, 0, 1920, 1056))
        state = {"wide": False, "toggles": 0}
        driver.windows = [narrow]
        driver.resolve_window = lambda q=None: wide if state["wide"] else narrow

        def toggle_max(wid):
            state["wide"] = not state["wide"]
            state["toggles"] += 1
            driver.windows = [wide if state["wide"] else narrow]
            return ActionResult(ok=True, action="toggle_maximize")

        driver.toggle_maximize = toggle_max
        orig_inspect = cdp.inspect_window.side_effect

        def zoomed_inspect(win, **kw):
            snap = orig_inspect(win, **kw)
            snap.width = 1920 if state["wide"] else 1060
            return snap

        cdp.inspect_window.side_effect = zoomed_inspect
        out = runner.run([{"op": "focus", "window": "0xb1"},
                          {"op": "click_text", "match": "Products", "delivery_mode": "background"}])
        self.assertTrue(out["ok"], out)
        self.assertEqual(state["toggles"], 2)  # maximized for click, restored in finally
        cdp.press.assert_called_once()


# -- CLI -----------------------------------------------------------------------------


def run_cdp_cli(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = main(argv)
    return code, out.getvalue(), err.getvalue()



class WaitSettledPerception(RecordingPerception):
    def __init__(self) -> None:
        super().__init__()
        self.settled_calls = 0

    def wait_visual_settled(self, grab_png, *, baseline_png, require_change, stable_ms, timeout_s):
        self.settled_calls += 1
        grab_png()
        return b"PNG", {"settled": True}


class OpenUrlTests(unittest.TestCase):
    URL = "https://example.com/"

    def _cdp(self, *, targets=None, enabled=True) -> CdpClient:
        cdp = make_cdp(enabled=enabled)
        cdp.list_targets = mock.Mock(side_effect=targets if callable(targets) else (lambda: targets or []))
        cdp.navigate = mock.Mock(return_value={"ok": True, "ready": True})
        cdp.wait_dom_settled = mock.Mock(return_value={"settled": True})
        return cdp

    def test_already_running_navigates(self):
        cdp = self._cdp(targets=[{"id": "T1", "title": "Example Page"}])
        runner, driver = make_runner(cdp)
        with mock.patch.object(cdp_mod, "launch_cdp_browser") as launch:
            out = runner.run([{"op": "open_url", "url": self.URL, "timeout_s": 5}])
        self.assertTrue(out["ok"], out)
        cdp.navigate.assert_called_once_with(self.URL, wait_ready=True, timeout=5.0)
        launch.assert_not_called()
        self.assertEqual(runner.ctx.window_id, "0xb1")
        self.assertEqual(runner.ctx.app, "brave-browser")
        self.assertIn("via cdp", out["steps"][0]["message"])

    def test_cold_launch_polls_for_target_then_settles(self):
        seq = iter([[], [], [{"id": "T1", "title": "Example Page"}]])
        last = [{"id": "T1", "title": "Example Page"}]
        cdp = self._cdp(targets=lambda: next(seq, last))
        runner, _ = make_runner(cdp)
        with mock.patch.object(cdp_mod, "launch_cdp_browser", return_value={"ok": True}) as launch:
            out = runner.run([{"op": "open_url", "url": self.URL}])
        self.assertTrue(out["ok"], out)
        launch.assert_called_once_with(url=self.URL)
        cdp.navigate.assert_not_called()
        cdp.wait_dom_settled.assert_called_once_with(stable_ms=250, timeout_s=6.0)
        self.assertEqual(runner.ctx.window_id, "0xb1")

    def _fallback_launch(self, installed: dict[str, str]) -> dict:
        cdp = self._cdp(enabled=False)
        runner, _ = make_runner(cdp)
        with mock.patch.object(MtpRunner, "_op_launch", return_value="launched") as launch, \
                mock.patch.object(cdp_mod, "resolve_browser_binary", side_effect=lambda n: installed.get(n)):
            out = runner.run([{"op": "open_url", "url": self.URL}])
        self.assertTrue(out["ok"], out)
        cdp.navigate.assert_not_called()
        return launch.call_args.args[0]

    def test_cdp_disabled_falls_back_to_launch(self):
        a = self._fallback_launch({"brave": "/usr/bin/brave"})
        self.assertEqual((a["app"], a["args"], a["reuse_existing"]), ("brave", [self.URL], False))

    def test_cdp_disabled_without_brave_launches_installed_chrome(self):
        a = self._fallback_launch({"chrome": "/usr/bin/google-chrome"})  # Chrome-only host
        self.assertEqual(a["app"], "google-chrome")

    def test_cdp_disabled_prefers_configured_browser(self):
        cdp = self._cdp(enabled=False)
        with mock.patch.object(cdp_mod, "resolve_browser_binary",
                               side_effect=lambda n: {"chromium": "/usr/bin/chromium", "brave": "/usr/bin/brave"}.get(n)), \
                mock.patch.object(CdpClient, "_cfg", return_value=CdpConfig(enabled=False, browser="chromium")):
            self.assertEqual(MtpRunner._fallback_browser(cdp), "chromium")

    def test_cold_launch_refusal_reaches_agent_as_launch_failed(self):
        cdp = self._cdp(targets=[])
        runner, _ = make_runner(cdp)
        failed = {"ok": False, "code": "spawn_failed",
                  "message": "Refusing to launch browser through cmd.exe: metacharacter '&'."}
        with mock.patch.object(cdp_mod, "launch_cdp_browser", return_value=failed):
            out = runner.run([{"op": "open_url", "url": self.URL}])
        self.assertFalse(out["ok"])
        self.assertEqual(out["error_code"], "launch_failed")
        self.assertIn("metacharacter", out["steps"][0]["message"])

    def test_wait_settled_uses_open_url_tab_when_titles_lag(self):
        targets = [{"id": "T1", "title": "printables.com/search"}, {"id": "T2", "title": "Unrelated tab"}]
        cdp = self._cdp(targets=targets)
        cdp.navigate = mock.Mock(return_value={"ok": True, "ready": True, "target_id": "T1"})
        runner, _ = make_runner(cdp, perception=WaitSettledPerception())
        out = runner.run([{"op": "open_url", "url": self.URL}, {"op": "wait_settled", "timeout_s": 9}])
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["steps"][1]["message"], "cdp dom settled")
        cdp.wait_dom_settled.assert_called_once_with(target_id="T1", stable_ms=350, timeout_s=9.0)

    def test_wait_settled_single_page_target_needs_no_title_match(self):
        cdp = self._cdp(targets=[{"id": "T9", "type": "page", "title": "zzz still loading"}])
        perception = WaitSettledPerception()
        runner, _ = make_runner(cdp, perception=perception)
        out = runner.run([{"op": "wait_settled", "window": "brave-browser", "timeout_s": 5}])
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["steps"][0]["message"], "cdp dom settled")
        self.assertEqual(perception.settled_calls, 0)

    def test_wait_settled_ambiguous_tabs_without_match_fall_back_to_visual(self):
        cdp = self._cdp(targets=[{"id": "A", "title": "zzz one"}, {"id": "B", "title": "yyy two"}])
        perception = WaitSettledPerception()
        runner, _ = make_runner(cdp, perception=perception)
        out = runner.run([{"op": "wait_settled", "window": "brave-browser", "require_change": False}])
        self.assertTrue(out["ok"], out)
        cdp.wait_dom_settled.assert_not_called()
        self.assertEqual(perception.settled_calls, 1)

    def test_open_url_maximizes_narrow_browser_when_asked_and_restores(self):
        cdp = self._cdp(targets=[{"id": "T1", "title": "Example Page"}])
        engine, driver = make_engine(cdp, windows=[replace(BRAVE, rect=Rect(9, 28, 949, 828))], elements=[])
        toggles: list[str] = []

        def toggle(wid: str) -> ActionResult:
            toggles.append(wid)
            w = driver.windows[0]
            wide = w.rect.w < 1000
            driver.windows[0] = replace(w, rect=Rect(0, 0, 1440, 900) if wide else Rect(9, 28, 949, 828))
            return ActionResult(True, "toggle_maximize")

        driver.toggle_maximize = toggle
        runner = MtpRunner(engine, sleep_fn=lambda s: None)
        out = runner.run([{"op": "open_url", "url": self.URL}], maximize_temporarily=True)
        self.assertTrue(out["ok"], out)
        self.assertEqual(toggles, ["0xb1", "0xb1"])  # maximized after open_url, restored in finally
        self.assertEqual(driver.windows[0].rect.w, 949)

    def test_rejects_non_http_url(self):
        runner, _ = make_runner(self._cdp(targets=[{"id": "T1"}]))
        out = runner.run([{"op": "open_url", "url": "file:///etc/passwd"}])
        self.assertFalse(out["ok"])

    def test_wait_settled_cdp_fast_path_takes_no_captures(self):
        cdp = self._cdp(targets=[{"id": "T1", "title": "Example Page"}])
        perception = WaitSettledPerception()
        runner, driver = make_runner(cdp, perception=perception)
        out = runner.run([{"op": "open_url", "url": self.URL},
                          {"op": "wait_settled", "stable_ms": 1200, "timeout_s": 9}])
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["steps"][1]["message"], "cdp dom settled")
        cdp.wait_dom_settled.assert_called_once_with(target_id="T1", stable_ms=350, timeout_s=9.0)
        self.assertEqual(perception.settled_calls, 0)
        self.assertEqual(driver.calls_named("capture_visual"), [])

    def test_wait_settled_falls_through_when_not_settled(self):
        cdp = self._cdp(targets=[{"id": "T1", "title": "Example Page"}])
        cdp.wait_dom_settled = mock.Mock(return_value={"settled": False})
        perception = WaitSettledPerception()
        runner, _ = make_runner(cdp, perception=perception)
        out = runner.run([{"op": "wait_settled", "window": "brave-browser", "require_change": False}])
        self.assertTrue(out["ok"], out)
        self.assertEqual(perception.settled_calls, 1)

    def test_wait_settled_non_browser_uses_visual(self):
        cdp = self._cdp(targets=[{"id": "T1", "title": "Example Page"}])
        perception = WaitSettledPerception()
        runner, _ = make_runner(cdp, perception=perception)
        out = runner.run([{"op": "wait_settled", "window": "kitty", "require_change": False}])
        self.assertTrue(out["ok"], out)
        cdp.wait_dom_settled.assert_not_called()
        self.assertEqual(perception.settled_calls, 1)


class CdpCliTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.cfg_path = self.tmp / "cfg" / "cdp.json"
        patcher = mock.patch.dict(os.environ, {cdp_mod.ENV_CONFIG: str(self.cfg_path)})
        patcher.start()
        self.addCleanup(patcher.stop)
        # never hit the network, never build a desktop driver
        for p in (mock.patch.object(cdp_mod, "_http_get_json", side_effect=CdpError("refused")),
                  mock.patch("kessel.cli.main._default_engine", side_effect=AssertionError("driver built"))):
            p.start()
            self.addCleanup(p.stop)

    def saved(self) -> dict[str, Any]:
        return json.loads(self.cfg_path.read_text())

    def test_status_default_json_and_text(self):
        code, out, _ = run_cdp_cli(["cdp", "--json"])
        data = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual((data["ok"], data["enabled"], data["reachable"], data["tabs"]), (True, False, False, 0))
        self.assertFalse(self.cfg_path.exists())  # status never writes
        code, out, _ = run_cdp_cli(["cdp", "status"])
        self.assertEqual(code, 0)
        self.assertIn("cdp: disabled", out)

    def test_on_off_toggle_persist_state(self):
        self.assertEqual(run_cdp_cli(["cdp", "on"])[0], 0)
        self.assertTrue(self.saved()["enabled"])
        code, out, _ = run_cdp_cli(["cdp", "status", "--json"])
        self.assertTrue(json.loads(out)["enabled"])
        self.assertEqual(run_cdp_cli(["cdp", "off"])[0], 0)
        self.assertFalse(self.saved()["enabled"])
        code, out, _ = run_cdp_cli(["--json", "cdp", "toggle"])
        self.assertEqual((code, json.loads(out)["enabled"]), (0, True))
        code, out, _ = run_cdp_cli(["cdp", "toggle", "--json"])
        self.assertEqual((code, json.loads(out)["enabled"]), (0, False))

    def test_on_applies_validated_overrides(self):
        profile = self.tmp / "profile"
        code, out, _ = run_cdp_cli(["cdp", "on", "--port", "9444", "--browser", "chromium",
                                    "--profile-dir", str(profile), "--json"])
        self.assertEqual(code, 0)
        saved = self.saved()
        self.assertEqual((saved["port"], saved["browser"], saved["enabled"]), (9444, "chromium", True))
        self.assertEqual(Path(saved["profile_dir"]), profile.resolve())
        self.assertEqual(json.loads(out)["port"], 9444)

    def test_text_output_for_enabled_unreachable(self):
        run_cdp_cli(["cdp", "on"])
        code, out, _ = run_cdp_cli(["cdp"])
        self.assertEqual(code, 0)
        self.assertIn("cdp: enabled (127.0.0.1:9222, not reachable", out)

    def test_on_with_launch_calls_launcher(self):
        launched = {"ok": True, "already_running": False, "spawned": True, "pid": 42, "browser": "brave"}
        with mock.patch.object(cdp_mod, "launch_cdp_browser", return_value=launched) as launch:
            code, out, _ = run_cdp_cli(["cdp", "on", "--launch", "--url", "https://example.com", "--json"])
        self.assertEqual(code, 0)
        launch.assert_called_once()
        self.assertEqual(launch.call_args.kwargs["url"], "https://example.com")
        self.assertTrue(launch.call_args.args[0].enabled)
        self.assertEqual(json.loads(out)["launch"]["pid"], 42)

    def test_on_without_launch_never_launches(self):
        with mock.patch.object(cdp_mod, "launch_cdp_browser") as launch:
            run_cdp_cli(["cdp", "on"])
        launch.assert_not_called()

    def test_toggle_launches_only_when_turning_on(self):
        launched = {"ok": True, "already_running": True, "browser": "brave"}
        with mock.patch.object(cdp_mod, "launch_cdp_browser", return_value=launched) as launch:
            run_cdp_cli(["cdp", "toggle", "--launch"])  # off -> on: launches
            self.assertEqual(launch.call_count, 1)
            code, out, _ = run_cdp_cli(["cdp", "toggle", "--launch"])  # on -> off: does not
            self.assertEqual(launch.call_count, 1)
        self.assertEqual(code, 0)
        self.assertFalse(self.saved()["enabled"])

    def test_launch_works_without_enabling(self):
        launched = {"ok": True, "already_running": False, "spawned": True, "pid": 7, "browser": "brave"}
        with mock.patch.object(cdp_mod, "launch_cdp_browser", return_value=launched) as launch:
            code, out, _ = run_cdp_cli(["cdp", "launch", "--url", "https://example.com"])
        self.assertEqual(code, 0)
        launch.assert_called_once()
        self.assertFalse(launch.call_args.args[0].enabled)
        self.assertIn("launch: started brave (pid=7)", out)
        self.assertFalse(self.cfg_path.exists())  # no overrides -> nothing persisted

    def test_launch_with_overrides_persists_them(self):
        launched = {"ok": True, "already_running": True, "browser": "chromium"}
        with mock.patch.object(cdp_mod, "launch_cdp_browser", return_value=launched):
            code, _, _ = run_cdp_cli(["cdp", "launch", "--browser", "chromium", "--port", "9555"])
        self.assertEqual(code, 0)
        self.assertEqual((self.saved()["browser"], self.saved()["port"], self.saved()["enabled"]),
                         ("chromium", 9555, False))

    def test_launch_failure_exits_1_with_message(self):
        failed = {"ok": False, "code": "browser_not_found", "message": "no brave", "browser": "brave"}
        with mock.patch.object(cdp_mod, "launch_cdp_browser", return_value=failed):
            code, out, err = run_cdp_cli(["cdp", "launch"])
            jcode, jout, _ = run_cdp_cli(["cdp", "launch", "--json"])
        self.assertEqual(code, 1)
        self.assertIn("browser_not_found", err)
        self.assertEqual(jcode, 1)
        self.assertFalse(json.loads(jout)["ok"])

    def test_launch_refusal_message_reaches_cli_text_and_json(self):
        failed = {"ok": False, "code": "spawn_failed",
                  "message": "Refusing to launch browser through cmd.exe: metacharacter '&'."}
        with mock.patch.object(cdp_mod, "launch_cdp_browser", return_value=failed):
            code, out, err = run_cdp_cli(["cdp", "launch"])
            jcode, jout, _ = run_cdp_cli(["cdp", "launch", "--json"])
        self.assertEqual(code, 1)
        self.assertIn("spawn_failed", err)
        self.assertIn("metacharacter", err)
        self.assertEqual(jcode, 1)
        data = json.loads(jout)
        self.assertFalse(data["ok"])
        self.assertEqual(data["launch"]["code"], "spawn_failed")
        self.assertIn("metacharacter", data["launch"]["message"])

    def test_security_error_exits_1_json_and_text(self):
        bad = str(Path.home() / ".config" / "chromium")
        code, out, _ = run_cdp_cli(["cdp", "on", "--profile-dir", bad, "--json"])
        data = json.loads(out)
        self.assertEqual((code, data["ok"], data["code"]), (1, False, "cdp_error"))
        self.assertIn("personal browser profile", data["message"])
        self.assertFalse(self.cfg_path.exists())  # nothing was saved
        code, out, err = run_cdp_cli(["cdp", "launch", "--profile-dir", bad])
        self.assertEqual((code, out), (1, ""))
        self.assertIn("error [cdp_error]", err)

    def test_invalid_port_exits_1(self):
        code, out, _ = run_cdp_cli(["cdp", "on", "--port", "80", "--json"])
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(out)["ok"])
        self.assertFalse(self.cfg_path.exists())

    def test_tampered_non_loopback_config_is_an_error_for_status_but_off_repairs_it(self):
        self.cfg_path.parent.mkdir(parents=True)
        self.cfg_path.write_text(json.dumps({"enabled": True, "host": "0.0.0.0"}))
        code, out, _ = run_cdp_cli(["cdp", "status", "--json"])
        self.assertEqual(code, 1)
        self.assertIn("not loopback", json.loads(out)["message"])
        self.assertEqual(run_cdp_cli(["cdp", "off"])[0], 0)
        self.assertEqual((self.saved()["host"], self.saved()["enabled"]), ("127.0.0.1", False))

    def test_cdp_runs_without_building_a_driver(self):
        # setUp makes _default_engine raise; reaching here with exit 0 proves it was never called
        self.assertEqual(run_cdp_cli(["cdp", "off"])[0], 0)

    def test_bad_action_is_a_usage_error(self):
        code, _, err = run_cdp_cli(["cdp", "explode"])
        self.assertEqual(code, 1)
        self.assertIn("invalid choice", err)


if __name__ == "__main__":
    unittest.main()
