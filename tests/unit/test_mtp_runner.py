"""Unit tests for the MTP runner (``kessel_run``): pure mocks, no gi/PIL/OCR engine needed."""

from __future__ import annotations

import ast
import base64
import unittest
from dataclasses import replace
from pathlib import Path
from typing import Any

from kessel.adapters.mcp.runner import MAX_STEPS, MtpRunner, default_find_text_match, validate_steps
from kessel.core.engine import KesselEngine
from kessel.core.safety import RiskGuard
from kessel.core.types import ActionResult, Element, Rect, Snapshot, Window
from tests.unit.stdio_mock import StdioMockDriver

RUNNER_PATH = Path(__file__).resolve().parents[2] / "kessel" / "adapters" / "mcp" / "runner.py"
T3_ID, ORIGIN, SIZE = "0x7a3", (2410, 969), (720, 786)

SCREENS: dict[str, list[dict[str, Any]]] = {
    "splash": [],
    "home": [
        {"text": "New chat", "x": 20, "y": 30, "w": 90, "h": 20},
        {"text": "Ask anything", "x": 100, "y": 700, "w": 200, "h": 30},
    ],
    "answer": [
        {"text": "hola", "x": 500, "y": 100, "w": 50, "h": 20},
        {"text": "¡Hola! ¿En qué puedo ayudarte?", "x": 40, "y": 160, "w": 400, "h": 24},
        {"text": "Ask anything", "x": 100, "y": 700, "w": 200, "h": 30},
    ],
    "risky": [
        {"text": "Post", "cx": 600, "cy": 740},
        {"text": "Eliminar", "cx": 80, "cy": 400},
    ],
    "blank": [],
    "home_wide": [
        {"text": "New chat", "x": 60, "y": 50, "w": 120, "h": 20},
    ],
}


def _t3_window(title: str = "T3 Code (Beta)", focused: bool = False) -> Window:
    return Window(T3_ID, 7171, "com.t3tools.T3Code", title, workspace="7", focused=focused,
                  rect=Rect(*ORIGIN, *SIZE, global_rect=(*map(float, ORIGIN), *map(float, SIZE))))


class OpaqueAppDriver(StdioMockDriver):
    """Electron app with 0 AT-SPI controls; its 'screen' is a named state rendered into PNG bytes."""

    def __init__(self, *, open_window: bool = True, screen: str = "home", elements=None) -> None:
        kitty = Window("0x2", 4343, "kitty", "~/Projects", workspace="1", focused=True)
        windows = [_t3_window(), kitty] if open_window else [kitty]
        super().__init__(elements or [], windows)
        self.screen = screen
        self.captures = 0

    def focus_window(self, window_id):
        for w in self.windows:
            w.focused = w.id == window_id
        return super().focus_window(window_id)

    def capture_visual(self, window=None, *, annotate_som=True):
        self.captures += 1
        self.calls.append(("capture_visual", window.id if window else None))
        png = f"PNG:{self.screen}".encode()
        return Snapshot("", window, [], width=SIZE[0], height=SIZE[1], mode="vision",
                        image_b64=base64.b64encode(png).decode(), image_mime="image/png",
                        note=f"origin={ORIGIN[0]},{ORIGIN[1]}; size={SIZE[0]}x{SIZE[1]}; global = origin + pixel")

    def type_text(self, text, *, delivery_mode="background"):
        self.calls.append(("type_text", text, delivery_mode))
        return super().type_text(text, delivery_mode=delivery_mode)

    def keys(self, combo, *, delivery_mode="background"):
        self.calls.append(("keys", combo, delivery_mode))
        res = super().keys(combo, delivery_mode=delivery_mode)
        if res.ok and combo == "Return" and self.screen == "home":
            self.screen = "answer"
            self.windows[0].title = "hola - T3 Code"  # the title changes: the batch must not lose the window
        return res

    def ops(self, name: str) -> list[tuple]:
        return [c for c in self.calls if c[0] == name]


def _screen_lines(png: bytes) -> list[dict[str, Any]]:
    return [dict(line) for line in SCREENS[png.decode().split(":", 1)[1]]]


