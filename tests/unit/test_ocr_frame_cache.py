"""Per-batch frame-hash OCR cache and the OCR text echoed by ``wait_text``."""

import unittest

from tests.unit.test_mtp_runner import T3_ID, FakePerception, OpaqueAppDriver, make_runner


def _counting(driver, *, change_after=None):
    """FakePerception whose ocr_png calls are counted; optionally the screen changes after N calls."""
    perception = FakePerception()
    real, calls = perception.ocr_png, []

    def ocr(png):
        calls.append(png)
        out = real(png)
        if change_after is not None and len(calls) == change_after:
            driver.screen = "blank"
        return out

    perception.ocr_png = ocr
    return perception, calls


class OcrFrameCache(unittest.TestCase):
    def test_identical_frames_are_ocred_once(self):
        driver = OpaqueAppDriver(screen="home")
        perception, calls = _counting(driver)
        out = make_runner(driver, perception=perception).run(
            [{"op": "focus", "window": T3_ID},
             {"op": "wait_text", "contains": "new chat", "mode": "ocr"},
             {"op": "read_screen", "mode": "ocr"}])
        self.assertTrue(out["ok"], out)
        self.assertEqual(len(calls), 1)
        self.assertIn("New chat", out["screen_text"])  # the cached read still renders the lines

    def test_changed_frame_is_ocred_again(self):
        driver = OpaqueAppDriver(screen="home")
        perception, calls = _counting(driver, change_after=1)
        out = make_runner(driver, perception=perception).run(
            [{"op": "focus", "window": T3_ID},
             {"op": "read_screen", "mode": "ocr"},
             {"op": "read_screen", "mode": "ocr"}])
        self.assertTrue(out["ok"], out)
        self.assertEqual(len(calls), 2)
        self.assertNotEqual(calls[0], calls[1])

    def test_cache_is_per_run(self):
        driver = OpaqueAppDriver(screen="home")
        perception, calls = _counting(driver)
        runner = make_runner(driver, perception=perception)
        steps = [{"op": "focus", "window": T3_ID}, {"op": "read_screen", "mode": "ocr"}]
        runner.run(steps)
        runner.run(steps)
        self.assertEqual(len(calls), 2)

    def test_wait_text_returns_observed_ocr_text(self):
        driver = OpaqueAppDriver(screen="home")
        out = make_runner(driver).run([{"op": "focus", "window": T3_ID},
                                       {"op": "wait_text", "contains": "new chat", "mode": "ocr"}])
        self.assertTrue(out["ok"], out)
        msg = out["steps"][-1]["message"]
        self.assertIn("found 'new chat'", msg)
        self.assertIn("ocr_lines (", msg)
        self.assertIn("- New chat @ (", msg)


if __name__ == "__main__":
    unittest.main()
