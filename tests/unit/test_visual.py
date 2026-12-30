"""Pure unit tests for the visual fallback: nothing touches the desktop, grim or /dev/uinput."""

import base64
import contextlib
import io
import json
import sys
import unittest
from unittest import mock

from kessel.cli.main import main
from kessel.core.engine import KesselEngine
from kessel.core.types import ActionResult, Element, Rect, Snapshot, Window
from kessel.drivers.hyprland_atspi import visual
from kessel.drivers.hyprland_atspi.visual import (
    UinputPointer,
    annotate_som_png,
    capture_region_for_window,
    capture_screen,
    click_xy_wl,
    pack_input_event,
    pack_uinput_setup,
    scroll_wl,
    window_is_visible,
)

try:
    from PIL import Image
except ImportError:
    Image = None

MONITORS = [
    {"name": "eDP-1", "x": 0, "y": 0, "width": 2560, "height": 1600, "scale": 1.3333,
     "focused": True, "transform": 0, "activeWorkspace": {"id": 1, "name": "1"}},
    {"name": "DP-1", "x": 1920, "y": 0, "width": 1920, "height": 1080, "scale": 1.0,
     "focused": False, "transform": 0, "activeWorkspace": {"id": 3, "name": "3"}},
]


def win(gr, monitor="eDP-1", workspace="1", wid="0xabc"):
    rect = Rect(0, 0, gr[2], gr[3], monitor, gr)
    return Window(wid, 1, "app", "title", workspace=workspace, rect=rect)


def png_bytes(w=40, h=30, color=(10, 20, 30)):
    out = io.BytesIO()
    Image.new("RGB", (w, h), color).save(out, "PNG")
    return out.getvalue()


class RegionTests(unittest.TestCase):
    def test_window_on_scaled_monitor(self):
        r = capture_region_for_window(win((10.4, 20.6, 800.5, 600.2)), MONITORS)
        self.assertEqual(r.grim_args, ["-g", "10,21 800x600", "-"])
        self.assertEqual(r.command_line, 'grim -g "10,21 800x600" -')
        self.assertEqual((r.width, r.height, r.origin_x, r.origin_y), (800, 600, 10, 21))

    def test_window_on_unscaled_monitor_and_min_size(self):
        r = capture_region_for_window(win((1920, 0, 0.2, 0.4), "DP-1"), MONITORS)
        self.assertEqual(r.grim_args, ["-g", "1920,0 1x1", "-"])
        self.assertEqual((r.width, r.height), (1, 1))

    def test_focused_monitor_fallback_uses_logical_box(self):
        r = capture_region_for_window(None, MONITORS)
        self.assertEqual(r.grim_args, ["-o", "eDP-1", "-"])
        self.assertEqual((r.width, r.height, r.origin_x, r.origin_y), (1920, 1200, 0, 0))
        self.assertIsNone(capture_region_for_window(None, []))

    def test_window_without_rect(self):
        w = Window("0x1", 1, "a", "t")
        self.assertIsNone(capture_region_for_window(w, MONITORS))

    def test_visibility(self):
        self.assertTrue(window_is_visible(win((0, 0, 1, 1), workspace="1"), MONITORS))
        self.assertTrue(window_is_visible(win((0, 0, 1, 1), workspace="3"), MONITORS))
        self.assertFalse(window_is_visible(win((0, 0, 1, 1), workspace="2"), MONITORS))

    def test_screenshot_to_global(self):
        self.assertEqual(visual.screenshot_to_global(5, 7, 100, 200), (105, 207))


@unittest.skipIf(Image is None, "Pillow not installed")
class SomTests(unittest.TestCase):
    def els(self):
        return [
            Element(0, "button", "A", rect=Rect(0, 0, 20, 10, "eDP-1", (110.0, 205.0, 20.0, 10.0))),
            Element(1, "button", "no rect"),
        ]

    def test_no_elements_returns_same_bytes(self):
        png = png_bytes()
        self.assertIs(annotate_som_png(png, []), png)
        self.assertIs(annotate_som_png(png, [Element(0, "x")]), png)

    def test_annotation_changes_valid_png(self):
        png = png_bytes(60, 40)
        out = annotate_som_png(png, self.els(), 100, 200)
        self.assertNotEqual(out, png)
        with Image.open(io.BytesIO(out)) as img:
            self.assertEqual((img.format, img.size), ("PNG", (60, 40)))

    def test_resize_to_logical_size(self):
        out = visual.resize_png(png_bytes(80, 60), 60, 45)
        self.assertEqual(visual.png_size(out), (60, 45))
        same = png_bytes(60, 45)
        self.assertIs(visual.resize_png(same, 60, 45), same)


