"""Post-action verification latency: tight settle defaults, the settled frame reused by the read after it,
and OCR started on a settle candidate (never answered for a frame that changed)."""

import inspect
import threading
import time
import unittest

from unittest import mock

from kessel import perception as real_perception
from kessel.adapters.mcp.runner import OPS, TYPED_SMALL_SETTLE_S
from kessel.core.types import Element
from tests.unit.test_mtp_runner import SCREENS, T3_ID, FakePerception, OpaqueAppDriver, _screen_lines, make_runner


class Hooks(FakePerception):
    """OCR calls counted; wait_visual_settled offers its first frame to ``on_stable`` like the real one."""

    def __init__(self, driver, *, flip_to=None, gate=None):
        super().__init__()
        self.driver, self.flip_to, self.gate = driver, flip_to, gate
        self.ocr_frames, self.captures_at_settle = [], None
        self.settle_calls = 0
        self._lock = threading.Lock()

    def ocr_png(self, png):
        with self._lock:
            self.ocr_frames.append(png)
        if self.gate is not None and png == b"PNG:answer":
            self.gate.wait(2)  # the stale candidate's OCR is slow
        return _screen_lines(png), "fake"

    def wait_visual_settled(self, grab_png, *, baseline_png=None, require_change=True, stable_ms=600,
                            timeout_s=25.0, on_stable=None, **_):
        self.settle_calls += 1
        first = grab_png()
        if on_stable:
            on_stable(first)
        time.sleep(0.05)  # OCR runs while the screen is still
        if self.flip_to:
            self.driver.screen = self.flip_to
            first = grab_png()
        self.captures_at_settle = self.driver.captures
        return first, {"settled": True, "changed": True}


def _batch(runner):
    return runner.run([{"op": "focus", "window": T3_ID},
                       {"op": "read_screen", "mode": "ocr"},
                       {"op": "keys", "combo": "Return"},
                       {"op": "wait_settled"},
                       {"op": "read_screen", "mode": "ocr"}])


class Defaults(unittest.TestCase):
    def test_tight_defaults(self):
        self.assertEqual(OPS["wait_settled"]["stable_ms"][1], 600)
        params = inspect.signature(real_perception.wait_visual_settled).parameters
        self.assertEqual((params["stable_ms"].default, params["poll_ms"].default), (600, 120))

    def test_on_stable_gets_first_still_frame_once(self):
        frames, clock = iter([b"a", b"b", b"b", b"b", b"b", b"b"]), [0.0]
        seen = []
        fake_fp = lambda png: {"gray": None, "png": png}
        orig = (real_perception.frame_fingerprint, real_perception.frame_diff)
        real_perception.frame_fingerprint = fake_fp
        real_perception.frame_diff = lambda a, b: 0.0 if a["png"] == b["png"] else 9.0
        try:
            def sleep(s):
                clock[0] += s
            png, info = real_perception.wait_visual_settled(
                lambda: next(frames), require_change=False, stable_ms=300, poll_ms=100, on_stable=seen.append,
                sleep_fn=sleep, clock_fn=lambda: clock[0])
        finally:
            real_perception.frame_fingerprint, real_perception.frame_diff = orig
        self.assertTrue(info["settled"])
        self.assertEqual(seen, [b"b"])


class SettledFrameReuse(unittest.TestCase):
    def test_read_after_settle_reuses_frame_and_ocr(self):
        driver = OpaqueAppDriver(screen="home")
        perception = Hooks(driver)
        out = _batch(make_runner(driver, perception=perception))
        self.assertTrue(out["ok"], out)
        self.assertEqual(driver.captures, perception.captures_at_settle)  # no shot after the settle
        self.assertEqual(perception.ocr_frames.count(b"PNG:answer"), 1)  # speculative job served the read
        self.assertIn("Hola", out["screen_text"])

    def test_input_after_settle_drops_the_frame(self):
        driver = OpaqueAppDriver(screen="home")
        perception = Hooks(driver)
        out = make_runner(driver, perception=perception).run([
            {"op": "focus", "window": T3_ID}, {"op": "read_screen", "mode": "ocr"},
            {"op": "keys", "combo": "Return"}, {"op": "wait_settled"},
            {"op": "keys", "combo": "x"}, {"op": "read_screen", "mode": "ocr"}])
        self.assertTrue(out["ok"], out)
        self.assertGreater(driver.captures, perception.captures_at_settle)


