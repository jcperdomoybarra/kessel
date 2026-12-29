"""RiskGuard post-confirmation identity recheck (confirmation_token / target_changed)."""

from __future__ import annotations

import unittest

from kessel.core.safety import confirmation_token
from tests.unit.test_mtp_runner import ORIGIN, T3_ID, OpaqueAppDriver, make_runner

CLICK = {"op": "click_text", "match": "Post"}


class ConfirmationTokenTest(unittest.TestCase):
    def _blocked(self, driver):
        out = make_runner(driver).run([{"op": "focus", "window": T3_ID}, {"op": "read_screen", "mode": "ocr"}, CLICK])
        self.assertEqual(out["error_code"], "confirmation_required")
        tok = out["steps"][2]["confirmation_token"]
        self.assertIn(tok, out["steps"][2]["message"])
        return tok

    def _retry(self, driver, **extra):
        return make_runner(driver).run([{"op": "focus", "window": T3_ID}, {"op": "read_screen", "mode": "ocr"},
                                        {**CLICK, "confirmed": True, **extra}])

    def test_blocked_action_returns_deterministic_token(self):
        tok = self._blocked(OpaqueAppDriver(screen="risky"))
        self.assertRegex(tok, r"^[0-9a-f]{12}$")
        self.assertEqual(tok, self._blocked(OpaqueAppDriver(screen="risky")))

    def test_matching_token_executes(self):
        driver = OpaqueAppDriver(screen="risky")
        tok = self._blocked(driver)
        out = self._retry(driver, confirmation_token=tok)
        self.assertTrue(out["ok"], out)
        self.assertEqual(driver.ops("click_xy"), [("click_xy", ORIGIN[0] + 600.0, ORIGIN[1] + 740.0)])

    def test_stale_token_after_title_change_aborts_without_clicking(self):
        driver = OpaqueAppDriver(screen="risky")
        tok = self._blocked(driver)
        driver.windows[0].title = "Another tab - T3 Code"  # the user switched tab while approving
        out = self._retry(driver, confirmation_token=tok)
        self.assertEqual((out["ok"], out["error_code"], out["failed_step"]), (False, "target_changed", 2))
        self.assertEqual(driver.ops("click_xy"), [])

    def test_stale_token_after_window_id_change_aborts(self):
        driver = OpaqueAppDriver(screen="risky")
        tok = self._blocked(driver)
        driver.windows[0].id = "0x9ff"
        out = make_runner(driver).run([{"op": "focus", "window": "0x9ff"}, {"op": "read_screen", "mode": "ocr"},
                                       {**CLICK, "confirmed": True, "confirmation_token": tok}])
        self.assertEqual(out["error_code"], "target_changed")
        self.assertEqual(driver.ops("click_xy"), [])

    def test_stale_token_without_confirmed_is_still_just_blocked(self):
        driver = OpaqueAppDriver(screen="risky")
        out = self._retry(driver, confirmed=False, confirmation_token="000000000000")
        self.assertEqual(out["error_code"], "confirmation_required")

    def test_legacy_confirmed_without_token_still_works(self):
        driver = OpaqueAppDriver(screen="risky")
        self.assertTrue(self._retry(driver)["ok"])
        self.assertEqual(len(driver.ops("click_xy")), 1)

    def test_token_normalizes_title_whitespace_and_case(self):
        self.assertEqual(confirmation_token("1", "  My  Page ", "Click:Post"), confirmation_token("1", "my page", "click:post"))
        self.assertNotEqual(confirmation_token("1", "a", "x"), confirmation_token("2", "a", "x"))


if __name__ == "__main__":
    unittest.main()