class FakePerception:
    """Same signatures as ``kessel.perception``: OCR keyed by the PNG bytes, waits poll ``grab_png``."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def ocr_png(self, png_bytes):
        self.calls.append("ocr_png")
        return _screen_lines(png_bytes), "fake"

    def find_text_match(self, lines, query):
        self.calls.append("find_text_match")
        return default_find_text_match(lines, query)

    def wait_visual_ready(self, grab_png, *, stable_ms=800, timeout_s=15.0):
        self.calls.append("wait_visual_ready")
        first, second = grab_png(), grab_png()
        return second, {"ready": first == second}

    def wait_visual_settled(self, grab_png, *, baseline_png=None, require_change=True, stable_ms=1200,
                            timeout_s=25.0):
        self.calls.append("wait_visual_settled")
        shot = grab_png()
        return shot, {"settled": shot != baseline_png or not require_change}


class FakeEngram:
    """Same signatures as ``kessel.core.engram.EngramStore``."""

    def __init__(self, *, skip: bool = False, anchors: dict[str, Any] | None = None) -> None:
        self.skip = skip
        self.profile: dict[str, list[int]] = {}
        self.anchors: dict[tuple[str, str], dict[str, Any]] = {}
        for label, anchor in (anchors or {}).items():
            self.anchors[("com.t3tools.T3Code", label)] = anchor

    def should_skip_structured(self, app):
        return self.skip or (self.profile.get(app, [None])[-1] == 0)

    def record_inspect(self, app, *, structured_count, latency_ms=0.0, used_ocr=False):
        self.profile.setdefault(app, []).append(structured_count)
        self.used_ocr = used_ocr

    def lookup_anchor(self, app, target_key):
        return self.anchors.get((app, target_key))

    def remember_anchor(self, app, target_key, *, anchor_text, rel_x, rel_y, win_w, win_h, submit_works=None):
        self.anchors[(app, target_key)] = {"text": anchor_text, "rel": (rel_x, rel_y), "win": (win_w, win_h)}

    def invalidate_anchor(self, app, target_key):
        return self.anchors.pop((app, target_key), None) is not None

    def hints_for_app(self, app):
        return {"anchors": {key: a for (ap, key), a in self.anchors.items() if ap == app}}


def make_runner(driver: OpaqueAppDriver, *, perception: Any = "fake", engram: Any = None,
                risk_mode: str = "enforce") -> MtpRunner:
    engine = KesselEngine(driver, risk_guard=RiskGuard(risk_mode))

    def spawn(argv, *, extra_env=None):
        driver.screen = "splash"
        driver.windows.insert(0, _t3_window())
        return 7171

    return MtpRunner(engine, perception=FakePerception() if perception == "fake" else perception,
                     engram=engram, sleep_fn=lambda s: None,
                     resolve_launch=lambda q: (["t3code"], {}, "desktop:t3code"), spawn_fn=spawn)


class OpaquePipelineTest(unittest.TestCase):
    def test_full_opaque_pipeline_in_one_call(self):
        driver = OpaqueAppDriver(open_window=False)
        engram = FakeEngram()
        runner = make_runner(driver, engram=engram)
        # the splash becomes the home screen as soon as the window is polled for readiness
        orig_capture = driver.capture_visual

        def capture(window=None, *, annotate_som=True):
            snap = orig_capture(window, annotate_som=annotate_som)
            if driver.screen == "splash":
                driver.screen = "home"
            return snap
        driver.capture_visual = capture

        out = runner.run([
            {"op": "launch", "app": "t3code", "wait_ready": True},
            {"op": "read_screen", "mode": "auto"},
            {"op": "click_text", "match": "Ask anything", "remember_as": "chat_input"},
            {"op": "type", "text": "hola", "submit": True},
            {"op": "wait_settled"},
            {"op": "read_screen"},
        ])

        self.assertTrue(out["ok"], out)
        self.assertEqual((out["completed"], out["total"], out["failed_step"], out["error_code"]), (6, 6, None, None))
        self.assertEqual([s["op"] for s in out["steps"]],
                         ["launch", "read_screen", "click_text", "type", "wait_settled", "read_screen"])
        self.assertTrue(all(s["ok"] and isinstance(s["elapsed_ms"], int) for s in out["steps"]))
        # window pinned by id although its title changed after submit
        self.assertEqual(out["window"]["id"], T3_ID)
        self.assertEqual(out["window"]["title"], "hola - T3 Code")
        self.assertTrue(all(c[1] == T3_ID for c in driver.ops("capture_visual")))
        # OCR text was found: zero PNG goes back to the LLM
        self.assertIsNone(out["image_b64"])
        self.assertIsNone(out["image_mime"])
        self.assertIn("¿En qué puedo ayudarte?", out["screen_text"])
        # the click landed on the OCR centre translated to global coordinates
        self.assertEqual(driver.ops("click_xy"), [("click_xy", ORIGIN[0] + 200.0, ORIGIN[1] + 715.0)])
        self.assertEqual(driver.ops("type_text"), [("type_text", "hola", "foreground")])
        self.assertEqual(driver.ops("keys"), [("keys", "Return", "foreground")])
        self.assertIn(("focus_window", T3_ID), driver.calls)
        self.assertIn("wait_visual_ready", runner.perception.calls)
        self.assertIn("wait_visual_settled", runner.perception.calls)
        # Engram: profile recorded (0 controls) and the anchor remembered
        self.assertEqual(engram.profile["com.t3tools.T3Code"], [0])
        self.assertTrue(engram.used_ocr)
        self.assertEqual(engram.anchors[("com.t3tools.T3Code", "chat_input")],
                         {"text": "Ask anything", "rel": (200.0, 715.0), "win": SIZE})
        self.assertEqual(out["engram_hints"]["remembered"], ["chat_input"])
        self.assertIn("chat_input", out["engram_hints"]["anchors"])
        # the second auto read used the learned profile: one inspect only
        self.assertEqual(len(driver.ops("inspect")), 1)
        self.assertTrue(out["engram_hints"]["skip_structured"])

    def test_launch_reuses_window_and_returns_image_when_ocr_is_empty(self):
        driver = OpaqueAppDriver(screen="blank")
        runner = make_runner(driver)
        out = runner.run([{"op": "launch", "app": "T3 Code"}, {"op": "read_screen", "mode": "ocr"}])
        self.assertTrue(out["ok"])
        self.assertIn("reused window", out["steps"][0]["message"])
        self.assertEqual(out["image_b64"], base64.b64encode(b"PNG:blank").decode())
        self.assertEqual(out["image_mime"], "image/png")
        self.assertEqual(out["image_b64"], runner.ctx.last_image_b64)
        self.assertEqual(runner.ctx.last_png_bytes, b"PNG:blank")

    def test_return_image_always_and_include_image(self):
        out = make_runner(OpaqueAppDriver()).run(
            [{"op": "focus", "window": "T3 Code"}, {"op": "read_screen", "mode": "ocr"}], return_image="always")
        self.assertIsNotNone(out["image_b64"])
        out = make_runner(OpaqueAppDriver()).run(
            [{"op": "focus", "window": T3_ID}, {"op": "read_screen", "mode": "ocr", "include_image": True}])
        self.assertIsNotNone(out["image_b64"])

    def test_plain_callable_perception_is_accepted(self):
        calls = []
        perception = {
            "ocr": lambda png: calls.append("ocr") or _screen_lines(png),
            "wait_visual_ready": lambda grab, **k: grab(),
            "wait_visual_settled": lambda grab, **k: False,
        }
        driver = OpaqueAppDriver()
        out = make_runner(driver, perception=perception).run([
            {"op": "focus", "window": T3_ID}, {"op": "wait_ready"},
            {"op": "click_text", "match": "new chat"}, {"op": "wait_settled", "timeout_s": 1},
        ])
        self.assertEqual((out["completed"], out["error_code"]), (3, "not_settled"))
        self.assertEqual(driver.ops("click_xy"), [("click_xy", ORIGIN[0] + 65.0, ORIGIN[1] + 40.0)])
        self.assertIn("ocr", calls)

    def test_without_perception_degrades_to_vision_image(self):
        driver = OpaqueAppDriver()
        out = make_runner(driver, perception=None).run([
            {"op": "focus", "window": T3_ID}, {"op": "read_screen"},
            {"op": "wait_ready"}, {"op": "wait_settled"},
        ])
        self.assertTrue(out["ok"], out)
        self.assertIn("no local OCR", out["screen_text"])
        self.assertIsNotNone(out["image_b64"])  # the LLM needs the pixels when nothing can read them
        self.assertIn("no visual perception", out["steps"][2]["message"])


class SpeculativeRollbackTest(unittest.TestCase):
    def _assert_rolled_back(self, out, driver, code):
        self.assertFalse(out["ok"])
        self.assertEqual((out["completed"], out["failed_step"], out["error_code"]), (2, 2, code))
        self.assertEqual(len(out["steps"]), 3)
        self.assertEqual(out["steps"][2]["code"], code)
        self.assertEqual(driver.ops("type_text"), [])
        self.assertEqual(driver.ops("keys"), [])
        self.assertEqual(driver.ops("click_xy"), [])
        self.assertIn("Ask anything", out["screen_text"])
        self.assertIn("New chat", out["screen_text"])
        self.assertEqual(out["image_b64"], base64.b64encode(b"PNG:home").decode())

    def test_click_text_not_found_stops_the_batch(self):
        driver = OpaqueAppDriver()
        out = make_runner(driver).run([
            {"op": "launch", "app": "t3code"}, {"op": "read_screen", "mode": "ocr"},
            {"op": "click_text", "match": "No existe"},
            {"op": "type", "text": "x"}, {"op": "keys", "combo": "ctrl+l"},
        ])
        self._assert_rolled_back(out, driver, "text_not_found")

    def test_assert_text_failure_stops_the_batch(self):
        driver = OpaqueAppDriver()
        out = make_runner(driver).run([
            {"op": "launch", "app": "t3code"}, {"op": "read_screen", "mode": "ocr"},
            {"op": "assert_text", "contains": "Listo"},
            {"op": "click_text", "match": "Ask anything"}, {"op": "type", "text": "x"},
        ])
        self._assert_rolled_back(out, driver, "assertion_failed")

    def test_assert_text_passes_and_never_returns_image(self):
        out = make_runner(OpaqueAppDriver()).run(
            [{"op": "focus", "window": T3_ID}, {"op": "assert_text", "contains": "ask ANYTHING"},
             {"op": "assert_text", "contains": "nope", "refresh": False}], return_image="never")
        self.assertEqual((out["completed"], out["failed_step"]), (2, 2))
        self.assertIsNone(out["image_b64"])

    def test_stop_on_error_false_keeps_going(self):
        driver = OpaqueAppDriver()
        out = make_runner(driver).run([
            {"op": "focus", "window": T3_ID}, {"op": "click_text", "match": "No existe"},
            {"op": "type", "text": "x"},
        ], stop_on_error=False)
        self.assertFalse(out["ok"])
        self.assertEqual((out["completed"], out["failed_step"], len(out["steps"])), (2, 1, 3))
        self.assertEqual(driver.ops("type_text"), [("type_text", "x", "foreground")])

    def test_missing_anchor_is_invalidated(self):
        engram = FakeEngram(anchors={"No existe": {"cx": 1, "cy": 1}})
        out = make_runner(OpaqueAppDriver(), engram=engram).run(
            [{"op": "focus", "window": T3_ID}, {"op": "click_text", "match": "No existe"}])
        self.assertEqual(out["error_code"], "text_not_found")
        self.assertNotIn(("com.t3tools.T3Code", "No existe"), engram.anchors)
        self.assertEqual(out["engram_hints"]["invalidated"], ["No existe"])

    def test_driver_exception_becomes_internal_error(self):
        driver = OpaqueAppDriver()
        driver.click_xy = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
        out = make_runner(driver).run([{"op": "focus", "window": T3_ID},
                                       {"op": "click_xy", "x": 1, "y": 1}, {"op": "type", "text": "x"}])
        self.assertEqual((out["error_code"], out["failed_step"]), ("internal_error", 1))
        self.assertIn("boom", out["steps"][1]["message"])
        self.assertEqual(driver.ops("type_text"), [])


class RiskGuardTest(unittest.TestCase):
    def test_risky_click_text_requires_confirmation_before_clicking(self):
        for label in ("Post", "Eliminar"):
            driver = OpaqueAppDriver(screen="risky")
            out = make_runner(driver).run([
                {"op": "focus", "window": T3_ID}, {"op": "read_screen", "mode": "ocr"},
                {"op": "click_text", "match": label}, {"op": "type", "text": "x"},
            ], stop_on_error=False)  # confirmation_required halts even so
            self.assertEqual((out["error_code"], out["failed_step"], out["completed"]),
                             ("confirmation_required", 2, 2), label)
            self.assertEqual(len(out["steps"]), 3)
            self.assertEqual(driver.ops("click_xy"), [])
            self.assertEqual(driver.ops("type_text"), [])

    def test_confirmed_risky_click_executes(self):
        driver = OpaqueAppDriver(screen="risky")
        out = make_runner(driver).run([
            {"op": "focus", "window": T3_ID},
            {"op": "click_text", "match": "Post", "confirmed": True},
        ])
        self.assertTrue(out["ok"], out)
        self.assertEqual(driver.ops("click_xy"), [("click_xy", ORIGIN[0] + 600.0, ORIGIN[1] + 740.0)])

    def test_delegated_mode_does_not_block(self):
        driver = OpaqueAppDriver(screen="risky")
        out = make_runner(driver, risk_mode="delegated").run(
            [{"op": "focus", "window": T3_ID}, {"op": "click_text", "match": "Eliminar"}])
        self.assertTrue(out["ok"], out)

    def test_structured_risky_button_is_blocked_then_pressed_when_confirmed(self):
        elements = [Element(0, "push button", "Delete draft"), Element(0, "push button", "Save")]
        driver = OpaqueAppDriver(elements=elements)
        out = make_runner(driver).run([{"op": "focus", "window": T3_ID}, {"op": "read_screen"},
                                       {"op": "click_text", "match": "delete draft"}])
        self.assertEqual(out["error_code"], "confirmation_required")
        self.assertEqual(driver.ops("press"), [])
        out = make_runner(driver).run([{"op": "focus", "window": T3_ID}, {"op": "read_screen"},
                                       {"op": "click_text", "match": "Save"},
                                       {"op": "click_text", "match": "delete draft", "confirmed": True}])
        self.assertTrue(out["ok"], out)
        self.assertIn("(structured)", out["steps"][2]["message"])
        self.assertEqual(driver.ops("click_xy"), [])


def _words(y: int, *spec: tuple[str, int, int]) -> dict[str, Any]:
    """A tesseract-like line from ``(word, x, w)``; words are 12 px high."""
    x0, x1 = spec[0][1], spec[-1][1] + spec[-1][2]
    return {"text": " ".join(t for t, _, _ in spec), "x": x0, "y": y, "w": x1 - x0, "h": 12,
            "words": tuple((t, x, y, w, 12) for t, x, w in spec)}


class FoundTextRiskTest(unittest.TestCase):
    """T22a: RiskGuard judges the text click_text FOUND, not only the text it was asked for."""

    BUTTON = _words(400, ("Eliminar", 100, 56), ("cuenta", 161, 46))  # 5 px word gap
    MENU = _words(10, ("Archivo", 10, 50), ("Enviar", 90, 44), ("Ver", 164, 22))  # menu bar: 30 px apart

    def _click(self, lines, match, **step):
        driver = OpaqueAppDriver()
        perception = {"ocr_png": lambda png: ([dict(ln) for ln in lines], "fake")}
        out = make_runner(driver, perception=perception).run(
            [{"op": "focus", "window": T3_ID}, {"op": "click_text", "match": match, **step}])
        return driver, out

    def _assert_blocked(self, lines, match, found):
        driver, out = self._click(lines, match)
        self.assertEqual(out["error_code"], "confirmation_required", (match, out["steps"]))
        self.assertIn(f"'{found}'", out["steps"][1]["message"])
        self.assertEqual(driver.ops("click_xy"), [])
        driver, out = self._click(lines, match, confirmed=True)
        self.assertTrue(out["ok"], out)
        self.assertEqual(len(driver.ops("click_xy")), 1)

    def test_partial_and_typo_hits_on_a_risky_word_are_blocked(self):
        line = {"text": "Eliminar", "x": 100, "y": 400, "w": 56, "h": 12}
        self._assert_blocked([line], "Elim", "Eliminar")
        self._assert_blocked([line], "Eliminer", "Eliminar")

    def test_word_of_a_risky_button_label_is_blocked_with_and_without_word_boxes(self):
        self._assert_blocked([self.BUTTON], "cuenta", "Eliminar cuenta")
        line = {k: v for k, v in self.BUTTON.items() if k != "words"}  # RapidOCR: one box per label
        self._assert_blocked([line], "cuenta", "Eliminar cuenta")

    def test_neighbouring_menu_items_stay_separate(self):
        driver, out = self._click([self.MENU], "Ver")
        self.assertTrue(out["ok"], out)
        self.assertEqual(driver.ops("click_xy"), [("click_xy", ORIGIN[0] + 175.0, ORIGIN[1] + 16.0)])

    def test_risky_words_far_away_on_the_same_line_do_not_stop(self):
        line = _words(300, ("Cancelar", 10, 56), ("cambios", 71, 50), ("Eliminar", 600, 56))
        _, out = self._click([line], "cambios")
        self.assertTrue(out["ok"], out)

    def test_running_prose_judges_only_the_hit(self):
        text = "si quieres borrar el historial abre los ajustes".split()
        line = _words(200, *[(w, 10 + 60 * i, 55) for i, w in enumerate(text)])
        _, out = self._click([line], "ajustes")
        self.assertTrue(out["ok"], out)
        _, out = self._click([line], "borr")
        self.assertEqual(out["error_code"], "confirmation_required")
        plain = {k: v for k, v in line.items() if k != "words"}  # same, without word boxes
        _, out = self._click([plain], "ajustes")
        self.assertTrue(out["ok"], out)

    def test_non_editable_controls_of_any_role_are_blocked_by_their_label(self):
        for role in ("menuitem", "switch", "radio", "option", "combobox", "generic", "menuitemradio"):
            driver = OpaqueAppDriver(elements=[Element(0, role, "Delete account")])
            steps = [{"op": "focus", "window": T3_ID}, {"op": "read_screen", "mode": "structured"},
                     {"op": "click_text", "match": "account"}]
            out = make_runner(driver).run(steps)
            self.assertEqual(out["error_code"], "confirmation_required", (role, out["steps"]))
            self.assertIn("'Delete account'", out["steps"][2]["message"])
            self.assertEqual(driver.ops("press"), [])
            steps[2]["confirmed"] = True
            self.assertTrue(make_runner(driver).run(steps)["ok"], role)

    def test_a_card_with_running_text_is_not_a_risky_button(self):
        card = Element(0, "generic", "Ana Pérez shared a new post about 3D printing yesterday")
        steps = [{"op": "focus", "window": T3_ID}, {"op": "read_screen", "mode": "structured"},
                 {"op": "click_text", "match": "Ana Pérez"}]
        out = make_runner(OpaqueAppDriver(elements=[card])).run(steps)
        self.assertTrue(out["ok"], out["steps"])

    def test_editable_controls_are_not_blocked_by_their_label(self):
        for element in (Element(0, "entry", "Send to"), Element(0, "textbox", "Send to"),
                        Element(0, "searchbox", "Send to"),
                        Element(0, "combobox", "Send to", attributes={"tag": "input"})):
            driver = OpaqueAppDriver(elements=[element])
            out = make_runner(driver).run([{"op": "focus", "window": T3_ID}, {"op": "read_screen", "mode": "structured"},
                                           {"op": "click_text", "match": "to"}])
            self.assertTrue(out["ok"], (element.role, out["steps"]))

    def test_maximize_recovery_judges_the_new_hit(self):
        for confirmed in (False, True):
            driver = MaximizeDriver()
            perception = _maximize_perception(driver)
            narrow = [{"text": "chat", "x": 20, "y": 30, "w": 40, "h": 20}]
            wide = [{"text": "Eliminar chat", "x": 60, "y": 50, "w": 120, "h": 20}]
            perception["ocr_png"] = lambda png: ([dict(ln) for ln in (wide if b"wide" in png else narrow)], "fake")
            out = make_runner(driver, perception=perception).run([
                {"op": "focus", "window": T3_ID}, {"op": "click_text", "match": "chat", "confirmed": confirmed},
                {"op": "wait_settled", "timeout_s": 1}])
            self.assertEqual(out["ok"], confirmed, out["steps"])
            self.assertEqual(len(driver.ops("click_xy")), 2 if confirmed else 1)
            if not confirmed:
                self.assertEqual(out["error_code"], "confirmation_required")
                self.assertIn("'Eliminar chat'", out["steps"][2]["message"])
            self.assertEqual(driver.width, SIZE[0])


class EngramSkipStructuredTest(unittest.TestCase):
    def test_skip_structured_goes_straight_to_ocr(self):
        driver = OpaqueAppDriver()
        engram = FakeEngram(skip=True)
        out = make_runner(driver, engram=engram).run([{"op": "focus", "window": T3_ID},
                                                      {"op": "read_screen", "mode": "auto"}])
        self.assertTrue(out["ok"])
        self.assertEqual(driver.ops("inspect"), [])
        self.assertEqual(driver.captures, 1)
        self.assertIn("skip_structured", out["steps"][1]["message"])
        self.assertIn("Ask anything@200,715", out["screen_text"])
        self.assertEqual(engram.profile, {})

    def test_without_skip_tries_structured_first_and_records_profile(self):
        driver = OpaqueAppDriver(elements=[Element(0, "push button", "Send"), Element(0, "entry", "Message"),
                                           Element(0, "push button", "Attach"), Element(0, "link", "Help")])
        engram = FakeEngram()  # four controls: fewer on this large window would add OCR
        out = make_runner(driver, engram=engram).run([{"op": "focus", "window": T3_ID}, {"op": "read_screen"}])
        self.assertTrue(out["ok"])
        self.assertEqual(len(driver.ops("inspect")), 1)
        self.assertEqual(driver.captures, 0)
        self.assertEqual(engram.profile, {"com.t3tools.T3Code": [4]})
        self.assertIn("pbtn|Send", out["screen_text"])
        self.assertIn("pbtn=push button", out["screen_text"])
        self.assertIsNone(out["image_b64"])

    def test_skip_is_ignored_without_ocr(self):
        driver = OpaqueAppDriver(elements=[Element(0, "push button", "Send")])
        make_runner(driver, perception=None, engram=FakeEngram(skip=True)).run(
            [{"op": "focus", "window": T3_ID}, {"op": "read_screen"}])
        self.assertEqual(len(driver.ops("inspect")), 1)

    def test_broken_engram_never_breaks_the_batch(self):
        def boom(*a, **k):
            raise RuntimeError("db locked")
        engram = {"should_skip_structured": boom, "record_inspect": boom, "hints": boom}
        out = make_runner(OpaqueAppDriver(), engram=engram).run([{"op": "focus", "window": T3_ID},
                                                                 {"op": "read_screen"}])
        self.assertTrue(out["ok"], out)


class GuardsTest(unittest.TestCase):
    def test_click_xy_out_of_bounds_and_relative_translation(self):
        driver = OpaqueAppDriver()
        out = make_runner(driver).run([{"op": "focus", "window": T3_ID}, {"op": "read_screen", "mode": "ocr"},
                                       {"op": "click_xy", "x": 2410 + 50, "y": 969 + 50}])
        self.assertEqual((out["error_code"], out["failed_step"]), ("out_of_bounds", 2))
        self.assertEqual(driver.ops("click_xy"), [])
        out = make_runner(driver).run([{"op": "focus", "window": T3_ID}, {"op": "click_xy", "x": 50, "y": 60},
                                       {"op": "click_xy", "x": 5, "y": 6, "coord_space": "global"}])
        self.assertTrue(out["ok"], out)
        self.assertEqual(driver.ops("click_xy"), [("click_xy", 2460.0, 1029.0), ("click_xy", 5.0, 6.0)])

    def test_scroll_translates_point_and_checks_bounds(self):
        driver = OpaqueAppDriver()
        out = make_runner(driver).run([{"op": "focus", "window": T3_ID},
                                       {"op": "scroll", "direction": "down", "x": 10, "y": 20}])
        self.assertTrue(out["ok"], out)
        out = make_runner(driver).run([{"op": "focus", "window": T3_ID},
                                       {"op": "scroll", "direction": "down", "x": -1, "y": 20}])
        self.assertEqual(out["error_code"], "out_of_bounds")

    def test_background_raw_input_is_refused(self):
        for step in ({"op": "click_text", "match": "Ask anything"}, {"op": "type", "text": "hola"},
                     {"op": "keys", "combo": "ctrl+l"}, {"op": "click_xy", "x": 1, "y": 1}):
            driver = OpaqueAppDriver()
            out = make_runner(driver).run([{"op": "focus", "window": T3_ID},
                                           {**step, "delivery_mode": "background"}])
            self.assertEqual((out["error_code"], out["failed_step"]), ("foreground_required", 1), step)
            for name in ("click_xy", "type_text", "keys", "press"):
                self.assertEqual(driver.ops(name), [], (step, name))

    def test_press_and_fill_go_through_engine_safety(self):
        elements = [Element(0, "push button", "Post"), Element(0, "entry", "Message")]
        driver = OpaqueAppDriver(elements=elements)
        out = make_runner(driver).run([{"op": "focus", "window": T3_ID}, {"op": "read_screen", "mode": "structured"},
                                       {"op": "fill", "index": 1, "text": "hi"}, {"op": "press", "index": 0}])
        self.assertEqual((out["completed"], out["error_code"]), (3, "confirmation_required"))
        self.assertTrue(out["steps"][2]["ok"])
        self.assertEqual(out["steps"][3]["code"], "confirmation_required")

    def test_unknown_window_fails_cleanly(self):
        out = make_runner(OpaqueAppDriver()).run([{"op": "focus", "window": "nope"}])
        self.assertEqual((out["error_code"], out["window"]), ("window_not_found", None))

    def test_launch_unknown_app(self):
        runner = make_runner(OpaqueAppDriver(open_window=False))
        runner._resolve_launch = lambda q: (_ for _ in ()).throw(FileNotFoundError(f"no app '{q}'"))
        out = runner.run([{"op": "launch", "app": "ghost"}])
        self.assertEqual(out["error_code"], "app_not_found")


class ControlsFirstDriver(OpaqueAppDriver):
    controls_first = True

    def __init__(self, elements):
        super().__init__(elements=elements)
        self.presses = []

    def press(self, element, *, delivery_mode="background"):
        self.presses.append(element.label)
        return super().press(element, delivery_mode=delivery_mode)


class ControlsFirstTest(unittest.TestCase):
    FOCUS = {"op": "focus", "window": T3_ID}

    def run_click(self, driver, match, **step):
        perception = FakePerception()
        out = make_runner(driver, perception=perception).run(
            [self.FOCUS, {"op": "click_text", "match": match, **step}], return_image="never")
        return out, perception

    def test_first_button_click_presses_without_capture_or_ocr(self):
        driver = ControlsFirstDriver([Element(0, "button", "Guardar")])
        out, perception = self.run_click(driver, "Guardar")
        self.assertTrue(out["ok"], out)
        self.assertEqual(driver.presses, ["Guardar"])
        self.assertEqual(driver.captures, 0)
        self.assertEqual(perception.calls, [])
        self.assertIn("(structured)", out["steps"][1]["message"])

    def test_clear_label_borrar_still_takes_the_structured_path(self):
        driver = ControlsFirstDriver([
            Element(0, "button", "Borrar", attributes={"automation_id": "clearButton"})])
        out, perception = self.run_click(driver, "Borrar")
        self.assertTrue(out["ok"], out)
        self.assertEqual(driver.presses, ["Borrar"])
        self.assertEqual(driver.captures, 0)
        self.assertEqual(perception.calls, [])

    def test_list_item_target_falls_back_to_the_old_ocr_path(self):
        driver = ControlsFirstDriver([Element(0, "list item", "New chat")])
        out, perception = self.run_click(driver, "New chat")
        self.assertTrue(out["ok"], out)
        self.assertEqual(driver.presses, [])
        self.assertEqual(len(driver.ops("click_xy")), 1)
        self.assertGreaterEqual(driver.captures, 1)
        self.assertIn("ocr_png", perception.calls)

    def test_double_click_falls_back_to_the_old_ocr_path(self):
        driver = ControlsFirstDriver([Element(0, "button", "New chat")])
        out, perception = self.run_click(driver, "New chat", click_count=2)
        self.assertTrue(out["ok"], out)
        self.assertEqual(driver.presses, [])
        self.assertEqual(len(driver.ops("click_xy")), 1)
        self.assertGreaterEqual(driver.captures, 1)
        self.assertIn("ocr_png", perception.calls)

    def test_no_answer_falls_back_to_the_old_ocr_path(self):
        driver = ControlsFirstDriver([Element(0, "button", "No")])
        perception = {"ocr_png": lambda png: ([{"text": "No", "x": 40, "y": 50, "w": 30, "h": 20}], "fake")}
        out = make_runner(driver, perception=perception).run(
            [self.FOCUS, {"op": "click_text", "match": "No"}], return_image="never")
        self.assertTrue(out["ok"], out)
        self.assertEqual(driver.presses, [])
        self.assertEqual(len(driver.ops("click_xy")), 1)
        self.assertGreaterEqual(driver.captures, 1)

    def test_without_controls_first_the_old_path_never_reads_controls(self):
        driver = OpaqueAppDriver(elements=[Element(0, "button", "New chat")])
        out, perception = self.run_click(driver, "New chat")
        self.assertTrue(out["ok"], out)
        self.assertEqual(driver.ops("inspect"), [])
        self.assertGreaterEqual(driver.captures, 1)
        self.assertIn("ocr_png", perception.calls)
        self.assertEqual(len(driver.ops("click_xy")), 1)

    def test_risky_eliminar_still_asks_and_presses_nothing(self):
        driver = ControlsFirstDriver([Element(0, "button", "Eliminar")])
        out, _ = self.run_click(driver, "Eliminar")
        self.assertEqual(out["error_code"], "confirmation_required", out["steps"])
        self.assertEqual(driver.presses, [])
        self.assertEqual(driver.ops("click_xy"), [])


class ValidationTest(unittest.TestCase):
    def test_invalid_programs_raise_value_error(self):
        bad = [
            [], "launch", [{"op": "launch", "app": "x"}] * (MAX_STEPS + 1), ["launch"], [{"app": "x"}],
            [{"op": "teleport"}], [{"op": "launch"}], [{"op": "launch", "app": "  "}],
            [{"op": "launch", "app": "x", "colour": "red"}], [{"op": "read_screen", "mode": "telepathy"}],
            [{"op": "click_xy", "x": "1", "y": 2}], [{"op": "type", "text": "x", "submit": "yes"}],
            [{"op": "press", "index": True}], [{"op": "scroll", "direction": "up", "x": 1}],
        ]
        for steps in bad:
            with self.assertRaises(ValueError, msg=repr(steps)[:80]):
                validate_steps(steps)
        with self.assertRaises(ValueError):
            make_runner(OpaqueAppDriver()).run([{"op": "keys", "combo": "a"}], return_image="sometimes")

    def test_defaults_are_filled_and_nulls_mean_omitted(self):
        steps = validate_steps([{"op": "launch", "app": "t3code", "settle_ms": None},
                                {"op": "press", "index": 2.0}, {"op": "focus", "window": 7171}])
        self.assertEqual(steps[0], {"op": "launch", "app": "t3code", "args": None, "reuse_existing": True,
                                    "focus": True, "wait_ready": True, "wait_seconds": 12.0, "settle_ms": 800})
        self.assertEqual(steps[1]["index"], 2)
        self.assertEqual(len(validate_steps([{"op": "keys", "combo": "a"}] * MAX_STEPS)), MAX_STEPS)

    def test_keys_alias_and_launch_args_validation(self):
        steps = validate_steps([
            {"op": "keys", "keys": "ctrl+i"},
            {"op": "launch", "app": "orca-slicer", "args": ["/tmp/model.stl"]},
            {"op": "launch", "app": "orca-slicer", "args": ["/tmp/model.stl"], "reuse_existing": True},
        ])
        self.assertEqual(steps[0]["combo"], "ctrl+i")
        self.assertFalse(steps[1]["reuse_existing"])
        self.assertEqual(steps[1]["args"], ["/tmp/model.stl"])
        self.assertTrue(steps[2]["reuse_existing"])
        with self.assertRaises(ValueError):
            validate_steps([{"op": "launch", "app": "orca-slicer", "args": [123]}])

    def test_runner_imports_only_stdlib_and_kessel(self):
        allowed = ("kessel.core", "kessel.cli.stdio_server", "kessel.adapters.mcp")
        for node in ast.walk(ast.parse(RUNNER_PATH.read_text())):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else \
                [node.module] if isinstance(node, ast.ImportFrom) and node.module else []
            for name in names:
                self.assertNotIn(name.split(".")[0], {"gi", "PIL", "mcp", "pydantic", "anyio"})
                self.assertNotIn("hermes", name)
                self.assertNotIn("kessel.drivers", name)
                if name.split(".")[0] == "kessel":
                    self.assertTrue(name == "kessel" or any(name == a or name.startswith(a + ".") for a in allowed),
                                    name)


class FindTextMatchTest(unittest.TestCase):
    def test_prefers_exact_then_prefix_and_ignores_accents(self):
        lines = [{"text": "Ask anything you want"}, {"text": "ask anything"}, {"text": "Configuración"}]
        self.assertEqual(default_find_text_match(lines, "Ask anything")["text"], "ask anything")
        self.assertEqual(default_find_text_match(lines, "configuracion")["text"], "Configuración")
        self.assertIsNone(default_find_text_match(lines, "Listo"))

    def test_fuzzy_handles_single_char_ocr_typo(self):
        lines = [{"text": "psk anything. @ Files, $ skills, / commands", "cx": 411, "cy": 370},
                 {"text": "Sale", "cx": 10, "cy": 10}]
        self.assertEqual(default_find_text_match(lines, "Ask anything")["cx"], 411)
        self.assertIsNone(default_find_text_match(lines, "Save"))


class LiveQaFixesTest(unittest.TestCase):
    def test_launch_passes_extra_args_and_spawns_even_if_window_exists(self):
        driver = OpaqueAppDriver(open_window=True)
        resolved: list[tuple[str, tuple[str, ...]]] = []
        spawned: list[list[str]] = []

        def resolve(q, *, extra_args=()):
            resolved.append((q, tuple(extra_args)))
            return (["orca-slicer", *extra_args], {}, "desktop:orca-slicer")

        def spawn(argv, *, extra_env=None):
            spawned.append(list(argv))
            driver.windows.append(Window("0xnew", 8888, "orca-slicer", "Untitled - OrcaSlicer",
                                         workspace="7", focused=True,
                                         rect=Rect(*ORIGIN, *SIZE, global_rect=(*map(float, ORIGIN), *map(float, SIZE)))))
            return 8888

        runner = MtpRunner(KesselEngine(driver), perception=FakePerception(), sleep_fn=lambda _: None,
                           resolve_launch=resolve, spawn_fn=spawn)
        out = runner.run([{"op": "launch", "app": "orca-slicer", "args": ["/tmp/caja.stl"]}])
        self.assertTrue(out["ok"], out)
        self.assertEqual(resolved, [("orca-slicer", ("/tmp/caja.stl",))])
        self.assertEqual(spawned, [["orca-slicer", "/tmp/caja.stl"]])
        self.assertEqual(out["window"]["id"], "0xnew")

    def test_launch_auto_rebinds_when_splash_window_is_replaced_by_main_window(self):
        driver = OpaqueAppDriver(open_window=False)
        splash = Window("0xsplash", 9001, "orca-slicer", "", workspace="7", focused=True,
                        rect=Rect(0, 0, 400, 200, global_rect=(0.0, 0.0, 400.0, 200.0)))
        main_win = Window("0xmain", 9001, "orca-slicer", "Untitled - OrcaSlicer", workspace="7", focused=True,
                          rect=Rect(*ORIGIN, *SIZE, global_rect=(*map(float, ORIGIN), *map(float, SIZE))))

        def spawn(argv, *, extra_env=None):
            driver.windows.insert(0, splash)
            return 9001

        orig_capture = driver.capture_visual
        swapped = [False]

        def capture(window=None, *, annotate_som=True):
            if window and window.id == "0xsplash" and not swapped[0]:
                swapped[0] = True
                driver.windows.remove(splash)
                driver.windows.insert(0, main_win)
                return Snapshot("", window, [], width=0, height=0, mode="vision", image_b64=None, note="window gone")
            return orig_capture(window, annotate_som=annotate_som)

        driver.capture_visual = capture
        runner = MtpRunner(KesselEngine(driver), perception=FakePerception(), sleep_fn=lambda _: None,
                           resolve_launch=lambda q: (["orca-slicer"], {}, "desktop:orca-slicer"), spawn_fn=spawn)
        out = runner.run([
            {"op": "launch", "app": "orca-slicer", "wait_ready": True},
            {"op": "read_screen"},
        ])
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["window"]["id"], "0xmain")
        self.assertEqual(out["window"]["title"], "Untitled - OrcaSlicer")
        self.assertIn("0xmain", out["steps"][0]["message"])

    def test_wait_settled_smart_require_change_without_prior_action(self):
        driver = OpaqueAppDriver()
        seen_req: list[bool] = []

        class SpyPerception(FakePerception):
            def wait_visual_settled(self, grab_png, *, baseline_png=None, require_change=True,
                                    stable_ms=1200, timeout_s=25.0):
                seen_req.append(require_change)
                return super().wait_visual_settled(grab_png, baseline_png=baseline_png,
                                                   require_change=require_change,
                                                   stable_ms=stable_ms, timeout_s=timeout_s)

        # No prior action or capture -> require_change resolves to False -> succeeds on stable screen
        out1 = make_runner(driver, perception=SpyPerception()).run([
            {"op": "focus", "window": T3_ID},
            {"op": "wait_settled", "stable_ms": 500, "timeout_s": 5},
            {"op": "read_screen"},
        ])
        self.assertTrue(out1["ok"], out1)
        self.assertEqual(seen_req[-1], False)

        # Explicit require_change=True is still honored and fails on unchanged screen
        out2 = make_runner(driver, perception=SpyPerception()).run([
            {"op": "focus", "window": T3_ID},
            {"op": "wait_settled", "require_change": True, "timeout_s": 1},
        ])
        self.assertFalse(out2["ok"])
        self.assertEqual(out2["error_code"], "not_settled")
        self.assertEqual(seen_req[-1], True)

        # After a mutating op (keys alias!) -> require_change defaults to True
        out3 = make_runner(driver, perception=SpyPerception()).run([
            {"op": "focus", "window": T3_ID},
            {"op": "keys", "keys": "ctrl+i"},
            {"op": "wait_settled", "timeout_s": 1},
        ])
        self.assertEqual(out3["error_code"], "not_settled")
        self.assertEqual(seen_req[-1], True)
        self.assertIn(("keys", "ctrl+i", "foreground"), driver.calls)

    def test_splash_rebind_never_grabs_preexisting_chat_window(self):
        driver = OpaqueAppDriver(open_window=False)
        chat_win = Window("0xchat", 9772, "antigravity", "Orca Slicer STL Slice - kessel", workspace="7",
                          focused=True, rect=Rect(0, 0, 720, 786, global_rect=(0.0, 0.0, 720.0, 786.0)))
        driver.windows.insert(0, chat_win)
        splash = Window("0xsplash", 9001, "orca-slicer", "", workspace="7", focused=True,
                        rect=Rect(0, 0, 400, 200, global_rect=(0.0, 0.0, 400.0, 200.0)))
        main_win = Window("0xmain", 9001, "orca-slicer", "*Untitled - OrcaSlicer", workspace="7", focused=True,
                          rect=Rect(*ORIGIN, *SIZE, global_rect=(*map(float, ORIGIN), *map(float, SIZE))))

        def spawn(argv, *, extra_env=None):
            driver.windows.append(splash)
            return 9001

        calls = [0]
        orig_capture = driver.capture_visual

        def capture(window=None, *, annotate_som=True):
            calls[0] += 1
            # Simulate the 100ms gap where splash closes BEFORE main window appears
            if calls[0] == 1 and splash in driver.windows:
                driver.windows.remove(splash)
                return Snapshot("", window, [], width=0, height=0, mode="vision", image_b64=None, note="gone")
            if calls[0] == 2 and main_win not in driver.windows:
                driver.windows.append(main_win)
            return orig_capture(window, annotate_som=annotate_som)

        class MultiPollPerception(FakePerception):
            def wait_visual_ready(self, grab_png, *, stable_ms=800, timeout_s=15.0):
                grab_png()  # triggers splash close gap (must NOT bind to 0xchat!)
                grab_png()  # main window appears
                shot = grab_png()
                return shot, {"ready": shot is not None}

        driver.capture_visual = capture
        runner = MtpRunner(KesselEngine(driver), perception=MultiPollPerception(), sleep_fn=lambda _: None,
                           resolve_launch=lambda q, extra_args=(): (["orca-slicer", *extra_args], {}, "desktop:orca"),
                           spawn_fn=spawn)
        out = runner.run([{"op": "launch", "app": "orca-slicer", "args": ["/tmp/a.stl"], "wait_ready": True}])
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["window"]["id"], "0xmain")
        self.assertNotEqual(out["window"]["id"], "0xchat")

    def test_nested_op_dict_focus_app_alias_and_no_change_detected(self):
        steps = validate_steps([
            {"op": "focus", "app": "orca-slicer"},
            {"op": "click_text", "click_text": {"match": "Slice plate"}},
        ])
        self.assertEqual(steps[0]["window"], "orca-slicer")
        self.assertEqual(steps[1]["match"], "Slice plate")

        driver = OpaqueAppDriver()
        perc = {
            "ocr_png": lambda png: (_screen_lines(png), "fake"),
            "wait_visual_settled": lambda grab, **kw: (grab(), {
                "settled": False, "changed": False, "no_change": True, "elapsed_s": 5.0,
            }),
        }
        out = make_runner(driver, perception=perc).run([
            {"op": "focus", "app": T3_ID},
            {"op": "click_xy", "x": 100, "y": 100},
            {"op": "wait_settled", "timeout_s": 60},
        ])
        self.assertFalse(out["ok"])
        self.assertEqual(out["error_code"], "no_change_detected")
        self.assertIn("No visual change started", out["steps"][2]["message"])

    def test_single_instance_warm_launch_with_args_reuses_existing_after_grace(self):
        driver = OpaqueAppDriver(open_window=True)
        t = [0.0]

        def advance(sec: float) -> None:
            t[0] += sec

        runner = MtpRunner(
            KesselEngine(driver), perception=FakePerception(), sleep_fn=advance, clock_fn=lambda: t[0],
            resolve_launch=lambda q, extra_args=(): (["t3code", *extra_args], {}, "desktop:t3code"),
            spawn_fn=lambda argv, *, extra_env=None: 7777,  # single-instance: spawns no new window
        )
        out = runner.run([{"op": "launch", "app": "t3code", "args": ["/tmp/f.txt"], "wait_seconds": 12}])
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["window"]["id"], T3_ID)
        self.assertLessEqual(t[0], 3.5)

    def test_wait_settled_after_launch_does_not_require_change_and_top_level_window(self):
        driver = OpaqueAppDriver(open_window=False)
        seen_req: list[bool] = []

        class SpyPerc(FakePerception):
            def wait_visual_ready(self, grab_png, *, stable_ms=800, timeout_s=15.0):
                shot = grab_png()
                return shot, {"ready": True}

            def wait_visual_settled(self, grab_png, *, baseline_png=None, require_change=True,
                                    stable_ms=1200, timeout_s=25.0):
                seen_req.append(require_change)
                return super().wait_visual_settled(grab_png, baseline_png=baseline_png,
                                                   require_change=require_change,
                                                   stable_ms=stable_ms, timeout_s=timeout_s)

        runner = make_runner(driver, perception=SpyPerc())
        out = runner.run([
            {"op": "launch", "app": "t3code", "wait_ready": True},
            {"op": "wait_settled", "stable_ms": 1500, "timeout_s": 25},
            {"op": "read_screen"},
        ])
        self.assertTrue(out["ok"], out)
        self.assertEqual(seen_req, [])  # visual readiness already settled: no second visual wait
        self.assertIn("screen already settled after launch", out["steps"][1]["message"])

        # Top-level window + lost_window -> window_not_visible
        lost_perc = {
            "ocr_png": lambda png: (_screen_lines(png), "fake"),
            "wait_visual_settled": lambda grab, **kw: (None, {"settled": False, "lost_window": True}),
        }
        out2 = make_runner(driver, perception=lost_perc).run(
            [{"op": "wait_settled", "timeout_s": 120}], window=T3_ID
        )
        self.assertFalse(out2["ok"])
        self.assertEqual(out2["error_code"], "window_not_visible")
        self.assertEqual(out2["window"]["id"], T3_ID)


class RealCollaboratorsTest(unittest.TestCase):
    """Wire the runner to the real stdlib-only Engram store and OCR line types when they exist."""

    def setUp(self):
        try:
            from kessel import perception
            from kessel.core.engram import EngramStore
        except ImportError as e:  # pragma: no cover - modules not present in this checkout
            self.skipTest(f"real collaborators unavailable: {e}")
        self.perception, self.EngramStore = perception, EngramStore

    def test_real_engram_and_find_text_match(self):
        OcrLine = self.perception.OcrLine
        perception = {
            "ocr_png": lambda png: ([OcrLine(**{k: v for k, v in l.items() if k in "xywh" or k == "text"})
                                     for l in _screen_lines(png)], "fake"),
            "find_text_match": self.perception.find_text_match,
        }
        engram = self.EngramStore(":memory:")
        driver = OpaqueAppDriver()
        out = make_runner(driver, perception=perception, engram=engram).run([
            {"op": "focus", "window": T3_ID}, {"op": "read_screen"},
            {"op": "click_text", "match": "Ask anything", "remember_as": "chat_input"},
        ])
        self.assertTrue(out["ok"], out)
        self.assertEqual(driver.ops("click_xy"), [("click_xy", ORIGIN[0] + 200.0, ORIGIN[1] + 715.0)])
        anchor = engram.lookup_anchor("com.t3tools.T3Code", "chat_input")
        self.assertIsNotNone(anchor)
        self.assertEqual(anchor.anchor_text, "Ask anything")
        self.assertIn("chat_input", str(out["engram_hints"].get("anchors")))
        engram.close()


class SettleReferenceTests(unittest.TestCase):
    """``wait_settled`` compares with the screen from before the action, whatever was read in between."""

    WAIT = {"op": "wait_settled"}

    def _run(self, steps, *, reacts=True, info=None, capture_ok=True, window=None):
        driver = OpaqueAppDriver()
        orig_keys, orig_capture = driver.keys, driver.capture_visual

        def keys(combo, *, delivery_mode="background"):
            if reacts:
                driver.screen = "answer"  # repainted before anyone can capture again
            return orig_keys(combo, delivery_mode=delivery_mode)

        def capture(window=None, *, annotate_som=True):
            snap = orig_capture(window, annotate_som=annotate_som)
            if not capture_ok and driver.screen == "home":
                snap.image_b64 = None
            return snap

        driver.keys, driver.capture_visual = keys, capture
        seen: list[dict[str, Any]] = []

        def settled(grab, *, baseline_png=None, before_png=None, require_change=True, **kw):
            seen.append({"baseline": baseline_png, "before": before_png, "require_change": require_change})
            shot = grab()
            if info is not None:
                return shot, dict(info)
            same = require_change and shot == baseline_png and before_png in (None, shot)
            return shot, {"settled": not same, "no_change": same, "elapsed_s": 5.0}

        perception = {"ocr_png": lambda png: (_screen_lines(png), "fake"), "wait_visual_settled": settled}
        out = make_runner(driver, perception=perception).run(steps, window=window)
        return driver, out, seen

    def test_action_without_a_previous_capture_takes_its_reference_first(self):
        _, out, seen = self._run([{"op": "keys", "combo": "ctrl+i"}, self.WAIT], window=T3_ID)
        self.assertTrue(out["ok"], out)
        self.assertEqual(seen[0]["baseline"], b"PNG:home")

    def test_reading_between_the_action_and_the_wait_keeps_the_earlier_reference(self):
        for first in ([], [{"op": "read_screen", "mode": "ocr"}]):
            _, out, seen = self._run([*first, {"op": "keys", "combo": "ctrl+i"},
                                      {"op": "read_screen", "mode": "ocr"}, self.WAIT], window=T3_ID)
            self.assertTrue(out["ok"], out)
            self.assertEqual(seen[0]["before"], b"PNG:home")

    def test_dead_action_still_reports_no_change(self):
        _, out, _ = self._run([{"op": "keys", "combo": "ctrl+i"}, self.WAIT], reacts=False, window=T3_ID)
        self.assertEqual(out["error_code"], "no_change_detected")

    def test_no_reference_capture_when_no_wait_follows(self):
        keys = {"op": "keys", "combo": "ctrl+i"}
        for tail in ([], [{**self.WAIT, "require_change": False}]):
            driver, _, _ = self._run([keys, *tail], window=T3_ID)
            before = driver.calls[:driver.calls.index(("keys", "ctrl+i", "foreground"))]
            self.assertNotIn("capture_visual", [c[0] for c in before])

    def test_reference_capture_does_not_become_the_returned_image(self):
        driver = OpaqueAppDriver()
        out = make_runner(driver, perception={}).run(
            [{"op": "type", "text": "hola", "submit": True}, self.WAIT], window=T3_ID, return_image="always")
        self.assertEqual(base64.b64decode(out["image_b64"]), b"PNG:answer")

    def test_unknown_reference_is_reported_instead_of_failing(self):
        steps = [{"op": "keys", "combo": "ctrl+i"}, self.WAIT]
        _, out, _ = self._run(steps, capture_ok=False, window=T3_ID)
        self.assertTrue(out["ok"], out)
        self.assertIn("cannot be confirmed", out["steps"][1]["message"])
        steps[1] = {**self.WAIT, "require_change": True}
        _, out, _ = self._run(steps, capture_ok=False, window=T3_ID)
        self.assertEqual(out["error_code"], "no_change_detected")

    def test_small_change_is_described(self):
        _, out, _ = self._run([{"op": "keys", "combo": "ctrl+i"}, self.WAIT], window=T3_ID,
                              info={"settled": True, "small_change": (60, 200, 14, 12)})
        self.assertTrue(out["ok"], out)
        self.assertIn("small change", out["steps"][1]["message"])
        self.assertIn("60,200 14x12", out["steps"][1]["message"])


class MaximizeDriver(OpaqueAppDriver):
    """Tiled window: ``toggle_maximize`` flips 720 <-> ``wide`` px; the wide screen has different OCR coords."""

    def __init__(self, *, width: int = SIZE[0], grows: bool = True, toggle_ok: bool = True) -> None:
        super().__init__(screen="home")
        self.width, self.grows, self.toggle_ok, self.wide = width, grows, toggle_ok, 1440
        self._apply()

    def _apply(self) -> None:
        w = self.windows[0]
        w.rect = Rect(*ORIGIN, self.width, SIZE[1], global_rect=(*map(float, ORIGIN), float(self.width), float(SIZE[1])))

    def toggle_maximize(self, window_id):
        self.calls.append(("toggle_maximize", window_id))
        if not self.toggle_ok:
            return ActionResult(False, "toggle_maximize", code="not_supported", message="nope")
        if self.grows or self.width != SIZE[0]:
            self.width = self.wide if self.width == SIZE[0] else SIZE[0]
            self._apply()
        return ActionResult(True, "toggle_maximize", data={"window": window_id})

    def capture_visual(self, window=None, *, annotate_som=True):
        snap = super().capture_visual(window, annotate_som=annotate_som)
        if self.width > SIZE[0]:
            snap.image_b64 = base64.b64encode(b"PNG:home_wide").decode()
        snap.width = self.width
        return snap


def _maximize_perception(driver: MaximizeDriver, *, settle_when_wide: bool = True) -> dict[str, Any]:
    def settled(grab, *, baseline_png=None, require_change=True, **kw):
        shot = grab()
        if driver.width > SIZE[0] and settle_when_wide:
            return shot, {"settled": True}
        return shot, {"settled": False, "no_change": True, "elapsed_s": 5.0}

    return {"ocr_png": lambda png: (_screen_lines(png), "fake"), "wait_visual_settled": settled}


class NarrowStructuredDriver(MaximizeDriver):
    """Responsive page: the search control only exists in the AT-SPI/DOM tree once the window is wide."""

    def __init__(self, **kw: Any) -> None:
        super().__init__(**kw)
        self.screen = "blank"
        self.search_button = Element(0, "button", "Search Wikipedia", native_ref=object())
        self.search_field = Element(0, "entry", "Search", attributes={"editable": True},
                                    rect=Rect(0, 0, 300, 30, global_rect=(ORIGIN[0] + 100.0, ORIGIN[1] + 40.0, 300.0, 30.0)))

    def inspect(self, window=None, *, seen_only=True, max_elements=200):
        self.calls.append(("inspect",))
        shown = [self.search_button, self.search_field] if self.width >= 1000 else []
        return Snapshot("", window, [replace(e) for e in shown])


class NarrowNotFoundRecoveryTests(unittest.TestCase):
    READ = [{"op": "focus", "window": T3_ID}, {"op": "read_screen", "mode": "structured"}]
    PRESS = [*READ, {"op": "click_text", "match": "Search Wikipedia"}]
    FIELD = [*READ, {"op": "click_text", "match": "Search"}]

    def _run(self, steps, *, risk_mode="enforce", **kw):
        driver = NarrowStructuredDriver(**kw)
        runner = make_runner(driver, perception={"ocr_png": lambda png: ([], "fake")}, risk_mode=risk_mode)
        return driver, runner, runner.run(steps)

    def test_structured_press_not_found_on_narrow_window_maximizes_retries_and_restores(self):
        driver, runner, out = self._run(self.PRESS)
        self.assertTrue(out["ok"], out)
        self.assertIn("pressed", out["steps"][-1]["message"])
        self.assertEqual(len(driver.ops("toggle_maximize")), 2)  # maximize + restore in finally
        self.assertEqual(driver.width, SIZE[0])
        self.assertIsNone(runner.ctx.auto_maximized_window_id)

    def test_structured_field_not_found_on_narrow_window_recovers(self):
        driver, _, out = self._run(self.FIELD)
        self.assertTrue(out["ok"], out)
        self.assertIn("'Search'", out["steps"][-1]["message"])
        self.assertEqual(len(driver.ops("toggle_maximize")), 2)
        self.assertEqual(driver.width, SIZE[0])

    def test_wide_window_never_maximizes(self):
        driver, _, out = self._run(self.PRESS, width=1000)
        self.assertTrue(out["ok"], out)  # found at width >= 1000: happy path
        driver, _, out = self._run([*self.READ, {"op": "click_text", "match": "Nope"}], width=1000)
        self.assertEqual(out["error_code"], "text_not_found")
        self.assertEqual(driver.ops("toggle_maximize"), [])

    def test_found_on_narrow_window_has_no_overhead(self):
        driver = NarrowStructuredDriver()
        driver.search_button.label = "Menu"
        driver.inspect = lambda window=None, **kw: Snapshot("", window, [replace(driver.search_button)])
        runner = make_runner(driver, perception={"ocr_png": lambda png: ([], "fake")})
        out = runner.run([*self.READ, {"op": "click_text", "match": "Menu"}])
        self.assertTrue(out["ok"], out)
        self.assertEqual(driver.ops("toggle_maximize"), [])

    def test_already_maximized_does_not_toggle_again(self):
        driver = NarrowStructuredDriver()
        runner = make_runner(driver, perception={"ocr_png": lambda png: ([], "fake")})
        out = runner.run([*self.READ, {"op": "click_text", "match": "Nope"}], maximize_temporarily=True)
        self.assertEqual(out["error_code"], "text_not_found")
        self.assertEqual(len(driver.ops("toggle_maximize")), 2)  # the proactive pair only, no retry cycle
        self.assertEqual(driver.width, SIZE[0])

    def test_confirmation_required_does_not_maximize(self):
        driver, _, out = self._run([*self.READ, {"op": "click_text", "match": "Eliminar cuenta"}])
        self.assertEqual(out["error_code"], "confirmation_required")
        self.assertEqual(driver.ops("toggle_maximize"), [])

    def test_still_missing_after_maximize_fails_and_restores(self):
        driver, _, out = self._run([*self.READ, {"op": "click_text", "match": "Nope"}])
        self.assertEqual(out["error_code"], "text_not_found")
        self.assertEqual(len(driver.ops("toggle_maximize")), 2)
        self.assertEqual(driver.width, SIZE[0])

    def test_no_growth_toggles_back_and_keeps_original_failure(self):
        driver, _, out = self._run(self.PRESS, grows=False)
        self.assertEqual(out["error_code"], "text_not_found")
        self.assertEqual(len(driver.ops("toggle_maximize")), 2)
        self.assertEqual(driver.width, SIZE[0])


class MaximizeRecoveryTests(unittest.TestCase):
    STEPS = [{"op": "focus", "window": T3_ID}, {"op": "click_text", "match": "New chat"},
             {"op": "wait_settled", "timeout_s": 1}]

    def _run(self, driver, **kw):
        runner = make_runner(driver, perception=_maximize_perception(driver, **kw))
        return runner, runner.run(self.STEPS)

    def test_narrow_window_recovers_via_temporary_maximize_and_restores(self):
        driver = MaximizeDriver()
        runner, out = self._run(driver)
        self.assertTrue(out["ok"], out)
        self.assertIn("recovered via temporary maximize", out["steps"][2]["message"])
        self.assertEqual(len(driver.ops("toggle_maximize")), 2)  # maximize + restore in finally
        self.assertEqual(driver.width, SIZE[0])
        clicks = [c for c in driver.calls if c[0] == "click_xy"]
        self.assertEqual(len(clicks), 2)
        self.assertEqual((clicks[1][1], clicks[1][2]), (ORIGIN[0] + 120, ORIGIN[1] + 60))
        self.assertIsNone(runner.ctx.auto_maximized_window_id)

    def test_wide_window_does_not_maximize(self):
        driver = MaximizeDriver(width=1440)
        _, out = self._run(driver, settle_when_wide=False)
        self.assertFalse(out["ok"])
        self.assertEqual(out["error_code"], "no_change_detected")
        self.assertEqual(driver.ops("toggle_maximize"), [])

    def test_toggle_failure_fails_cleanly_without_looping(self):
        driver = MaximizeDriver(toggle_ok=False)
        _, out = self._run(driver)
        self.assertEqual(out["error_code"], "no_change_detected")
        self.assertEqual(len(driver.ops("toggle_maximize")), 1)

    def test_no_growth_toggles_back_immediately(self):
        driver = MaximizeDriver(grows=False)
        _, out = self._run(driver)
        self.assertEqual(out["error_code"], "no_change_detected")
        self.assertEqual(len(driver.ops("toggle_maximize")), 2)
        self.assertEqual(len([c for c in driver.calls if c[0] == "click_xy"]), 1)

    def test_failed_recovery_still_restores_window(self):
        driver = MaximizeDriver()
        runner, out = self._run(driver, settle_when_wide=False)
        self.assertEqual(out["error_code"], "no_change_detected")
        self.assertEqual(len(driver.ops("toggle_maximize")), 2)
        self.assertEqual(driver.width, SIZE[0])
        self.assertIsNone(runner.ctx.auto_maximized_window_id)

    def test_other_mutating_op_clears_last_click_text(self):
        driver = MaximizeDriver()
        runner = make_runner(driver, perception=_maximize_perception(driver))
        out = runner.run([{"op": "focus", "window": T3_ID}, {"op": "click_text", "match": "New chat"},
                          {"op": "click_xy", "x": 10, "y": 10}, {"op": "wait_settled", "timeout_s": 1}])
        self.assertEqual(out["error_code"], "no_change_detected")
        self.assertEqual(driver.ops("toggle_maximize"), [])

    def test_maximize_temporarily_proactive_once_and_restores(self):
        driver = MaximizeDriver()
        runner = make_runner(driver, perception=_maximize_perception(driver))
        out = runner.run([{"op": "focus", "window": T3_ID}, {"op": "read_screen"},
                          {"op": "click_xy", "x": 10, "y": 10}, {"op": "click_text", "match": "New chat"}],
                         maximize_temporarily=True)
        self.assertTrue(out["ok"], out)
        ops = [c[0] for c in driver.calls]
        self.assertEqual(len(driver.ops("toggle_maximize")), 2)  # maximize once + restore once in finally
        first_toggle = ops.index("toggle_maximize")
        self.assertTrue(all(o != "click_xy" for o in ops[:first_toggle]))
        self.assertEqual(driver.width, SIZE[0])
        self.assertIsNone(runner.ctx.auto_maximized_window_id)

    def test_maximize_temporarily_noop_on_wide_window(self):
        driver = MaximizeDriver(width=1440)
        runner = make_runner(driver, perception=_maximize_perception(driver))
        out = runner.run([{"op": "focus", "window": T3_ID}, {"op": "read_screen"}], maximize_temporarily=True)
        self.assertTrue(out["ok"], out)
        self.assertEqual(driver.ops("toggle_maximize"), [])

    def test_maximize_temporarily_restores_on_step_error(self):
        driver = MaximizeDriver()
        runner = make_runner(driver, perception=_maximize_perception(driver))
        out = runner.run([{"op": "focus", "window": T3_ID}, {"op": "click_text", "match": "No such label"},
                          {"op": "read_screen"}], maximize_temporarily=True)
        self.assertFalse(out["ok"])
        self.assertEqual(len(driver.ops("toggle_maximize")), 2)
        self.assertEqual(driver.width, SIZE[0])
        self.assertIsNone(runner.ctx.auto_maximized_window_id)

    def test_rapidocr_fallback_on_tesseract_miss(self) -> None:
        driver = MaximizeDriver(width=1440)
        calls: list[str | None] = []

        def ocr_png(png, engine=None):
            calls.append(engine)
            if engine == "rapidocr":
                return ([{"text": "Slice plate", "x": 1200, "y": 40, "w": 80, "h": 20}], "rapidocr")
            return ([{"text": "Preview", "x": 200, "y": 40, "w": 60, "h": 20}], "tesseract")

        runner = make_runner(driver, perception={"ocr_png": ocr_png})
        out = runner.run([{"op": "focus", "window": T3_ID}, {"op": "click_text", "match": "Slice plate"}])
        self.assertTrue(out["ok"], out)
        self.assertEqual(calls, [None, "rapidocr", "tesseract_x2"])  # fallback engines run concurrently
        self.assertEqual(driver.ops("click_xy")[0][1:3], (1240.0 + ORIGIN[0], 50.0 + ORIGIN[1]))


    def test_enlarged_read_when_the_neural_one_misses_too(self) -> None:
        driver = MaximizeDriver(width=1440)
        calls: list[str | None] = []

        def ocr_png(png, engine=None):
            calls.append(engine)
            if engine == "tesseract_x2":
                return ([{"text": "15 %", "x": 1200, "y": 40, "w": 80, "h": 20}], "tesseract_x2")
            return ([{"text": "Preview", "x": 200, "y": 40, "w": 60, "h": 20}], "x")

        runner = make_runner(driver, perception={"ocr_png": ocr_png})
        out = runner.run([{"op": "focus", "window": T3_ID}, {"op": "click_text", "match": "15 %"}])
        self.assertTrue(out["ok"], out)
        self.assertEqual(calls, [None, "rapidocr", "tesseract_x2"])


class WaitAndClearTest(unittest.TestCase):
    def _runner(self, driver, screens=None, **kw):
        runner = make_runner(driver, **kw)
        ticks = iter(range(0, 10_000))
        runner._clock = lambda: next(ticks) * 0.5
        return runner

    def test_type_clear_selects_all_and_deletes_before_typing(self):
        driver = OpaqueAppDriver()
        out = make_runner(driver).run([{"op": "focus", "window": T3_ID},
                                       {"op": "type", "text": "x", "clear": True}])
        self.assertTrue(out["ok"], out)
        seq = [c[:2] for c in driver.calls if c[0] in ("keys", "type_text")]
        self.assertEqual(seq, [("keys", "ctrl+a"), ("keys", "BackSpace"), ("type_text", "x")])

    def test_type_without_clear_sends_no_keys(self):
        driver = OpaqueAppDriver()
        make_runner(driver).run([{"op": "focus", "window": T3_ID}, {"op": "type", "text": "x"}])
        self.assertEqual(driver.ops("keys"), [])

    def _repaint_on_capture(self, driver, n, screen):
        """The window changes on its n-th capture: polls of an unchanged frame are cached, so count frames."""
        real = driver.capture_visual

        def capture(*a, **kw):
            if driver.captures + 1 == n:
                driver.screen = screen
            return real(*a, **kw)

        driver.capture_visual = capture

    def test_wait_text_contains_polls_until_visible(self):
        driver = OpaqueAppDriver(screen="splash")
        self._repaint_on_capture(driver, 3, "home")
        runner = self._runner(driver, perception=FakePerception())
        out = runner.run([{"op": "focus", "window": T3_ID},
                          {"op": "wait_text", "contains": "new chat", "mode": "ocr"}])
        self.assertTrue(out["ok"], out)
        self.assertGreaterEqual(driver.captures, 3)

    def test_wait_text_until_gone(self):
        driver = OpaqueAppDriver(screen="home")
        self._repaint_on_capture(driver, 3, "blank")
        out = self._runner(driver, perception=FakePerception()).run(
            [{"op": "focus", "window": T3_ID}, {"op": "wait_text", "until_gone": "New chat", "mode": "ocr"}])
        self.assertTrue(out["ok"], out)

    def test_wait_text_timeout_sets_code_and_image(self):
        driver = OpaqueAppDriver(screen="home")
        out = self._runner(driver).run(
            [{"op": "focus", "window": T3_ID},
             {"op": "wait_text", "contains": "Never there", "timeout_s": 2, "mode": "ocr"}],
            return_image="on_failure")
        self.assertFalse(out["ok"])
        self.assertEqual(out["error_code"], "wait_text_timeout")
        self.assertIsNotNone(out["image_b64"])

    def test_wait_text_and_wait_window_validation(self):
        for steps in ([{"op": "wait_text"}], [{"op": "wait_text", "contains": "  "}],
                      [{"op": "wait_text", "until_gone": ""}], [{"op": "wait_window"}],
                      [{"op": "wait_window", "app": " ", "title": ""}],
                      [{"op": "wait_window", "title": "x", "timeout_s": "5"}]):
            with self.assertRaises(ValueError, msg=repr(steps)):
                validate_steps(steps)
        out = validate_steps([{"op": "wait_text", "until_gone": "Loading"}, {"op": "wait_window", "title": "Save"}])
        self.assertEqual((out[0]["poll_ms"], out[1]["focus"]), (400, True))

    def test_wait_window_binds_modal_dialog_and_focuses(self):
        driver = OpaqueAppDriver()
        dialog = Window("0x99", 7171, "com.t3tools.T3Code", "Save As", workspace="7")
        runner = self._runner(driver)
        calls = iter(range(100))
        real = driver.list_windows

        def list_windows():
            if next(calls) >= 2 and dialog not in driver.windows:
                driver.windows.insert(0, dialog)
            return real()

        driver.list_windows = list_windows
        out = runner.run([{"op": "focus", "window": T3_ID}, {"op": "wait_window", "title": "save as"}])
        self.assertTrue(out["ok"], out)
        self.assertEqual(runner.ctx.window_id, "0x99")
        self.assertIn(("focus_window", "0x99"), [c[:2] for c in driver.calls])

    def test_wait_window_prefers_new_window_over_pinned(self):
        driver = OpaqueAppDriver()
        driver.windows.insert(0, Window("0x77", 7171, "com.t3tools.T3Code", "Settings", workspace="7"))
        runner = self._runner(driver)
        out = runner.run([{"op": "focus", "window": T3_ID}, {"op": "wait_window", "app": "t3code", "focus": False}])
        self.assertTrue(out["ok"], out)
        self.assertEqual(runner.ctx.window_id, "0x77")

    def test_wait_window_timeout(self):
        out = self._runner(OpaqueAppDriver()).run([{"op": "wait_window", "title": "Nope", "timeout_s": 1}])
        self.assertFalse(out["ok"])
        self.assertEqual(out["error_code"], "window_timeout")


if __name__ == "__main__":
    unittest.main()