class RedundantWaitSkip(unittest.TestCase):
    def test_wait_settled_after_launch_visual_ready_skips_visual_settle(self):
        driver = OpaqueAppDriver(open_window=False)
        perception = Hooks(driver)
        out = make_runner(driver, perception=perception).run([
            {"op": "launch", "app": "t3code", "wait_ready": True},
            {"op": "wait_settled"},
        ])
        self.assertTrue(out["ok"], out)
        self.assertEqual(perception.settle_calls, 0)
        self.assertIn("screen already settled after launch", out["steps"][1]["message"])

    def test_click_wait_text_settled_read_skips_wait_and_reuses_ocr(self):
        driver = OpaqueAppDriver(screen="home")
        perception = Hooks(driver)
        out = make_runner(driver, perception=perception).run([
            {"op": "focus", "window": T3_ID},
            {"op": "click_xy", "x": 10, "y": 10},
            {"op": "wait_text", "contains": "New chat", "mode": "ocr"},
            {"op": "wait_settled"},
            {"op": "read_screen", "mode": "ocr"},
        ])
        self.assertTrue(out["ok"], out)
        self.assertEqual(perception.settle_calls, 0)
        self.assertIn("screen already settled after wait_text", out["steps"][3]["message"])
        self.assertEqual(driver.captures, 2)  # click's pre-action capture + wait_text's single OCR frame
        self.assertEqual(perception.ocr_frames, [b"PNG:home"])  # read_screen reuses wait_text's OCR
        self.assertIn("New chat", out["screen_text"])

    def test_input_after_launch_still_runs_wait_settled_normally(self):
        driver = OpaqueAppDriver(open_window=False)
        perception = Hooks(driver)
        out = make_runner(driver, perception=perception).run([
            {"op": "launch", "app": "t3code", "wait_ready": True},
            {"op": "click_xy", "x": 10, "y": 10},
            {"op": "wait_settled"},
        ])
        self.assertTrue(out["ok"], out)
        self.assertEqual(perception.settle_calls, 1)
        self.assertEqual(out["steps"][2]["message"], "screen settled")


class StaleSpeculation(unittest.TestCase):
    def test_changed_frame_never_gets_old_text(self):
        driver = OpaqueAppDriver(screen="home")
        gate = threading.Event()
        perception = Hooks(driver, flip_to="risky", gate=gate)
        driver.screen = "home"
        # candidate = "answer" frame (slow OCR in flight), then the screen turns into "risky"
        real_wait = perception.wait_visual_settled

        def wait(grab, **kw):
            driver.screen = "answer"
            try:
                return real_wait(grab, **kw)
            finally:
                gate.set()

        perception.wait_visual_settled = wait
        out = _batch(make_runner(driver, perception=perception))
        self.assertTrue(out["ok"], out)
        self.assertIn("Eliminar", out["screen_text"])
        self.assertNotIn("Hola", out["screen_text"])
        self.assertIn(b"PNG:risky", perception.ocr_frames)




class SettleAfterWaitText(Hooks):
    """wait_settled lands on a frame that differs from the one wait_text OCRed."""

    def __init__(self, driver, *, next_screen="home"):
        super().__init__(driver)
        self.next_screen = next_screen

    def wait_visual_settled(self, grab_png, *, on_stable=None, **kw):
        self.driver.screen = self.next_screen
        png, info = super().wait_visual_settled(grab_png, on_stable=on_stable, **kw)
        info["small_change"] = (60, 200, 14, 12)
        return png, info


class TypedTextDriver(OpaqueAppDriver):
    def type_text(self, text, *, delivery_mode="background"):
        res = super().type_text(text, delivery_mode=delivery_mode)
        if text == "real time test by kessel":
            self.screen = "answer"
        return res


class TypedSmallChangePerception(Hooks):
    """Records the typed small-change limit and reports the settled small change."""

    def __init__(self, driver):
        super().__init__(driver)
        self.small_limit = None

    def wait_visual_settled(self, grab_png, *, on_stable=None, small_change_limit_s=None, **kw):
        self.small_limit = small_change_limit_s
        png, info = super().wait_visual_settled(grab_png, on_stable=on_stable, **kw)
        info["small_change"] = (60, 200, 14, 12)
        return png, info


