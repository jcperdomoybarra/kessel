"""`keys` then `read_screen`: the read waits for the application to repaint."""
import unittest

from kessel import perception as P
from kessel.adapters.mcp.runner import MtpRunner
from kessel.core.engine import KesselEngine
from kessel.drivers.linux_common.som import encode_rgb_png
from tests.unit.test_mtp_runner import OpaqueAppDriver


def frame(shade: int) -> bytes:
    return encode_rgb_png(40, 40, bytes([shade]) * (40 * 40 * 3))


OLD, NEW = frame(10), frame(200)


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


class WaitRepaintTest(unittest.TestCase):
    def wait(self, repaint_at):
        c = Clock()
        png, changed = P.wait_repaint(lambda: NEW if c.t >= repaint_at else OLD, OLD,
                                      sleep_fn=c.sleep, clock_fn=c)
        return png, changed, c.t

    def test_waits_for_a_slow_application_and_returns_at_once_after(self):
        png, changed, t = self.wait(0.6)
        self.assertEqual((png, changed), (NEW, True))
        self.assertLess(t, 0.75)

    def test_a_key_that_changes_nothing_is_bounded(self):
        png, changed, t = self.wait(99)
        self.assertEqual((png, changed), (OLD, False))
        self.assertLess(t, 1.4)


class RunnerTest(unittest.TestCase):
    def run_batch(self, steps, changed=True):
        calls = []

        def wait_repaint(grab, before):
            calls.append(before)
            return grab(), changed

        runner = MtpRunner(KesselEngine(OpaqueAppDriver()),
                           perception={"ocr_png": lambda png, **_: ([], "fake"), "wait_repaint": wait_repaint})
        return runner.run(steps, return_image="never"), calls

    def test_read_after_keys_waits(self):
        out, calls = self.run_batch([{"op": "keys", "combo": "F5"}, {"op": "read_screen", "mode": "ocr"}])
        self.assertTrue(out["ok"], out)
        self.assertEqual(len(calls), 1)

    def test_only_the_first_read_after_the_key(self):
        _, calls = self.run_batch([{"op": "keys", "combo": "F5"}, {"op": "read_screen", "mode": "ocr"},
                                   {"op": "read_screen", "mode": "ocr"}])
        self.assertEqual(len(calls), 1)

    def test_no_read_or_an_explicit_wait_means_no_extra_work(self):
        self.assertEqual(self.run_batch([{"op": "keys", "combo": "F5"}])[1], [])
        self.assertEqual(self.run_batch([{"op": "keys", "combo": "F5"}, {"op": "wait_ready"},
                                         {"op": "read_screen", "mode": "ocr"}])[1], [])

    def test_an_unchanged_screen_is_said(self):
        out, _ = self.run_batch([{"op": "keys", "combo": "F5"}, {"op": "read_screen", "mode": "ocr"}],
                                changed=False)
        self.assertIn("unchanged", out["steps"][1]["message"])


if __name__ == "__main__":
    unittest.main()