def client(address, ws="1", ws_id=1, at=(0, 0), size=(800, 600), monitor=0, focus=1, **kw):
    return {"address": address, "workspace": {"id": ws_id, "name": ws}, "at": list(at),
            "size": list(size), "monitor": monitor, "mapped": True, "hidden": False,
            "floating": False, "fullscreen": 0, "focusHistoryID": focus,
            "class": kw.pop("cls", "app"), "title": kw.pop("title", "title"), **kw}


SCRATCH_MONITORS = [{**MONITORS[0], "id": 0, "specialWorkspace": {"id": -98, "name": "special:scratchpad"}}]


class OcclusionTests(unittest.TestCase):
    def test_special_workspace_covers_regular_window(self):
        target = client("0xabc", cls="Antigravity")
        hermes = client("0xdef", ws="special:scratchpad", ws_id=-98, focus=0, cls="Alacritty", title="Hermes")
        reason = visual.detect_occlusion(target, [target, hermes], SCRATCH_MONITORS)
        self.assertEqual(reason, "covered by active special workspace 'special:scratchpad' "
                                 "by 'Alacritty' ('Hermes')")

    def test_window_inside_active_special_workspace_is_not_occluded(self):
        hermes = client("0xdef", ws="special:scratchpad", ws_id=-98, focus=0)
        self.assertIsNone(visual.detect_occlusion(hermes, [hermes], SCRATCH_MONITORS))

    def test_empty_special_name_and_other_monitor_are_ignored(self):
        mons = [{**MONITORS[0], "id": 0, "specialWorkspace": {"id": 0, "name": ""}},
                {**MONITORS[1], "id": 1, "specialWorkspace": {"id": -98, "name": "special:x"}}]
        target = client("0xabc")
        self.assertIsNone(visual.detect_occlusion(target, [target], mons))

    def test_fullscreen_sibling_covers(self):
        target = client("0xabc")
        full = client("0xdef", fullscreen=1, focus=0, cls="mpv", title="video")
        self.assertEqual(visual.detect_occlusion(target, [target, full], MONITORS), "covered by 'mpv' ('video')")
        other_ws = client("0xdef", ws="2", ws_id=2, fullscreen=1, focus=0)
        self.assertIsNone(visual.detect_occlusion(target, [target, other_ws], MONITORS))

    def test_floating_overlap_threshold_and_z_order(self):
        target = client("0xabc", at=(0, 0), size=(100, 100))
        big = client("0xdef", at=(0, 0), size=(100, 60), floating=True, cls="pavucontrol")
        small = client("0xdef", at=(0, 0), size=(100, 40), floating=True)
        self.assertEqual(visual.detect_occlusion(target, [target, big], MONITORS), "covered by 'pavucontrol' ('title')")
        self.assertIsNone(visual.detect_occlusion(target, [target, small], MONITORS))  # 40 % < 50 %
        focused_target = {**target, "focusHistoryID": 0}
        self.assertIsNone(visual.detect_occlusion(focused_target, [focused_target, big], MONITORS))
        floating_target = {**target, "floating": True}
        self.assertIsNone(visual.detect_occlusion(floating_target, [floating_target, big], MONITORS))
        self.assertIsNotNone(visual.detect_occlusion(floating_target, [floating_target, {**big, "focusHistoryID": 0}],
                                                     MONITORS))
        hidden = {**big, "hidden": True}
        self.assertIsNone(visual.detect_occlusion(target, [target, hidden], MONITORS))


class FakeHypr:
    def __init__(self, move_ok=True, monitors=MONITORS, clients=()):
        self.moves, self.move_ok, self._monitors, self._clients = [], move_ok, monitors, list(clients)

    def monitors(self):
        return self._monitors

    def clients(self):
        return self._clients

    def move_cursor(self, x, y):
        self.moves.append((x, y))
        return self.move_ok