class WaitTextSettleReuse(unittest.TestCase):
    def test_wait_text_then_small_change_settle_reuses_speculative_ocr(self):
        driver = OpaqueAppDriver(screen="answer")
        perception = SettleAfterWaitText(driver, next_screen="home")
        out = make_runner(driver, perception=perception).run([
            {"op": "focus", "window": T3_ID},
            {"op": "wait_text", "contains": "Hola", "mode": "ocr"},
            {"op": "click_xy", "x": 10, "y": 10},  # input after wait_text: wait_settled runs again
            {"op": "wait_settled"},
            {"op": "read_screen", "mode": "ocr"},
        ])
        self.assertTrue(out["ok"], out)
        self.assertIn("small change", out["steps"][3]["message"])
        self.assertEqual(driver.captures, perception.captures_at_settle)  # read reuses settled frame
        self.assertEqual(perception.ocr_frames.count(b"PNG:home"), 1)  # speculative job served the read
        self.assertIn("Ask anything", out["screen_text"])
        self.assertNotIn(b"PNG:answer", perception.ocr_frames[1:])

    def test_structured_wait_text_leaves_speculation_ready_for_following_ocr_read(self):
        elements = [Element(i, "button", f"Control {i}") for i in range(6)]
        elements.append(Element(6, "label", "Total estimation"))
        driver = OpaqueAppDriver(screen="answer", elements=elements)
        perception = SettleAfterWaitText(driver, next_screen="home")
        out = make_runner(driver, perception=perception).run([
            {"op": "focus", "window": T3_ID},
            {"op": "wait_text", "contains": "Total estimation", "mode": "structured"},
            {"op": "wait_settled"},
            {"op": "read_screen", "mode": "ocr"},
        ])
        self.assertTrue(out["ok"], out)
        self.assertEqual(perception.ocr_frames.count(b"PNG:home"), 1)
        self.assertIn("Ask anything", out["screen_text"])
        self.assertEqual(driver.captures, perception.captures_at_settle)


class SmallChangeTyping(unittest.TestCase):
    def test_type_then_wait_settled_uses_typed_limit_and_reuses_speculation(self):
        driver = TypedTextDriver(screen="home")
        perception = TypedSmallChangePerception(driver)
        out = make_runner(driver, perception=perception).run([
            {"op": "focus", "window": T3_ID},
            {"op": "type", "text": "real time test by kessel"},
            {"op": "wait_settled"},
            {"op": "read_screen", "mode": "ocr"},
        ])
        self.assertTrue(out["ok"], out)
        self.assertEqual(perception.small_limit, TYPED_SMALL_SETTLE_S)
        self.assertIn("small change", out["steps"][2]["message"])
        self.assertEqual(perception.ocr_frames.count(b"PNG:answer"), 1)
        self.assertEqual(driver.captures, perception.captures_at_settle)
        self.assertIn("Hola", out["screen_text"])

    def test_small_change_settles_at_typed_limit_and_speculates(self):
        frames = {"t": 0.0}

        def clock():
            return frames["t"]

        def sleep(s):
            frames["t"] += s

        before, typed = b"before", b"typed"
        seen = []

        def diff(a, b):
            if a["png"] == b["png"]:
                return 0.0
            if {a["png"], b["png"]} == {before, typed}:
                return 0.1  # a small change: below change_threshold, still stable
            return 9.0

        def box(a, b):
            return None if a["png"] == b["png"] else (60, 200, 14, 12)

        with mock.patch.object(real_perception, "frame_fingerprint", lambda png: {"gray": None, "png": png}), \
             mock.patch.object(real_perception, "frame_diff", diff), \
             mock.patch.object(real_perception, "changed_box", box):
            png, info = real_perception.wait_visual_settled(
                lambda: typed, baseline_png=before, small_change_limit_s=TYPED_SMALL_SETTLE_S,
                stable_ms=600, poll_ms=100, on_stable=seen.append,
                sleep_fn=sleep, clock_fn=clock)
        self.assertTrue(info["settled"], info)
        self.assertEqual(png, typed)
        self.assertEqual(info["small_change"], (60, 200, 14, 12))
        self.assertLess(info["elapsed_s"], real_perception.SMALL_CHANGE_LIMIT_S)
        self.assertLessEqual(info["elapsed_s"], TYPED_SMALL_SETTLE_S + 0.25)
        self.assertEqual(seen, [typed])

    def test_typed_limit_still_ignores_a_blinking_caret(self):
        off, on = b"off", b"on"
        frames = {"t": 0.0}

        def clock():
            return frames["t"]

        def sleep(s):
            frames["t"] += s

        def diff(a, b):
            return 0.0 if a["png"] == b["png"] else 0.1

        def box(a, b):
            return None if a["png"] == b["png"] else (300, 200, 9, 18)

        def current():
            return on if frames["t"] % 1.2 < 0.8 else off

        with mock.patch.object(real_perception, "frame_fingerprint", lambda png: {"gray": None, "png": png}), \
             mock.patch.object(real_perception, "frame_diff", diff), \
             mock.patch.object(real_perception, "changed_box", box):
            _, info = real_perception.wait_visual_settled(
                current, baseline_png=off, small_change_limit_s=TYPED_SMALL_SETTLE_S,
                stable_ms=600, poll_ms=100, sleep_fn=sleep, clock_fn=clock)
        self.assertFalse(info["settled"], info)
        self.assertTrue(info["no_change"], info)


if __name__ == "__main__":
    unittest.main()
