"""Per-step ``fallback`` in ``kessel_run(steps=[...])``: Plan B on recoverable failures only."""

from __future__ import annotations

import unittest

from kessel.adapters.mcp.runner import HALTING_CODES, StepError, validate_steps
from tests.unit.test_mtp_runner import ORIGIN, T3_ID, OpaqueAppDriver, make_runner


class StepFallbackTest(unittest.TestCase):
    def _run(self, steps, *, driver=None, **kw):
        driver = driver or OpaqueAppDriver(screen="home")
        runner = make_runner(driver)
        out = runner.run([{"op": "focus", "window": T3_ID},
                          {"op": "read_screen", "mode": "ocr"},
                          *steps], **kw)
        return driver, runner, out

    # -- success -----------------------------------------------------------------

    def test_primary_success_never_runs_fallback(self):
        driver, _, out = self._run([{
            "op": "click_text", "match": "New chat",
            "fallback": {"op": "keys", "combo": "ctrl+s"},
        }])
        self.assertTrue(out["ok"], out)
        entry = out["steps"][2]
        self.assertTrue(entry["ok"])
        self.assertNotIn("used_fallback", entry)
        self.assertEqual(driver.ops("keys"), [])
        self.assertEqual(len(driver.ops("click_xy")), 1)

    def test_primary_click_text_failure_falls_back_to_keys_and_marks_entry(self):
        driver, _, out = self._run([{
            "op": "click_text", "match": "Save",
            "fallback": {"op": "keys", "combo": "ctrl+s"},
        }])
        self.assertTrue(out["ok"], out)
        self.assertEqual((out["completed"], out["total"], out["failed_step"], out["error_code"]),
                         (3, 3, None, None))
        entry = out["steps"][2]
        self.assertEqual(entry["op"], "click_text")
        self.assertTrue(entry["ok"])
        self.assertIsNone(entry["code"])
        self.assertIs(entry["used_fallback"], True)
        self.assertEqual(entry["primary_error"], "text_not_found")
        self.assertEqual(entry["fallback_from"], "click_text")
        self.assertIn("Save", entry["primary_message"])
        self.assertEqual(driver.ops("keys"), [("keys", "ctrl+s", "foreground")])

    def test_fallback_click_text_runs_through_normal_execution_path(self):
        driver, _, out = self._run([{
            "op": "click_text", "match": "Save",
            "fallback": {"op": "click_text", "match": "New chat"},
        }])
        self.assertTrue(out["ok"], out)
        entry = out["steps"][2]
        self.assertEqual((entry["used_fallback"], entry["primary_error"]), (True, "text_not_found"))
        self.assertEqual(driver.ops("click_xy"), [("click_xy", ORIGIN[0] + 65.0, ORIGIN[1] + 40.0)])
        self.assertIn("clicked 'New chat'", entry["message"])

    # -- failure -----------------------------------------------------------------

    def test_fallback_failure_fails_cleanly_with_fallback_code(self):
        driver, _, out = self._run([{
            "op": "click_text", "match": "Save",
            "fallback": {"op": "click_text", "match": "Nope"},
        }, {"op": "click_text", "match": "New chat"}])
        self.assertFalse(out["ok"])
        self.assertEqual((out["failed_step"], out["error_code"]), (2, "text_not_found"))
        self.assertEqual(len(out["steps"]), 3)  # batch stopped at the failed step
        entry = out["steps"][2]
        self.assertFalse(entry["ok"])
        self.assertEqual(entry["code"], "text_not_found")
        self.assertIn("Nope", entry["message"])
        self.assertIs(entry["used_fallback"], True)
        self.assertEqual(entry["fallback_from"], "click_text")
        self.assertEqual(entry["primary_error"], "text_not_found")
        self.assertEqual(driver.ops("click_xy"), [])

    def test_optional_outer_step_skips_when_fallback_fails_skippably(self):
        driver, _, out = self._run([{
            "op": "click_text", "match": "Save", "optional": True,
            "fallback": {"op": "click_text", "match": "Nope"},
        }, {"op": "click_text", "match": "New chat"}])
        self.assertTrue(out["ok"], out)
        self.assertEqual((out["completed"], out["total"], out["failed_step"]), (4, 4, None))
        entry = out["steps"][2]
        self.assertTrue(entry["ok"])
        self.assertTrue(entry["skipped"])
        self.assertEqual(entry["skip_reason"], "text_not_found")
        self.assertTrue(entry["message"].startswith("skipped (optional): "))
        self.assertIs(entry["used_fallback"], True)
        self.assertEqual(entry["primary_error"], "text_not_found")
        self.assertEqual(len(driver.ops("click_xy")), 1)  # the next step still ran

    def test_optional_outer_step_does_not_skip_non_skippable_fallback_failure(self):
        _, _, out = self._run([{
            "op": "click_text", "match": "Save", "optional": True,
            "fallback": {"op": "click_xy", "x": 1, "y": 2, "delivery_mode": "background"},
        }])
        self.assertFalse(out["ok"])
        entry = out["steps"][2]
        self.assertFalse(entry["ok"])
        self.assertEqual(entry["code"], "foreground_required")
        self.assertNotIn("skipped", entry)
        self.assertEqual(entry["used_fallback"], True)

    def test_fallback_riskguard_block_halts_with_confirmation_required_and_token(self):
        risky = OpaqueAppDriver(screen="risky")
        driver, _, out = self._run([{
            "op": "click_text", "match": "Save",
            "fallback": {"op": "click_text", "match": "Post"},
        }, {"op": "keys", "combo": "ctrl+x"}], driver=risky, stop_on_error=False)
        self.assertFalse(out["ok"])
        self.assertEqual((out["failed_step"], out["error_code"]), (2, "confirmation_required"))
        self.assertEqual(len(out["steps"]), 3)  # halted even with stop_on_error=False
        entry = out["steps"][2]
        self.assertFalse(entry["ok"])
        self.assertEqual(entry["code"], "confirmation_required")
        self.assertEqual(entry["used_fallback"], True)
        self.assertEqual(entry["primary_error"], "text_not_found")
        self.assertRegex(entry["confirmation_token"], r"^[0-9a-f]{12}$")
        self.assertIn(entry["confirmation_token"], entry["message"])
        self.assertEqual(driver.ops("click_xy"), [])
        self.assertEqual(driver.ops("keys"), [])

    def test_fallback_halting_error_propagates_details(self):
        driver = OpaqueAppDriver(screen="home")
        runner = make_runner(driver)

        def fail_keys(a):
            raise StepError("app_unresponsive", "frozen", {"seconds": 5})

        runner._handlers["keys"] = fail_keys
        out = runner.run([{"op": "click_text", "match": "Save",
                           "fallback": {"op": "keys", "combo": "ctrl+s"}}], window=T3_ID)
        self.assertFalse(out["ok"])
        entry = out["steps"][0]
        self.assertEqual((entry["ok"], entry["code"]), (False, "app_unresponsive"))
        self.assertEqual(entry["details"], {"seconds": 5})
        self.assertEqual(entry["used_fallback"], True)

    # -- halting primary errors never fall back ---------------------------------

    def test_halting_primary_failure_never_runs_fallback(self):
        for code in sorted(HALTING_CODES):
            with self.subTest(code=code):
                driver = OpaqueAppDriver(screen="home")
                runner = make_runner(driver)

                def fail_primary(a, code=code):
                    raise StepError(code, f"blocked by {code}", {"code": code})

                runner._handlers["click_text"] = fail_primary
                out = runner.run([{
                    "op": "click_text", "match": "Save",
                    "fallback": {"op": "keys", "combo": "ctrl+s"},
                    "optional": True,
                }, {"op": "keys", "combo": "ctrl+z"}], window=T3_ID, stop_on_error=False)
                self.assertFalse(out["ok"])
                self.assertEqual((out["failed_step"], out["error_code"]), (0, code))
                self.assertEqual(len(out["steps"]), 1)  # halted immediately
                entry = out["steps"][0]
                self.assertFalse(entry["ok"])
                self.assertEqual(entry["code"], code)
                self.assertEqual(entry["details"], {"code": code})
                self.assertNotIn("used_fallback", entry)
                self.assertEqual(driver.ops("keys"), [])

    def test_actual_confirmation_required_primary_never_falls_back(self):
        driver, _, out = self._run([{
            "op": "click_text", "match": "Post",
            "fallback": {"op": "click_text", "match": "New chat"},
        }], driver=OpaqueAppDriver(screen="risky"))
        self.assertFalse(out["ok"])
        self.assertEqual((out["failed_step"], out["error_code"]), (2, "confirmation_required"))
        self.assertNotIn("used_fallback", out["steps"][2])
        self.assertEqual(driver.ops("click_xy"), [])

    # -- validation --------------------------------------------------------------

    def test_validation_accepts_and_fills_fallback_defaults(self):
        steps = validate_steps([{"op": "click_text", "match": "Save",
                                 "fallback": {"op": "keys", "combo": "ctrl+s"}}])
        outer = steps[0]
        self.assertEqual(outer["fallback"]["op"], "keys")
        self.assertEqual(outer["fallback"]["combo"], "ctrl+s")
        self.assertEqual(outer["fallback"]["delivery_mode"], "foreground")
        self.assertNotIn("fallback", outer["fallback"])
        # Steps without a fallback stay byte-identical for old programs.
        self.assertNotIn("fallback", validate_steps([{"op": "read_screen"}])[0])
        # optional and fallback can be combined.
        both = validate_steps([{"op": "click_text", "match": "Save", "optional": True,
                                "fallback": {"op": "wait_text", "contains": "Done"}}])[0]
        self.assertTrue(both["optional"])
        self.assertEqual(both["fallback"]["timeout_s"], 15.0)

    def test_validation_applies_same_rules_to_fallback(self):
        bad = [
            {"op": "click_text", "match": "Save", "fallback": "ctrl+s"},
            {"op": "click_text", "match": "Save", "fallback": []},
            {"op": "click_text", "match": "Save", "fallback": {}},
            {"op": "click_text", "match": "Save", "fallback": {"op": "teleport"}},
            {"op": "click_text", "match": "Save", "fallback": {"op": "keys"}},
            {"op": "click_text", "match": "Save", "fallback": {"op": "keys", "combo": "a", "bogus": 1}},
            {"op": "click_text", "match": "Save", "fallback": {"op": "keys", "combo": 4}},
            {"op": "click_text", "match": "Save", "fallback": {"op": "click_text", "match": "  "}},
            {"op": "click_text", "match": "Save", "fallback": {"op": "click_text", "match": "x", "nth": 0}},
            {"op": "click_text", "match": "Save", "fallback": {"op": "read_screen", "mode": "telepathy"}},
            {"op": "click_text", "match": "Save", "fallback": {"op": "wait_text"}},
            {"op": "click_text", "match": "Save", "fallback": {"op": "launch", "app": "x", "args": [1]}},
        ]
        for step in bad:
            with self.subTest(step=step):
                with self.assertRaises(ValueError):
                    validate_steps([step])

    def test_nested_fallback_is_rejected_cleanly(self):
        with self.assertRaisesRegex(ValueError, r"fallback cannot itself have a 'fallback'"):
            validate_steps([{
                "op": "click_text", "match": "Save",
                "fallback": {"op": "keys", "combo": "ctrl+s",
                             "fallback": {"op": "keys", "combo": "ctrl+z"}},
            }])
        with self.assertRaisesRegex(ValueError, r"fallback cannot itself have a 'fallback'"):
            validate_steps([{
                "op": "click_text", "match": "Save",
                "fallback": {"op": "click_text", "match": "Other",
                             "fallback": {"op": "click_xy", "x": 1, "y": 2}},
            }])

    def test_fallback_is_exposed_in_kessel_run_schema(self):
        from kessel.adapters.mcp.server import TOOL_DEFINITIONS

        tool = next(t for t in TOOL_DEFINITIONS if t["name"] == "kessel_run")
        props = tool["inputSchema"]["properties"]["steps"]["items"]["properties"]
        self.assertEqual(props["fallback"]["type"], "object")
        self.assertIn("fallback", props["fallback"]["description"].lower())


if __name__ == "__main__":
    unittest.main()