@unittest.skipIf(Image is None, "Pillow not installed")
class CaptureTests(unittest.TestCase):
    def test_capture_resizes_to_logical_and_reports_origin(self):
        calls = []

        def runner(cmd):
            calls.append(cmd)
            return 0, png_bytes(1067, 800), ""  # physical px at 1.3333x

        snap = capture_screen(FakeHypr(), win((10, 20, 800, 600)), runner=runner)
        self.assertEqual(calls, [["grim", "-g", "10,20 800x600", "-"]])
        self.assertEqual((snap.mode, snap.width, snap.height), ("vision", 800, 600))
        self.assertEqual(visual.png_size(base64.b64decode(snap.image_b64)), (800, 600))
        self.assertIn("origin=10,20", snap.note)

    def test_som_mode_when_elements(self):
        el = Element(0, "button", "A", rect=Rect(0, 0, 20, 10, "eDP-1", (12.0, 22.0, 20.0, 10.0)))
        snap = capture_screen(
            FakeHypr(), win((10, 20, 80, 60)), elements=[el],
            runner=lambda c: (0, png_bytes(80, 60), ""),
        )
        self.assertEqual(snap.mode, "som")

    def test_hidden_workspace_is_not_captured(self):
        runner = mock.Mock()
        snap = capture_screen(FakeHypr(), win((0, 0, 10, 10), workspace="7"), runner=runner)
        runner.assert_not_called()
        self.assertIsNone(snap.image_b64)
        self.assertIn("not visible", snap.note)

    def test_occluded_window_is_not_captured(self):
        runner = mock.Mock()
        el = Element(0, "button", "A")
        hypr = FakeHypr(monitors=SCRATCH_MONITORS, clients=[
            client("0xabc"), client("0xdef", ws="special:scratchpad", ws_id=-98, cls="Alacritty", title="Hermes")])
        snap = capture_screen(hypr, win((10, 20, 800, 600)), elements=[el], runner=runner)
        runner.assert_not_called()
        self.assertEqual((snap.image_b64, snap.image_mime, snap.width, snap.height, snap.mode),
                         (None, None, 0, 0, "vision"))
        self.assertEqual(snap.elements, [el])
        self.assertTrue(snap.note.startswith("window_occluded: covered by active special workspace "
                                             "'special:scratchpad' by 'Alacritty' ('Hermes'). Focus"))
        self.assertIn("mode='ax'", snap.note)

    def test_grim_failure(self):
        snap = capture_screen(FakeHypr(), None, runner=lambda c: (1, b"", "boom"))
        self.assertIsNone(snap.image_b64)
        self.assertIn("boom", snap.note)

    def test_monitor_capture(self):
        calls = []
        snap = capture_screen(
            FakeHypr(), None, runner=lambda c: (calls.append(c) or (0, png_bytes(40, 30), ""))
        )
        self.assertEqual(calls, [["grim", "-o", "eDP-1", "-"]])
        self.assertEqual((snap.width, snap.height), (1920, 1200))


class FakePointer:
    instances = []

    def __init__(self, fail_on=None, enter_error=None):
        self.events, self.closed, self.fail_on, self.enter_error = [], False, fail_on, enter_error
        FakePointer.instances.append(self)

    def __enter__(self):
        if self.enter_error:
            raise self.enter_error
        return self

    def __exit__(self, *exc):
        self.closed = True

    def click(self, button="left", count=1):
        if self.fail_on == "click":
            raise OSError("write failed")
        self.events.append(("click", button, count))

    def scroll(self, direction, amount=3):
        if self.fail_on == "scroll":
            raise OSError("write failed")
        self.events.append(("scroll", direction, amount))


