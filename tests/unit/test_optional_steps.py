"""``optional: true`` steps: a recoverable miss is skipped, a RiskGuard block never is."""

from __future__ import annotations

import unittest

from kessel.adapters.mcp.runner import validate_steps
from tests.unit.test_mtp_runner import SCREENS, T3_ID, OpaqueAppDriver, make_runner


class OptionalStepsTest(unittest.TestCase):
    def setUp(self):
        SCREENS["cookies_off"] = [{"text": "Continue", "cx": 300, "cy": 400},
                                  {"text": "Post", "cx": 600, "cy": 740}]
        self.addCleanup(SCREENS.pop, "cookies_off", None)

    def _run(self, steps, **kw):
        driver = OpaqueAppDriver(screen="cookies_off")
        return driver, make_runner(driver).run([{"op": "focus", "window": T3_ID}, {"op": "read_screen", "mode": "ocr"},
                                                *steps], **kw)

    def test_missing_optional_click_is_skipped_and_batch_continues(self):
        driver, out = self._run([{"op": "click_text", "match": "Accept cookies", "optional": True},
                                 {"op": "click_text", "match": "Continue"}])
        self.assertTrue(out["ok"], out)
        self.assertEqual((out["completed"], out["total"], out["failed_step"]), (4, 4, None))
        skipped = out["steps"][2]
        self.assertEqual((skipped["ok"], skipped["skipped"], skipped["skip_reason"]), (True, True, "text_not_found"))
        self.assertTrue(skipped["message"].startswith("skipped (optional): "))
        self.assertEqual(len(driver.ops("click_xy")), 1)  # only "Continue"

    def test_optional_step_that_succeeds_is_not_marked_skipped(self):
        _, out = self._run([{"op": "click_text", "match": "Continue", "optional": True}])
        self.assertTrue(out["ok"], out)
        self.assertFalse(out["steps"][2].get("skipped", False))

    def test_non_optional_miss_still_stops_the_batch(self):
        _, out = self._run([{"op": "click_text", "match": "Accept cookies"}, {"op": "click_text", "match": "Continue"}])
        self.assertEqual((out["ok"], out["error_code"], out["failed_step"]), (False, "text_not_found", 2))

    def test_optional_never_bypasses_riskguard(self):
        driver, out = self._run([{"op": "click_text", "match": "Post", "optional": True},
                                 {"op": "click_text", "match": "Continue"}], stop_on_error=False)
        self.assertEqual((out["ok"], out["error_code"], out["failed_step"]), (False, "confirmation_required", 2))
        self.assertFalse(out["steps"][2]["ok"])
        self.assertNotIn("skipped", out["steps"][2])
        self.assertEqual(len(out["steps"]), 3)
        self.assertEqual(driver.ops("click_xy"), [])

    def test_validation_accepts_optional_on_any_op_and_rejects_non_bool(self):
        self.assertTrue(validate_steps([{"op": "wait_text", "contains": "x", "optional": True}])[0]["optional"])
        self.assertFalse(validate_steps([{"op": "read_screen"}])[0].get("optional", False))
        with self.assertRaises(ValueError):
            validate_steps([{"op": "read_screen", "optional": "yes"}])


if __name__ == "__main__":
    unittest.main()
