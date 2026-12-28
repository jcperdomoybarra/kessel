"""Unit tests for kessel.core.engram."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from kessel.core.engram import AnchorEntry, AppProfile, EngramStore
from tests.unit.test_core import TestCore  # noqa: F401  (re-runs the core purity check)


class Clock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class TestEngram(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.store = EngramStore(":memory:", clock_fn=self.clock)
        self.addCleanup(self.store.close)

    def test_normalize_key(self):
        self.assertEqual(EngramStore.normalize_key("  Café Ñandú! "), "cafenandu")
        self.assertEqual(EngramStore.normalize_key("Foo_Bar-1"), "foo_bar1")

    def test_streak_and_skip(self):
        s = self.store
        self.assertFalse(s.should_skip_structured("Gimp"))
        p = s.record_inspect("Gimp", structured_count=0)
        self.assertIsInstance(p, AppProfile)
        self.assertEqual((p.empty_structured_streak, p.preferred_mode), (1, "auto"))
        self.assertFalse(s.should_skip_structured("Gimp"))
        p = s.record_inspect("gimp", structured_count=0)
        self.assertEqual((p.empty_structured_streak, p.preferred_mode), (2, "ocr"))
        self.assertTrue(s.should_skip_structured("GIMP"))
        p = s.record_inspect("Gimp", structured_count=5)
        self.assertEqual((p.empty_structured_streak, p.preferred_mode), (0, "structured"))
        self.assertEqual(p.last_structured_count, 5)
        self.assertFalse(s.should_skip_structured("Gimp"))
        self.assertIn("preferred_mode", p.to_dict())

    def test_skip_ttl(self):
        s = self.store
        s.record_inspect("app", structured_count=0)
        s.record_inspect("app", structured_count=0)
        self.clock.now += 100
        self.assertTrue(s.should_skip_structured("app", ttl_s=100))
        self.clock.now += 1
        self.assertFalse(s.should_skip_structured("app", ttl_s=100))

    def test_anchor_roundtrip(self):
        s = self.store
        e = s.remember_anchor(
            "Slack", "Send Button", anchor_text="Send",
            rel_x=200, rel_y=100, win_w=400, win_h=400, submit_works=True,
        )
        self.assertIsInstance(e, AnchorEntry)
        self.assertEqual((e.norm_x, e.norm_y, e.hits), (0.5, 0.25, 1))
        self.assertEqual(e.to_pixels(800, 200), (400.0, 50.0))
        got = s.lookup_anchor("slack", "send-button")
        self.assertEqual(got.anchor_text, "Send")
        self.assertIs(got.submit_works, True)
        self.assertEqual(got.to_dict()["target_key"], "sendbutton")

    def test_anchor_hits_clamp_and_keep_submit(self):
        s = self.store
        s.remember_anchor("a", "t", anchor_text="x", rel_x=1, rel_y=1, win_w=2,
                          win_h=2, submit_works=False)
        e = s.remember_anchor("a", "t", anchor_text="y", rel_x=900, rel_y=-5,
                              win_w=100, win_h=100)
        self.assertEqual(e.hits, 2)
        self.assertEqual((e.norm_x, e.norm_y), (1.0, 0.0))
        self.assertIs(e.submit_works, False)
        self.assertEqual(e.anchor_text, "y")

    def test_anchor_ttl_and_invalidate(self):
        s = self.store
        s.remember_anchor("a", "t", anchor_text="x", rel_x=1, rel_y=1, win_w=2, win_h=2)
        self.clock.now += 50
        self.assertIsNotNone(s.lookup_anchor("a", "t", ttl_s=50))
        self.clock.now += 1
        self.assertIsNone(s.lookup_anchor("a", "t", ttl_s=50))
        self.assertTrue(s.invalidate_anchor("a", "t"))
        self.assertFalse(s.invalidate_anchor("a", "t"))
        self.assertIsNone(s.lookup_anchor("a", "t"))
        self.assertIsNone(s.remember_anchor("a", "t", anchor_text="", rel_x=1,
                                            rel_y=1, win_w=0, win_h=10))

    def test_boot_ms_ema_and_hints(self):
        s = self.store
        self.assertEqual(s.hints_for_app("none"), {})
        s.record_boot_ms("app", 1000.0)
        self.assertEqual(s.get_profile("app").avg_boot_ms, 1000.0)
        s.record_boot_ms("app", 2000.0)
        p = s.get_profile("app")
        self.assertAlmostEqual(p.avg_boot_ms, 1300.0)
        self.assertEqual(p.samples, 2)
        s.record_inspect("app", structured_count=0)
        s.record_inspect("app", structured_count=0)
        s.remember_anchor("app", "go", anchor_text="Go", rel_x=10, rel_y=20,
                          win_w=100, win_h=100, submit_works=True)
        h = s.hints_for_app("app")
        self.assertEqual(h["preferred_mode"], "ocr")
        self.assertTrue(h["skip_structured"])
        self.assertAlmostEqual(h["avg_boot_ms"], 1300.0)
        self.assertEqual(
            h["anchors"], {"go": {"text": "Go", "norm": [0.1, 0.2], "submit_works": True}}
        )


class TestEngramPersistence(unittest.TestCase):
    def test_persists_between_instances(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "sub" / "engram.db"
            a = EngramStore(path)
            self.assertTrue(a.enabled)
            a.record_inspect("app", structured_count=3)
            a.remember_anchor("app", "ok", anchor_text="OK", rel_x=5, rel_y=5,
                              win_w=10, win_h=10)
            b = EngramStore(path)  # concurrent reader while a is open
            self.assertEqual(b.get_profile("app").last_structured_count, 3)
            a.close()
            self.assertEqual(b.lookup_anchor("app", "ok").norm_x, 0.5)
            b.close()
            c = EngramStore(path)
            self.assertEqual(c.lookup_anchor("app", "ok").hits, 1)
            c.close()

    def test_env_off_and_none(self):
        for value in ("off", "none", "OFF"):
            with mock.patch.dict(os.environ, {"KESSEL_ENGRAM_DB": value}):
                s = EngramStore()
            self.assertFalse(s.enabled)
            self.assertIsNone(s.record_inspect("a", structured_count=0))
            self.assertFalse(s.should_skip_structured("a"))
            self.assertIsNone(s.remember_anchor("a", "t", anchor_text="", rel_x=1,
                                                rel_y=1, win_w=2, win_h=2))
            self.assertIsNone(s.lookup_anchor("a", "t"))
            self.assertFalse(s.invalidate_anchor("a", "t"))
            self.assertEqual(s.hints_for_app("a"), {})
            s.record_boot_ms("a", 1.0)
            s.close()

    def test_env_path_used(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "e.db")
            with mock.patch.dict(os.environ, {"KESSEL_ENGRAM_DB": path}):
                s = EngramStore()
            self.assertTrue(s.enabled)
            s.close()
            self.assertTrue(os.path.exists(path))

    def test_invalid_path_does_not_crash(self):
        with tempfile.TemporaryDirectory() as d:
            blocker = Path(d) / "file"
            blocker.write_text("x")
            for bad in (blocker / "child" / "e.db", Path(d)):
                s = EngramStore(bad)
                self.assertFalse(s.enabled)
                self.assertIsNone(s.record_inspect("a", structured_count=1))
                self.assertEqual(s.hints_for_app("a"), {})
                s.close()


if __name__ == "__main__":
    unittest.main()