class ActionTests(unittest.TestCase):
    def setUp(self):
        FakePointer.instances = []

    def test_click_rejects_background(self):
        hypr = FakeHypr()
        res = click_xy_wl(hypr, 1, 2, delivery_mode="background", pointer_factory=FakePointer)
        self.assertEqual((res.ok, res.code), (False, "foreground_required"))
        self.assertEqual((hypr.moves, FakePointer.instances), ([], []))

    def test_click_moves_and_clicks(self):
        hypr = FakeHypr()
        res = click_xy_wl(hypr, 10.4, 20, button="right", click_count=2, pointer_factory=FakePointer)
        self.assertTrue(res.ok)
        self.assertEqual((res.path, res.effect, res.delivery_mode), ("hypr_uinput", "unverifiable", "foreground"))
        self.assertEqual(res.data, {"x": 10.4, "y": 20, "button": "right", "click_count": 2})
        self.assertEqual(hypr.moves, [(10.4, 20)])
        p = FakePointer.instances[0]
        self.assertEqual(p.events, [("click", "right", 2)])
        self.assertTrue(p.closed)

    def test_click_with_nudge_capable_pointer_nudges_and_repins(self):
        class NudgePointer(FakePointer):
            def nudge(self):
                self.events.append(("nudge",))

        hypr = FakeHypr()
        with mock.patch.object(visual.time, "sleep"):
            res = click_xy_wl(hypr, 548, 53.5, pointer_factory=NudgePointer)
        self.assertTrue(res.ok)
        self.assertEqual(hypr.moves, [(548, 53.5), (548, 53.5)])
        self.assertEqual(FakePointer.instances[0].events, [("nudge",), ("click", "left", 1)])

    def test_click_closes_pointer_on_write_failure(self):
        res = click_xy_wl(FakeHypr(), 1, 1, pointer_factory=lambda: FakePointer(fail_on="click"))
        self.assertFalse(res.ok)
        self.assertTrue(FakePointer.instances[0].closed)

    def test_click_cursor_move_failure_opens_no_pointer(self):
        res = click_xy_wl(FakeHypr(move_ok=False), 1, 1, pointer_factory=FakePointer)
        self.assertEqual(res.code, "cursor_move_failed")
        self.assertEqual(FakePointer.instances, [])

    def test_click_uinput_unavailable(self):
        res = click_xy_wl(
            FakeHypr(), 1, 1, pointer_factory=lambda: FakePointer(enter_error=PermissionError("denied"))
        )
        self.assertEqual(res.code, "uinput_unavailable")

    def test_click_invalid_button(self):
        self.assertEqual(
            click_xy_wl(FakeHypr(), 1, 1, button="x", pointer_factory=FakePointer).code, "invalid_button"
        )

    def test_scroll_rejects_background_and_bad_direction(self):
        hypr = FakeHypr()
        self.assertEqual(
            scroll_wl(hypr, "down", delivery_mode="background", pointer_factory=FakePointer).code,
            "foreground_required",
        )
        res = scroll_wl(hypr, "diagonal", pointer_factory=FakePointer)
        self.assertEqual(res.code, "invalid_direction")
        self.assertEqual((hypr.moves, FakePointer.instances), ([], []))

    def test_scroll_with_and_without_position(self):
        hypr = FakeHypr()
        res = scroll_wl(hypr, "down", 5, x=100, y=200, pointer_factory=FakePointer)
        self.assertTrue(res.ok)
        self.assertEqual(hypr.moves, [(100, 200)])
        self.assertEqual(FakePointer.instances[0].events, [("scroll", "down", 5)])
        scroll_wl(hypr, "up", pointer_factory=FakePointer)
        self.assertEqual(hypr.moves, [(100, 200)])  # no x/y -> cursor untouched
        self.assertEqual(FakePointer.instances[1].events, [("scroll", "up", 3)])

    def test_scroll_closes_pointer_on_write_failure(self):
        res = scroll_wl(FakeHypr(), "up", pointer_factory=lambda: FakePointer(fail_on="scroll"))
        self.assertFalse(res.ok)
        self.assertTrue(FakePointer.instances[0].closed)


@unittest.skipIf(sys.platform == "win32", "Linux-only: /dev/uinput virtual pointer")
class UinputPointerTests(unittest.TestCase):
    def test_struct_sizes(self):
        self.assertEqual(len(pack_uinput_setup()), 92)
        self.assertEqual(len(pack_input_event(visual.EV_KEY, visual.BTN_LEFT, 1, now=12.5)), 24)
        self.assertEqual(pack_input_event(1, 0x110, 1, now=3.25)[:16], (3).to_bytes(8, "little") + (250000).to_bytes(8, "little"))

    def test_lifecycle_creates_writes_and_destroys(self):
        ioctls, writes, closed = [], [], []
        with mock.patch.object(visual.os, "open", return_value=7), \
             mock.patch.object(visual.os, "write", side_effect=lambda fd, b: writes.append(b)), \
             mock.patch.object(visual.os, "close", side_effect=closed.append), \
             mock.patch.object(visual.fcntl, "ioctl", side_effect=lambda fd, req, *a: ioctls.append(req)), \
             mock.patch.object(visual.time, "sleep"):
            with UinputPointer() as p:
                p.click("left", 1)
                p.scroll("down", 2)
        self.assertIn(visual.UI_DEV_CREATE, ioctls)
        self.assertEqual(ioctls[-1], visual.UI_DEV_DESTROY)
        self.assertEqual(closed, [7])
        self.assertEqual(len(writes), 4 + 4)  # click: 2x(key+syn); scroll: 2x(rel+syn)
        self.assertTrue(all(len(w) == 24 for w in writes))

    def test_destroyed_even_if_body_raises_or_setup_fails(self):
        closed, ioctls = [], []

        def ioctl(fd, req, *a):
            ioctls.append(req)
            if req == visual.UI_DEV_SETUP:
                raise OSError("nope")

        with mock.patch.object(visual.os, "open", return_value=9), \
             mock.patch.object(visual.os, "close", side_effect=closed.append), \
             mock.patch.object(visual.fcntl, "ioctl", side_effect=ioctl), \
             mock.patch.object(visual.time, "sleep"):
            with self.assertRaises(OSError):
                UinputPointer().__enter__()
        self.assertEqual(closed, [9])
        self.assertNotIn(visual.UI_DEV_DESTROY, ioctls)  # never created

        closed.clear()
        with mock.patch.object(visual.os, "open", return_value=9), \
             mock.patch.object(visual.os, "close", side_effect=closed.append), \
             mock.patch.object(visual.fcntl, "ioctl"), \
             mock.patch.object(visual.time, "sleep"):
            with self.assertRaises(RuntimeError), UinputPointer():
                raise RuntimeError("body failed")
        self.assertEqual(closed, [9])

    def test_missing_device(self):
        with self.assertRaises(OSError):
            UinputPointer("/nonexistent/uinput").__enter__()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


