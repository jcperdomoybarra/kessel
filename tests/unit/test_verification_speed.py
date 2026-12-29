"""Post-action verification latency: tight settle defaults, the settled frame reused by the read after it,
and OCR started on a settle candidate (never answered for a frame that changed)."""

import inspect
import threading
import time
import unittest

from kessel import perception as real_perception
from kessel.adapters.mcp.runner import OPS
from tests.unit.test_mtp_runner import SCREENS, T3_ID, FakePerception, OpaqueAppDriver, _screen_lines, make_runner


class Hooks(FakePerception):
    """OCR calls counted; wait_visual_settled offers its first frame to ``on_stable`` like the real one."""

    def __init__(self, driver, *, flip_to=None, gate=None):
        super().__init__()
        self.driver, self.flip_to, self.gate = driver, flip_to, gate
        self.ocr_frames, self.captures_at_settle = [], None
        self._lock = threading.Lock()

    def ocr_png(self, png):
        with self._lock:
            self.ocr_frames.append(png)
        if self.gate is not None and png == b"PNG:answer":
            self.gate.wait(2)  # the stale candidate's OCR is slow
        return _screen_lines(png), "fake"

    def wait_visual_settled(self, grab_png, *, baseline_png=None, require_change=True, stable_ms=600,
                            timeout_s=25.0, on_stable=None, **_):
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


if __name__ == "__main__":
    unittest.main()