class CliDriver:
    """Duck-typed driver: only what KesselEngine touches for these commands."""

    name = "fake"

    def __init__(self):
        self.calls = []
        self.windows = [Window("0xabc", 1, "hermes", "Hermes", workspace="1", focused=True)]

    def list_windows(self):
        return self.windows

    def capture_visual(self, window=None, *, annotate_som=True):
        self.calls.append(("capture", window.id if window else None, annotate_som))
        return Snapshot("", window, width=4, height=3, mode="vision",
                        image_b64=base64.b64encode(b"\x89PNG-fake").decode(), image_mime="image/png",
                        note="origin=0,0")

    def click_xy(self, x, y, *, button="left", click_count=1, delivery_mode="foreground"):
        self.calls.append(("click_xy", x, y, button, click_count, delivery_mode))
        return ActionResult(True, "click_xy", delivery_mode=delivery_mode, path="hypr_uinput")

    def scroll(self, direction, amount=3, *, x=None, y=None, delivery_mode="foreground"):
        self.calls.append(("scroll", direction, amount, x, y, delivery_mode))
        return ActionResult(True, "scroll", delivery_mode=delivery_mode)


def run_cli(argv):
    driver = CliDriver()
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = main(argv, engine=KesselEngine(driver))
    return code, out.getvalue(), err.getvalue(), driver


class CliTests(unittest.TestCase):
    def test_capture_json(self):
        code, out, _, driver = run_cli(["capture", "hermes", "--json"])
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual(base64.b64decode(data["image_b64"]), b"\x89PNG-fake")
        self.assertEqual(data["png_bytes"], 9)
        self.assertEqual(driver.calls, [("capture", "0xabc", True)])

    def test_capture_out_file_and_no_som(self):
        import os
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "shot.png")
            code, out, _, driver = run_cli(["capture", "--out", path, "--no-som"])
            self.assertEqual(code, 0)
            with open(path, "rb") as f:
                self.assertEqual(f.read(), b"\x89PNG-fake")
        self.assertEqual(driver.calls, [("capture", "0xabc", False)])  # no arg -> focused window
        self.assertIn("saved to", out)

    def test_capture_unknown_window(self):
        code, out, _, _ = run_cli(["capture", "nope", "--json"])
        self.assertEqual((code, json.loads(out)["code"]), (1, "window_not_found"))

    def test_click_xy_requires_foreground(self):
        code, out, _, driver = run_cli(["click-xy", "10", "20", "--json"])
        self.assertEqual((code, json.loads(out)["code"]), (1, "foreground_required"))
        self.assertEqual(driver.calls, [])
        code, _, _, driver = run_cli(
            ["click-xy", "10", "-20", "--button", "right", "--count", "2", "--foreground"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(driver.calls, [("click_xy", 10.0, -20.0, "right", 2, "foreground")])

    def test_scroll(self):
        code, out, _, driver = run_cli(["scroll", "down", "--json"])
        self.assertEqual((code, json.loads(out)["code"]), (1, "foreground_required"))
        code, _, _, driver = run_cli(["scroll", "up", "--amount", "5", "--x", "1", "--y", "2", "--foreground"])
        self.assertEqual(code, 0)
        self.assertEqual(driver.calls, [("scroll", "up", 5, 1.0, 2.0, "foreground")])
        self.assertEqual(run_cli(["scroll", "up", "--x", "1", "--foreground"])[0], 1)
        self.assertEqual(run_cli(["scroll", "sideways", "--foreground"])[0], 1)


if __name__ == "__main__":
    unittest.main()
