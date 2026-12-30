"""Pure unit tests for the generic X11 driver: no X server, no AT-SPI bus, no clipboard tools.

``X11Client``, ``XTestClient``, ``X11Clipboard``, ``AtspiClient`` and ``MprisClient`` are replaced by
fakes; the ctypes layer is only exercised where it needs no display (keymap planning, loaders).
"""

import base64
import contextlib
import os
import struct
import sys
import time
import unittest
import zlib
from dataclasses import replace
from unittest import mock

from kessel.core.engine import VISUAL_FALLBACK_NOTE, KesselEngine
from kessel.core.types import ActionResult, Element, Rect, Snapshot, Window
from kessel.drivers import make_driver
from kessel.drivers.linux_common import som
from kessel.drivers.linux_common.doctor import format_doctor
from kessel.drivers.linux_common.som import encode_rgb_png, png_size
from kessel.drivers.x11_atspi import X11AtspiDriver, input_x11, x11
from kessel.drivers.x11_atspi.doctor import run_doctor
from kessel.drivers.x11_atspi.input_x11 import (
    X11_MODIFIERS,
    X11_SPECIAL_KEYS,
    X11Clipboard,
    XTestClient,
    needs_clipboard_paste,
    parse_x11_combo,
)
from kessel.drivers.x11_atspi.x11 import (
    STICKY_DESKTOP,
    X11Client,
    X11Error,
    clip_region,
    desktop_label,
    detect_x11_occlusion,
    format_xid,
    map_x11_atspi_rect,
    parse_desktop_names,
    parse_wm_class,
    parse_xid,
    resolve_workspace_index,
    ximage_to_rgb,
)

try:
    from PIL import Image
except ImportError:  # the 3.11 venv may lack Pillow
    Image = None

A = "org.a11y.atspi."
FIELD = (":1.42", "/org/a11y/atspi/accessible/7")
BUTTON = (":1.42", "/org/a11y/atspi/accessible/8")
WINDOW = (":1.42", "/org/a11y/atspi/accessible/2")
APP = (":1.42", "/org/a11y/atspi/accessible/root")
MONITORS = [{"name": "VNC-0", "x": 0, "y": 0, "width": 1440, "height": 900, "primary": True}]


def _unpack(args):
    return args.unpack() if hasattr(args, "unpack") else args


def win(xid, app, title, *, rect=(100, 50, 400, 300), workspace="1", on_screen=True, pid=4242, focused=False):
    r = Rect(rect[0], rect[1], rect[2], rect[3], "VNC-0", tuple(float(v) for v in rect)) if rect else None
    return Window(format_xid(xid), pid, app, title, workspace, focused, on_screen, r)


def decode_png_rgb(png: bytes) -> tuple[int, int, bytes]:
    """Minimal decoder for the stdlib PNG of ``encode_rgb_png`` (filter 0 rows, RGB 8 bit)."""
    w, h = png_size(png)
    pos, idat = 8, b""
    while pos < len(png):
        (length,) = struct.unpack(">I", png[pos:pos + 4])
        tag = png[pos + 4:pos + 8]
        if tag == b"IDAT":
            idat += png[pos + 8:pos + 8 + length]
        pos += 12 + length
    raw = zlib.decompress(idat)
    stride = w * 3
    rows = [raw[y * (stride + 1):(y + 1) * (stride + 1)] for y in range(h)]
    assert all(r[0] == 0 for r in rows)
    return w, h, b"".join(r[1:] for r in rows)


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakeX11:
    display = None
    xauthority = None

    def __init__(self, windows=None, active="0x100", current="1", available=True, wm="Xfwm4"):
        self.windows = windows if windows is not None else [win(0x100, "Mousepad", "Compose - Mousepad")]
        self.active = active
        self.current = current
        self.available = available
        self.wm = wm
        self.focused, self.moved, self.grabs = [], [], []

    def _check(self):
        if not self.available:
            raise X11Error("cannot open X display ':1'")

    def is_available(self):
        return (True, "connected to :1 (1440x900)") if self.available else (False, "cannot open X display ':1'")

    def wm_name(self):
        self._check()
        return self.wm

    def screen_size(self):
        self._check()
        return 1440, 900

    def monitors(self):
        self._check()
        return MONITORS

    def current_workspace(self):
        self._check()
        return self.current

    def desktop_names(self):
        return []

    def active_window_id(self):
        return self.active

    def list_windows_stacking(self):
        self._check()
        return [replace(w) for w in self.windows]

    def list_windows(self):
        return [replace(w, focused=w.id == self.active) for w in self.list_windows_stacking()]

    def active_window(self):
        self._check()
        return next((replace(w, focused=True) for w in self.windows if w.id == self.active), None)

    def focus_window(self, window_id):
        self.focused.append(window_id)
        self.active = window_id
        return ActionResult(True, "focus_window", message=f"Focused {window_id}")

    def move_window(self, window_id, workspace, follow=False):
        self.moved.append((window_id, workspace, follow))
        return ActionResult(True, "move_window", message=f"Moved {window_id} to workspace {workspace}")

    def grab_region_png(self, x, y, w, h):
        self.grabs.append((x, y, w, h))
        return encode_rgb_png(w, h, bytes([10, 20, 30]) * (w * h))


class FakeXTest:
    """Records input; Ctrl+V pastes the fake clipboard into the fake AT-SPI field."""

    def __init__(self, atspi=None, clipboard=None, available=True, ascii_fails=False):
        self.atspi, self.clipboard = atspi, clipboard
        self.available = available
        self.ascii_fails = ascii_fails
        self.events = []

    def is_available(self):
        return (True, "XTEST 2.2") if self.available else (False, "XTEST extension not available")

    def move_pointer(self, x, y):
        self.events.append(("move", x, y))

    def click_button(self, button, count=1):
        self.events.append(("click", button, count))

    def scroll(self, direction, amount=3):
        self.events.append(("scroll", direction, amount))

    def send_combo(self, combo):
        parse_x11_combo(combo)
        self.events.append(("combo", combo))
        if self.atspi is not None:
            if combo == "ctrl+v" and self.clipboard is not None:
                self.atspi.text = self.clipboard.content
            elif combo == "BackSpace":
                self.atspi.text = ""

    def type_ascii(self, text):
        if self.ascii_fails:
            raise ValueError("key not in keymap")
        self.events.append(("type", text))
        if self.atspi is not None:
            self.atspi.text += text


class FakeServing:
    def __init__(self, ok):
        self.ok = ok

    def wait_served(self, timeout=1.0):
        return self.ok


class FakeClipboard:
    def __init__(self, content="PREV", serve_ok=True):
        self.content = content
        self.serve_ok = serve_ok
        self.log = []

    def save(self):
        self.log.append(("save", self.content))
        return self.content

    @contextlib.contextmanager
    def serve(self, text):
        self.log.append(("serve", text))
        if self.serve_ok:
            self.content = text
        yield FakeServing(self.serve_ok)

    def restore(self, prev):
        self.log.append(("restore", prev))
        self.content = prev

    def finish(self):
        self.log.append(("finish",))


class FakeAtspi:
    """One window with a button and an entry; switchable EditableText, focus and bus availability."""

    def __init__(self, *, editable=True, focused=True, pid=4242, title="Compose - Mousepad", available=True):
        self.editable, self.focused, self.pid, self.title = editable, focused, pid, title
        self.available = available
        self.text = ""
        self.calls = []

    def is_available(self):
        return (True, "AT-SPI bus ok (3 apps)") if self.available else (False, "AT-SPI bus unreachable: no bus")

    def pid_of(self, bus_name):
        return self.pid

    def call(self, o, iface, method, args=None, ms=3000):
        self.calls.append((o, iface, method))
        if method == "SetTextContents":
            if not self.editable:
                raise RuntimeError("no EditableText")
            self.text = _unpack(args)[0]
            return (True,)
        if method == "GetText":
            return (self.text,)
        if method == "GetState":
            return ([1 << 8 | 1 << 24 | ((1 << 12) if self.focused else 0), 0],)  # enabled, sensitive
        if method == "GetRole":
            return ({FIELD: 79, BUTTON: 43, WINDOW: 23, APP: 75}[o],)
        if method in ("GrabFocus", "DoAction"):
            return (True,)
        if method == "Get":
            _, name = _unpack(args)
            if name == "CharacterCount":
                return (len(self.text),)
            if name == "Name":
                return ({FIELD: "", BUTTON: "OK", WINDOW: self.title, APP: "mousepad"}[o],)
            if name == "Parent":
                return ({FIELD: WINDOW, BUTTON: WINDOW, WINDOW: APP}[o],)
        raise RuntimeError(f"unexpected {iface}.{method}")

    def inspect_window_mapped(self, window, *, map_rect=None, seen_only=True, max_elements=200):
        snap = Snapshot(snapshot_id="", window=window, mode="ax")
        if not self.available:
            snap.note = "AT-SPI bus unreachable: no bus"
            return snap
        win_ext = (0, 0, 400, 300)
        for i, (ref, role, label, ext) in enumerate(
            [(BUTTON, "button", "OK", (10, 20, 80, 30)), (FIELD, "entry", "", (10, 60, 200, 24))], start=1
        ):
            snap.elements.append(Element(
                i, role, label, rect=map_rect(ext, win_ext) if map_rect else None, native_ref=ref,
                attributes={"atspi_role_id": {"button": 43, "entry": 79}[role], "editable": role == "entry"},
            ))
        snap.width, snap.height = 400, 300
        return snap

    def list_accessible_windows(self):
        return [Window("atspi::1.42:/org/a11y/atspi/accessible/2", self.pid, "mousepad", self.title)]

    def verify_fresh(self, element):
        return True, ""


class FakeMpris:
    def status(self):
        return []

    def control(self, action, player=None):
        return ActionResult(True, "media_control", message=action)


def make_rig(*, windows=None, active="0x100", current="1", x11_ok=True, xtest_ok=True,
             editable=True, focused=True, atspi_ok=True, clip="PREV", serve_ok=True, ascii_fails=False,
             atspi_pid=4242):
    fx = FakeX11(windows=windows, active=active, current=current, available=x11_ok)
    fa = FakeAtspi(editable=editable, focused=focused, available=atspi_ok, pid=atspi_pid)
    fc = FakeClipboard(clip, serve_ok=serve_ok)
    ft = FakeXTest(fa, fc, available=xtest_ok, ascii_fails=ascii_fails)
    driver = X11AtspiDriver(x11=fx, xtest=ft, clipboard=fc, atspi=fa, mpris=FakeMpris())
    return driver, KesselEngine(driver), fx, ft, fc, fa


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


class XidAndPropertyParsingTests(unittest.TestCase):
    def test_format_and_parse_xid_round_trip(self):
        self.assertEqual(format_xid(0x1E00007), "0x1e00007")
        self.assertEqual(parse_xid("0x1e00007"), 0x1E00007)
        self.assertEqual(parse_xid("0X1E00007"), 0x1E00007)
        self.assertEqual(parse_xid("31457287"), 31457287)
        self.assertEqual(parse_xid(42), 42)
        self.assertEqual(parse_xid(format_xid(123456)), 123456)
        self.assertEqual(int(format_xid(0xABC), 16), 0xABC)  # what KesselBackend._wid_int() does

    def test_parse_xid_rejects_garbage(self):
        for bad in ("", "abc", "0x", "0", "-5", "atspi::1.2:/x"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse_xid(bad)

    def test_parse_wm_class(self):
        self.assertEqual(parse_wm_class(b"mousepad\x00Mousepad\x00"), "Mousepad")
        self.assertEqual(parse_wm_class(b"xterm\x00"), "xterm")
        self.assertEqual(parse_wm_class(b"navigator\x00firefox"), "firefox")
        self.assertEqual(parse_wm_class(b""), "")
        self.assertEqual(parse_wm_class(None), "")

    def test_parse_desktop_names(self):
        self.assertEqual(parse_desktop_names(b"Main\x00Web\x00Chat\x00"), ["Main", "Web", "Chat"])
        self.assertEqual(parse_desktop_names("Él\x00\x00Tres".encode()), ["Él", "", "Tres"])
        self.assertEqual(parse_desktop_names(b""), [])

    def test_desktop_label(self):
        self.assertEqual(desktop_label(0), "1")
        self.assertEqual(desktop_label(3), "4")
        self.assertEqual(desktop_label(None), "1")
        self.assertEqual(desktop_label(STICKY_DESKTOP), "all")
        self.assertEqual(desktop_label(1, ["Main", "Web"]), "Web")
        self.assertEqual(desktop_label(1, ["Main", "  "]), "2")  # empty name -> number
        self.assertEqual(desktop_label(5, ["Main"]), "6")

    def test_resolve_workspace_index(self):
        names = ["Main", "Web", ""]
        self.assertEqual(resolve_workspace_index("1"), 0)
        self.assertEqual(resolve_workspace_index(2), 1)
        self.assertEqual(resolve_workspace_index("0"), 0)
        self.assertEqual(resolve_workspace_index(0), 0)
        self.assertEqual(resolve_workspace_index("all"), STICKY_DESKTOP)
        self.assertEqual(resolve_workspace_index("ALL"), STICKY_DESKTOP)
        self.assertEqual(resolve_workspace_index("web", names), 1)
        self.assertEqual(resolve_workspace_index(" Main ", names), 0)
        self.assertEqual(resolve_workspace_index("3", names), 2)
        for bad in ("", "-1", "nowhere", -2):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                resolve_workspace_index(bad, names)

    def test_labels_round_trip_through_resolve(self):
        names = ["Main", "", "Chat"]
        for idx in (0, 1, 2, STICKY_DESKTOP):
            with self.subTest(idx=idx):
                self.assertEqual(resolve_workspace_index(desktop_label(idx, names), names), idx)

    def test_numeric_names_match_by_name_first(self):
        self.assertEqual(resolve_workspace_index("2", ["2", "1"]), 0)

    def test_clip_region(self):
        self.assertEqual(clip_region(100, 50, 400, 300, 1440, 900), (100, 50, 400, 300))
        self.assertEqual(clip_region(-10, -20, 100, 100, 1440, 900), (0, 0, 90, 80))
        self.assertEqual(clip_region(1400, 880, 100, 100, 1440, 900), (1400, 880, 40, 20))
        self.assertIsNone(clip_region(2000, 0, 10, 10, 1440, 900))
        self.assertIsNone(clip_region(0, 0, 0, 10, 1440, 900))


class OcclusionTests(unittest.TestCase):
    def setUp(self):
        self.target = win(0x100, "Mousepad", "notes", rect=(100, 100, 400, 300))

    def test_window_on_top_is_not_occluded(self):
        cover = win(0x200, "Firefox", "web", rect=(100, 100, 400, 300))
        self.assertIsNone(detect_x11_occlusion(self.target.id, [cover, self.target], "1"))

    def test_window_above_covering_more_than_half(self):
        cover = win(0x200, "Firefox", "web", rect=(100, 100, 400, 200))  # 66 %
        self.assertEqual(
            detect_x11_occlusion(self.target.id, [self.target, cover], "1"), "covered by 'Firefox' ('web')"
        )

    def test_exactly_half_or_less_is_not_occlusion(self):
        half = win(0x200, "Firefox", "web", rect=(100, 100, 400, 150))  # exactly 50 %
        small = win(0x300, "xterm", "sh", rect=(450, 350, 200, 200))
        self.assertIsNone(detect_x11_occlusion(self.target.id, [self.target, half, small], "1"))

    def test_only_windows_above_count_and_topmost_cover_reported(self):
        below = win(0x50, "Below", "b", rect=(0, 0, 1440, 900))
        cover1 = win(0x200, "Firefox", "web", rect=(0, 0, 1440, 900))
        cover2 = win(0x300, "Thunar", "files", rect=(0, 0, 1440, 900))
        self.assertIsNone(detect_x11_occlusion(self.target.id, [below, self.target], "1"))
        self.assertEqual(
            detect_x11_occlusion(self.target.id, [below, self.target, cover1, cover2], "1"),
            "covered by 'Firefox' ('web')",
        )

    def test_sticky_window_covers(self):
        panel = win(0x200, "Whisker", "menu", rect=(0, 0, 1440, 900), workspace="all")
        self.assertIn("Whisker", detect_x11_occlusion(self.target.id, [self.target, panel], "1"))

    def test_other_workspace_and_minimized_do_not_cover(self):
        other_ws = win(0x200, "Firefox", "web", rect=(0, 0, 1440, 900), workspace="2")
        minimized = win(0x300, "Thunar", "files", rect=(0, 0, 1440, 900), on_screen=False)
        no_rect = win(0x400, "Ghost", "g", rect=None)
        self.assertIsNone(detect_x11_occlusion(self.target.id, [self.target, other_ws, minimized, no_rect], "1"))

    def test_unknown_target_or_target_without_rect(self):
        cover = win(0x200, "Firefox", "web", rect=(0, 0, 1440, 900))
        self.assertIsNone(detect_x11_occlusion("0x999", [self.target, cover], "1"))
        bare = win(0x100, "Mousepad", "notes", rect=None)
        self.assertIsNone(detect_x11_occlusion(bare.id, [bare, cover], "1"))


class XImageConversionTests(unittest.TestCase):
    PIXELS = [(255, 0, 0), (0, 255, 0), (0, 0, 255), (1, 2, 3)]  # 2x2, row-major
    WANT = bytes(c for p in PIXELS for c in p)

    def _rows(self, per_pixel, width=2, pad=0):
        rows = []
        for y in range(2):
            row = b"".join(per_pixel(*p) for p in self.PIXELS[y * width:(y + 1) * width])
            rows.append(row + b"\xee" * pad)
        return b"".join(rows)

    def test_32bpp_bgrx_fast_path_with_row_padding(self):
        data = self._rows(lambda r, g, b: bytes([b, g, r, 0xFF]), pad=4)  # bytes_per_line 12
        got = ximage_to_rgb(data, 2, 2, 32, 12, 0xFF0000, 0x00FF00, 0x0000FF, 0)
        self.assertEqual(got, self.WANT)

    def test_32bpp_msb_first(self):
        data = self._rows(lambda r, g, b: bytes([0, r, g, b]))
        self.assertEqual(ximage_to_rgb(data, 2, 2, 32, 8, 0xFF0000, 0x00FF00, 0x0000FF, 1), self.WANT)

    def test_24bpp_packed_with_padding(self):
        data = self._rows(lambda r, g, b: bytes([b, g, r]), pad=2)  # 6 bytes + 2 pad
        self.assertEqual(ximage_to_rgb(data, 2, 2, 24, 8, 0xFF0000, 0x00FF00, 0x0000FF), self.WANT)

    def test_custom_masks_rgbx_generic_path(self):
        data = self._rows(lambda r, g, b: bytes([r, g, b, 0]))  # R=0xFF, G=0xFF00, B=0xFF0000 (LSB)
        self.assertEqual(ximage_to_rgb(data, 2, 2, 32, 8, 0x0000FF, 0x00FF00, 0xFF0000), self.WANT)

    def test_16bpp_rgb565(self):
        def px565(r, g, b):
            return ((r >> 3) << 11 | (g >> 2) << 5 | (b >> 3)).to_bytes(2, "little")

        pixels = [(255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 255)]
        data = b"".join(px565(*p) for p in pixels)
        got = ximage_to_rgb(data, 2, 2, 16, 4, 0xF800, 0x07E0, 0x001F)
        self.assertEqual(got, bytes(c for p in pixels for c in p))

    def test_invalid_layouts(self):
        with self.assertRaises(ValueError):
            ximage_to_rgb(b"\x00" * 7, 2, 2, 32, 8, 0xFF0000, 0xFF00, 0xFF)  # too short
        with self.assertRaises(ValueError):
            ximage_to_rgb(b"\x00" * 64, 2, 2, 8, 8, 0xFF0000, 0xFF00, 0xFF)  # 8 bpp
        with self.assertRaises(ValueError):
            ximage_to_rgb(b"", 0, 2, 32, 0, 0xFF0000, 0xFF00, 0xFF)

    def test_png_pixels_exact_without_pillow(self):
        data = self._rows(lambda r, g, b: bytes([b, g, r, 0]))
        rgb = ximage_to_rgb(data, 2, 2, 32, 8, 0xFF0000, 0x00FF00, 0x0000FF)
        with mock.patch.object(som, "Image", None):
            png = encode_rgb_png(2, 2, rgb)
        self.assertEqual(png_size(png), (2, 2))
        self.assertEqual(decode_png_rgb(png), (2, 2, self.WANT))

    @unittest.skipIf(Image is None, "Pillow not installed")
    def test_png_pixels_exact_with_pillow(self):
        import io

        data = self._rows(lambda r, g, b: bytes([b, g, r, 0]))
        png = encode_rgb_png(2, 2, ximage_to_rgb(data, 2, 2, 32, 8, 0xFF0000, 0x00FF00, 0x0000FF))
        with Image.open(io.BytesIO(png)) as img:
            self.assertEqual(img.size, (2, 2))
            self.assertEqual([img.getpixel((x, y)) for y in range(2) for x in range(2)], self.PIXELS)

    def test_full_hd_fast_path_is_fast(self):
        w, h = 1440, 900
        data = bytes([30, 20, 10, 0]) * (w * h)
        start = time.perf_counter()
        rgb = ximage_to_rgb(data, w, h, 32, w * 4, 0xFF0000, 0x00FF00, 0x0000FF)
        elapsed = time.perf_counter() - start
        self.assertEqual(rgb[:6], bytes([10, 20, 30, 10, 20, 30]))
        self.assertEqual(len(rgb), w * h * 3)
        self.assertLess(elapsed, 0.2)  # ~5 ms in practice; generous bound for loaded CI machines


class AtspiRectMappingTests(unittest.TestCase):
    def test_window_relative_extents_anchor_on_x11_rect(self):
        w = win(0x100, "Mousepad", "t", rect=(100, 50, 400, 300))
        rect = map_x11_atspi_rect((10, 20, 80, 30), (0, 0, 400, 300), w, MONITORS)
        self.assertEqual(rect.global_rect, (110.0, 70.0, 80.0, 30.0))
        self.assertEqual(rect.monitor, "VNC-0")

    def test_internal_scale_is_compensated(self):
        w = win(0x100, "Chromium", "t", rect=(100, 50, 400, 300))
        rect = map_x11_atspi_rect((20, 40, 160, 60), (0, 0, 800, 600), w, MONITORS)
        self.assertEqual(rect.global_rect, (110.0, 70.0, 80.0, 30.0))

    def test_screen_coordinates_used_as_is_and_second_monitor(self):
        mons = MONITORS + [{"name": "HDMI-1", "x": 1440, "y": 0, "width": 1920, "height": 1080}]
        rect = map_x11_atspi_rect((1500, 100, 50, 20), None, None, mons, coord_type=0)
        self.assertEqual(rect.global_rect, (1500.0, 100.0, 50.0, 20.0))
        self.assertEqual((rect.x, rect.y, rect.monitor), (60.0, 100.0, "HDMI-1"))

    def test_invalid_extents(self):
        w = win(0x100, "Mousepad", "t")
        self.assertIsNone(map_x11_atspi_rect(None, None, w, MONITORS))
        self.assertIsNone(map_x11_atspi_rect((1, 2, 0, 5), None, w, MONITORS))
        self.assertIsNone(map_x11_atspi_rect((1, 2, 3, 4), None, win(0x1, "a", "b", rect=None), MONITORS))


class ServerSideDecorationTests(unittest.TestCase):
    """T22b: under a reparenting WM (xfwm4) AT-SPI window extents are the FRAME, controls the CLIENT."""

    FRAME = (5, 5, 29, 5)  # _NET_FRAME_EXTENTS: left, right, top, bottom
    WIN_EXT = (-5, -29, 650, 514)  # thunar as measured: client 640x480 + frame

    def test_frame_extents_do_not_offset_or_rescale_controls(self):
        w = win(0x100, "Thunar", "t", rect=(955, 29, 640, 480))
        rect = map_x11_atspi_rect((4, 31, 37, 35), self.WIN_EXT, w, MONITORS, frame=self.FRAME)
        self.assertEqual(rect.global_rect, (959.0, 60.0, 37.0, 35.0))

    def test_negative_origin_that_is_not_the_frame_keeps_the_old_mapping(self):
        w = win(0x100, "Chromium", "t", rect=(100, 50, 400, 300))
        for frame in (self.FRAME, None):  # 800x600: an internal scale, whatever the origin
            rect = map_x11_atspi_rect((15, 11, 160, 60), (-5, -29, 800, 600), w, MONITORS, frame=frame)
            self.assertEqual(rect.global_rect, (110.0, 70.0, 80.0, 30.0))

    def _rig(self, frame):
        driver, engine, fx, _, _, fa = make_rig(windows=[win(0x100, "Thunar", "Compose - Mousepad",
                                                             rect=(955, 29, 640, 480))])
        if frame is not None:
            fx.frame_extents = lambda window_id: frame

        def inspect_window_mapped(window, *, map_rect=None, **kw):
            snap = Snapshot(snapshot_id="", window=window, mode="ax", width=650, height=514)
            snap.elements.append(Element(1, "button", "Back", rect=map_rect((4, 31, 37, 35), self.WIN_EXT)))
            return snap

        fa.inspect_window_mapped = inspect_window_mapped
        return driver

    def test_driver_passes_frame_extents_and_reports_client_size(self):
        snap = self._rig(self.FRAME).inspect()
        self.assertEqual(snap.elements[0].rect.global_rect, (959.0, 60.0, 37.0, 35.0))
        self.assertEqual((snap.width, snap.height), (640, 480))

    def test_without_the_property_the_mapping_is_unchanged(self):
        for frame in (None, ()):
            rect = self._rig(frame).inspect().elements[0].rect
            expected = map_x11_atspi_rect((4, 31, 37, 35), self.WIN_EXT,
                                          win(0x100, "T", "t", rect=(955, 29, 640, 480)), MONITORS)
            self.assertEqual(rect.global_rect, expected.global_rect)

    def test_client_reads_frame_extents(self):
        client = X11Client()
        client._cardinals = lambda xid, prop: [5, 5, 29, 5] if (xid, prop) == (0x100, "_NET_FRAME_EXTENTS") else []
        self.assertEqual(client.frame_extents("0x100"), (5, 5, 29, 5))
        self.assertIsNone(client.frame_extents("0x200"))
        self.assertIsNone(client.frame_extents("atspi::1.2:/x"))


class WindowModalityTests(unittest.TestCase):
    """T22c: ``_NET_WM_STATE_MODAL`` and ``WM_TRANSIENT_FOR`` reach :class:`Window`."""

    def _window(self, states, transient):
        client = X11Client()
        client.lib, client.dpy = mock.Mock(), 1
        client.lib.XDefaultRootWindow.return_value = 0x50
        props = {"_NET_WM_STATE": [1] if states else [], "WM_TRANSIENT_FOR": transient, "_NET_WM_PID": [7]}
        client._window_types = lambda xid: set()
        client._geometry = lambda xid: (0, 0, 10, 10, True)
        client._cardinals = lambda xid, prop: props.get(prop, [])
        client.atom_name = lambda atom: "_NET_WM_STATE_MODAL"
        client.get_property = lambda *a: None
        client._text = lambda *a: ""
        return client._window(0x100, [], MONITORS)

    def test_modal_dialog(self):
        got = self._window(True, [0x1e00007])
        self.assertEqual((got.modal, got.transient_for), (True, "0x1e00007"))

    def test_plain_window_and_root_or_zero_parent(self):
        for transient in ([], [0], [0x50]):
            got = self._window(False, transient)
            self.assertEqual((got.modal, got.transient_for), (False, None), transient)


class ComboAndTextTests(unittest.TestCase):
    def test_parse_combos(self):
        self.assertEqual(parse_x11_combo("a"), ([], "a"))
        self.assertEqual(parse_x11_combo("ctrl+shift+s"), (["Control_L", "Shift_L"], "s"))
        self.assertEqual(parse_x11_combo("Control+Alt+Delete"), (["Control_L", "Alt_L"], "Delete"))
        self.assertEqual(parse_x11_combo("super+enter"), (["Super_L"], "Return"))
        self.assertEqual(parse_x11_combo("cmd+option+esc"), (["Super_L", "Alt_L"], "Escape"))
        self.assertEqual(parse_x11_combo("pgdn"), ([], "Next"))
        self.assertEqual(parse_x11_combo("F24"), ([], "F24"))
        self.assertEqual(parse_x11_combo("alt+f4"), (["Alt_L"], "F4"))
        self.assertEqual(parse_x11_combo("XF86AudioPlay"), ([], "XF86AudioPlay"))
        self.assertEqual(parse_x11_combo("ctrl+plus"), (["Control_L"], "plus"))

    def test_invalid_combos(self):
        for combo in ("", "  ", "ctrl+", "+a", "ctrl+ctrl+a", "ctrl+control+a", "hyper+a", "ctrl+shift",
                      "ctrl+no key", None):
            with self.subTest(combo=combo), self.assertRaises(ValueError):
                parse_x11_combo(combo)

    def test_key_tables(self):
        self.assertEqual(X11_MODIFIERS["win"], "Super_L")
        self.assertEqual(X11_SPECIAL_KEYS["f12"], "F12")
        self.assertEqual(X11_SPECIAL_KEYS["prior"], "Prior")
        self.assertEqual(len([k for k in X11_SPECIAL_KEYS if k.startswith("f") and k[1:].isdigit()]), 24)

    def test_needs_clipboard_paste(self):
        self.assertFalse(needs_clipboard_paste("Hello, World! 123 ~@#"))
        self.assertFalse(needs_clipboard_paste(""))
        self.assertTrue(needs_clipboard_paste("¡Hola ñandú!"))
        self.assertTrue(needs_clipboard_paste("línea 1\nlínea 2"))
        self.assertTrue(needs_clipboard_paste("one\rtwo"))
        self.assertTrue(needs_clipboard_paste("price €5"))
        self.assertTrue(needs_clipboard_paste("ok 👍"))
        self.assertTrue(needs_clipboard_paste("tab\there"))


# ---------------------------------------------------------------------------
# ctypes layer without a display
# ---------------------------------------------------------------------------


class FakeXlib:
    KEYSYMS = {"Control_L": 0xFFE3, "Shift_L": 0xFFE1, "ISO_Level3_Shift": 0xFE03, "Return": 0xFF0D,
               "BackSpace": 0xFF08}

    def __init__(self):
        self.flushes = 0

    def XStringToKeysym(self, name):
        return self.KEYSYMS.get(name.decode(), 0)

    def XKeysymToKeycode(self, dpy, sym):
        return 0

    def XFlush(self, dpy):
        self.flushes += 1


class FakeXtst:
    def __init__(self):
        self.keys = []

    def XTestFakeKeyEvent(self, dpy, code, down, delay):
        self.keys.append((code, down))


class FakeConn:
    def __init__(self):
        self.lib, self.dpy = FakeXlib(), 1

    def _open(self):
        return self.dpy


class XTestKeymapTests(unittest.TestCase):
    """Keys are planned from the live keymap: an ``es`` layout puts ``@`` on AltGr+2."""

    def setUp(self):
        self.xt = XTestClient(FakeConn())
        self.xt.lib = FakeXtst()
        self.xt._keymap = {
            ord("a"): (38, ()), ord("A"): (38, ("Shift_L",)), ord("s"): (39, ()),
            ord("2"): (11, ()), ord("@"): (11, ("ISO_Level3_Shift",)), ord("!"): (10, ("Shift_L",)),
            ord(" "): (65, ()), ord("v"): (55, ()),
            0xFFE3: (37, ()), 0xFFE1: (50, ()), 0xFE03: (108, ()), 0xFF0D: (36, ()),
        }

    def test_send_combo_order(self):
        self.xt.send_combo("ctrl+shift+s")
        self.assertEqual(self.xt.lib.keys, [(37, 1), (50, 1), (39, 1), (39, 0), (50, 0), (37, 0)])

    def test_uppercase_in_combo_adds_shift_once(self):
        self.xt.send_combo("ctrl+A")
        self.assertEqual(self.xt.lib.keys, [(37, 1), (50, 1), (38, 1), (38, 0), (50, 0), (37, 0)])

    def test_type_ascii_uses_levels_of_the_live_keymap(self):
        self.xt.type_ascii("a@A !")
        self.assertEqual(self.xt.lib.keys, [
            (38, 1), (38, 0),
            (108, 1), (11, 1), (11, 0), (108, 0),
            (50, 1), (38, 1), (38, 0), (50, 0),
            (65, 1), (65, 0),
            (50, 1), (10, 1), (10, 0), (50, 0),
        ])

    def test_type_ascii_unmappable_sends_nothing(self):
        with self.assertRaises(ValueError):
            self.xt.type_ascii("a#")  # '#' missing from this keymap
        with self.assertRaises(ValueError):
            self.xt.type_ascii("ñ")
        self.assertEqual(self.xt.lib.keys, [])

    def test_unknown_keysym(self):
        with self.assertRaises(ValueError):
            self.xt.send_combo("ctrl+XF86NoSuchKey")
        self.assertEqual(self.xt.lib.keys, [])


class X11ClientNoDisplayTests(unittest.TestCase):
    def test_unavailable_without_display(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            ok, detail = X11Client().is_available()
        self.assertFalse(ok)
        self.assertTrue("DISPLAY" in detail or "libX11" in detail)

    @unittest.skipIf(sys.platform == "win32", "Linux-only: X11 client display handling")
    def test_actions_fail_cleanly_without_display(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            client = X11Client()
            self.assertEqual(client.focus_window("0x100").code, "focus_failed")
            self.assertEqual(client.move_window("0x100", "2").code, "move_failed")
            self.assertEqual(client.move_window("nope", "2").code, "window_not_found")
            self.assertEqual(client.focus_window("atspi::1.2:/x").code, "window_not_found")
            with self.assertRaises(X11Error):
                client.grab_region_png(0, 0, 10, 10)

    def test_toggle_maximize_fails_cleanly_without_display(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            client = X11Client()
            self.assertEqual(client.toggle_maximize("0x100").code, "maximize_failed")
            self.assertEqual(client.toggle_maximize("atspi::1.2:/x").code, "window_not_found")

    def _maximize_client(self, states, wm="Xfwm4", geometry=(0, 0, 949, 828, True)):
        client = X11Client()
        sent = []
        atoms = {"_NET_WM_STATE_MAXIMIZED_VERT": 301, "_NET_WM_STATE_MAXIMIZED_HORZ": 302}
        names = {v: k for k, v in atoms.items()}
        client.lib, client.dpy = mock.Mock(), 1
        for name, value in {
            "_geometry": lambda xid: geometry, "wm_name": lambda: wm,
            "_cardinals": lambda xid, prop: [atoms[s] for s in states],
            "atom": lambda name: atoms[name], "atom_name": lambda a: names.get(a, ""),
            "_send_client_message": lambda xid, msg, data: sent.append((xid, msg, data)),
        }.items():
            setattr(client, name, value)
        return client, sent

    def test_toggle_maximize_sends_ewmh_toggle_and_reports_direction(self):
        client, sent = self._maximize_client(states=[])
        res = client.toggle_maximize("0x1000002")
        self.assertTrue(res.ok, res)
        self.assertEqual(sent, [(0x1000002, "_NET_WM_STATE", [x11.NET_WM_STATE_TOGGLE, 301, 302, 2, 0])])
        self.assertTrue(res.data["maximized"])
        client, _ = self._maximize_client(states=["_NET_WM_STATE_MAXIMIZED_VERT", "_NET_WM_STATE_MAXIMIZED_HORZ"])
        self.assertFalse(client.toggle_maximize("0x1000002").data["maximized"])  # restore

    def test_toggle_maximize_needs_wm_and_live_window(self):
        client, sent = self._maximize_client(states=[], wm=None)
        self.assertEqual(client.toggle_maximize("0x10").code, "not_supported")
        client, sent = self._maximize_client(states=[], geometry=None)
        self.assertEqual(client.toggle_maximize("0x10").code, "window_not_found")
        self.assertEqual(sent, [])

    def test_driver_delegates_toggle_maximize(self):
        fake = FakeX11()
        fake.toggle_maximize = mock.Mock(return_value=ActionResult(True, "toggle_maximize"))
        drv = X11AtspiDriver(x11=fake, xtest=FakeXTest(), clipboard=FakeClipboard(), atspi=FakeAtspi(),
                             mpris=FakeMpris())
        self.assertTrue(drv.toggle_maximize("0x100").ok)
        fake.toggle_maximize.assert_called_once_with("0x100")

    def test_error_handler_kept_alive_at_module_level(self):
        lib = x11.load_xlib()
        if lib is None:
            self.skipTest("libX11 not installed")
        self.assertIsNotNone(x11._error_handler)
        self.assertEqual(x11._on_x_error(None, None), 0)  # non-fatal even on a NULL event

    def test_explicit_xauthority_is_restored(self):
        calls = []

        class Lib:
            def XOpenDisplay(self, name):
                calls.append((name, os.environ.get("XAUTHORITY")))
                return 0

        with mock.patch.dict(os.environ, {"XAUTHORITY": "/home/u/.Xauthority"}):
            self.assertEqual(x11.open_display(Lib(), ":1", "/tmp/bot.xauth"), 0)
            self.assertEqual(os.environ["XAUTHORITY"], "/home/u/.Xauthority")
        with mock.patch.dict(os.environ, {}, clear=True):
            x11.open_display(Lib(), None, "/tmp/bot.xauth")
            self.assertNotIn("XAUTHORITY", os.environ)
        self.assertEqual(calls, [(b":1", "/tmp/bot.xauth"), (None, "/tmp/bot.xauth")])


class ClipboardToolTests(unittest.TestCase):
    """With ``xclip`` installed it is used; nothing here runs a real process."""

    def setUp(self):
        self.cb = X11Clipboard(display=":1", which=lambda t: "/usr/bin/xclip" if t == "xclip" else None)
        self.runs = []

        def fake_run(args, input_text=None, capture=False):
            self.runs.append((args, input_text))
            return (0, "OLD") if capture else (0, "")

        self.cb._run = fake_run

    def test_save_serve_restore_with_xclip(self):
        self.assertEqual(self.cb.save(), "OLD")
        with self.cb.serve("¡Hola!") as serving:
            self.assertTrue(serving.ok)
        self.cb.restore("OLD")
        self.assertEqual(self.runs, [
            (["xclip", "-o", "-selection", "clipboard"], None),
            (["xclip", "-selection", "clipboard", "-i"], "¡Hola!"),
            (["xclip", "-selection", "clipboard", "-i"], "OLD"),
        ])

    def test_env_carries_display(self):
        self.assertEqual(X11Clipboard(display=":1")._env()["DISPLAY"], ":1")
        self.assertIsNone(X11Clipboard()._env())

    def test_restore_none_with_xsel_clears(self):
        cb = X11Clipboard(which=lambda t: "/usr/bin/xsel" if t == "xsel" else None)
        runs = []
        cb._run = lambda args, input_text=None, capture=False: runs.append(args) or (0, "")
        cb.restore(None)
        self.assertEqual(runs, [["xsel", "-cb"]])

    def test_without_tools_or_display_nothing_breaks(self):
        cb = X11Clipboard(which=lambda t: None)
        with mock.patch.object(input_x11, "load_xlib", return_value=None):
            self.assertIsNone(cb.save())
            with cb.serve("x") as serving:
                self.assertFalse(serving.ok)
            cb.restore("prev")
            cb.restore(None)


# ---------------------------------------------------------------------------
# Driver + engine end-to-end with fakes
# ---------------------------------------------------------------------------


class WindowTests(unittest.TestCase):
    def test_list_focus_move(self):
        windows = [win(0x100, "Mousepad", "Compose - Mousepad"), win(0x200, "Firefox", "Web", workspace="2")]
        driver, engine, fx, *_ = make_rig(windows=windows)
        listed = engine.list_windows()
        self.assertEqual([w.id for w in listed], ["0x100", "0x200"])
        self.assertEqual([w.focused for w in listed], [True, False])
        self.assertEqual(listed[0].to_dict()["rect"]["global_rect"], [100.0, 50.0, 400.0, 300.0])
        self.assertTrue(engine.focus_window("firefox").ok)
        self.assertEqual(fx.focused, ["0x200"])
        res = engine.move_window("Web", "3", follow=True)
        self.assertTrue(res.ok)
        self.assertEqual(fx.moved, [("0x200", "3", True)])
        self.assertEqual(engine.focus_window("nope").code, "window_not_found")

    def test_list_windows_falls_back_to_atspi_without_x11(self):
        driver, *_ = make_rig(x11_ok=False)
        self.assertEqual([w.app for w in driver.list_windows()], ["mousepad"])

    def test_media_passthrough(self):
        driver, *_ = make_rig()
        self.assertEqual(driver.media_status(), [])
        self.assertTrue(driver.media_control("play").ok)


class InspectTests(unittest.TestCase):
    def test_inspect_with_atspi_maps_rects_and_tags_window(self):
        driver, engine, *_ = make_rig()
        snap = engine.inspect()
        self.assertEqual(snap.mode, "ax")
        self.assertEqual([e.label for e in snap.elements], ["OK", ""])
        self.assertEqual(snap.elements[0].rect.global_rect, (110.0, 70.0, 80.0, 30.0))
        self.assertEqual(snap.elements[0].rect.monitor, "VNC-0")
        self.assertTrue(all(e.attributes["window_id"] == "0x100" for e in snap.elements))

    def test_inspect_without_atspi_falls_back_to_visual(self):
        driver, engine, fx, *_ = make_rig(atspi_ok=False)
        snap = engine.inspect("Mousepad")
        self.assertEqual(snap.mode, "vision")
        self.assertTrue(snap.note.startswith(VISUAL_FALLBACK_NOTE))
        self.assertIn("origin=100,50; size=400x300", snap.note)
        self.assertEqual(fx.grabs, [(100, 50, 400, 300)])
        self.assertEqual(png_size(base64.b64decode(snap.image_b64)), (400, 300))

    def test_inspect_without_x11_and_without_window(self):
        driver, *_ = make_rig(x11_ok=False)
        snap = driver.inspect()
        self.assertEqual(snap.elements, [])
        self.assertIn("X11 unavailable", snap.note)

    def test_no_focused_window(self):
        driver, *_ = make_rig(active=None)
        self.assertEqual(driver.inspect().note, "no focused window")


class CaptureTests(unittest.TestCase):
    def test_window_capture(self):
        driver, engine, fx, *_ = make_rig()
        snap = engine.capture_visual("Mousepad", annotate_som=False)
        self.assertEqual(snap.mode, "vision")
        self.assertEqual((snap.width, snap.height), (400, 300))
        self.assertEqual(snap.image_mime, "image/png")
        self.assertEqual(
            snap.note, "origin=100,50; size=400x300; 1 PNG px = 1 logical px; global = origin + pixel"
        )
        self.assertEqual(png_size(base64.b64decode(snap.image_b64)), (400, 300))
        self.assertEqual(fx.focused, [])  # never steals focus

    @unittest.skipIf(Image is None, "Pillow not installed")
    def test_window_capture_with_som(self):
        driver, engine, fx, *_ = make_rig()
        snap = engine.capture_visual("Mousepad")
        self.assertEqual(snap.mode, "som")
        self.assertEqual(len(snap.elements), 2)

    def test_som_without_pillow_degrades_to_plain_png(self):
        driver, engine, *_ = make_rig()
        with mock.patch.object(som, "Image", None):
            snap = engine.capture_visual("Mousepad")
        self.assertEqual(png_size(base64.b64decode(snap.image_b64)), (400, 300))

    def test_full_screen_capture(self):
        driver, engine, fx, *_ = make_rig()
        snap = driver.capture_visual(None)
        self.assertEqual(fx.grabs, [(0, 0, 1440, 900)])
        self.assertIn("origin=0,0; size=1440x900", snap.note)

    def test_partially_offscreen_window_is_clipped(self):
        driver, engine, fx, *_ = make_rig(windows=[win(0x100, "Mousepad", "t", rect=(1300, 800, 400, 300))])
        snap = driver.capture_visual(driver.list_windows()[0], annotate_som=False)
        self.assertEqual(fx.grabs, [(1300, 800, 140, 100)])
        self.assertIn("origin=1300,800; size=140x100", snap.note)

    def test_occluded_window_is_not_captured(self):
        windows = [win(0x100, "Mousepad", "notes"), win(0x200, "Firefox", "web", rect=(90, 40, 420, 320))]
        driver, engine, fx, *_ = make_rig(windows=windows, active="0x200")
        snap = engine.capture_visual("Mousepad")
        self.assertIsNone(snap.image_b64)
        self.assertTrue(snap.note.startswith("window_occluded: covered by 'Firefox' ('web')"))
        self.assertEqual(fx.grabs, [])

    def test_other_workspace_is_rejected_without_switching(self):
        windows = [win(0x100, "Mousepad", "notes"), win(0x200, "Firefox", "web", workspace="2", on_screen=False)]
        driver, engine, fx, *_ = make_rig(windows=windows)
        snap = engine.capture_visual("Firefox")
        self.assertIsNone(snap.image_b64)
        self.assertIn("workspace '2', which is not visible", snap.note)
        self.assertEqual((fx.grabs, fx.focused), ([], []))

    def test_minimized_window_is_rejected(self):
        driver, engine, fx, *_ = make_rig(windows=[win(0x100, "Mousepad", "notes", on_screen=False)])
        snap = engine.capture_visual("Mousepad")
        self.assertIn("minimized", snap.note)
        self.assertEqual(fx.grabs, [])

    def test_sticky_window_is_captured(self):
        driver, engine, fx, *_ = make_rig(windows=[win(0x100, "Conky", "conky", workspace="all")], current="3")
        self.assertIsNotNone(engine.capture_visual("Conky", annotate_som=False).image_b64)

    def test_vanished_window_and_no_x11(self):
        driver, engine, fx, *_ = make_rig()
        snap = driver.capture_visual(win(0x999, "Gone", "gone"))
        self.assertIn("no longer exists", snap.note)
        driver, *_ = make_rig(x11_ok=False)
        self.assertIn("X11 unavailable", driver.capture_visual(None).note)

    def test_grab_failure_is_a_note(self):
        driver, engine, fx, *_ = make_rig()
        fx.grab_region_png = mock.Mock(side_effect=X11Error("XGetImage failed"))
        snap = driver.capture_visual(None)
        self.assertIsNone(snap.image_b64)
        self.assertIn("XGetImage failed", snap.note)


class PressAndFillTests(unittest.TestCase):
    def test_press_uses_atspi_action(self):
        driver, engine, fx, ft, fc, fa = make_rig()
        engine.inspect()
        res = engine.press(0)
        self.assertTrue(res.ok)
        self.assertEqual(res.path, "atspi_action")
        self.assertIn((BUTTON, A + "Action", "DoAction"), fa.calls)
        self.assertEqual(ft.events, [])

    def test_fill_background_editable_text(self):
        driver, engine, fx, ft, fc, fa = make_rig()
        engine.inspect()
        res = engine.fill(1, "¡Hola ñandú!")
        self.assertTrue(res.ok)
        self.assertEqual((res.path, res.delivery_mode, res.readback), ("atspi_editable_text", "background", "¡Hola ñandú!"))
        self.assertEqual((ft.events, fc.log, fx.focused), ([], [], []))

    def test_fill_background_rejected_when_widget_needs_keys(self):
        driver, engine, fx, ft, fc, fa = make_rig(editable=False)
        engine.inspect()
        res = engine.fill(1, "hola")
        self.assertEqual(res.code, "foreground_required")
        self.assertEqual((ft.events, fc.log), ([], []))

    def test_fill_foreground_unicode_paste_restores_clipboard(self):
        driver, engine, fx, ft, fc, fa = make_rig(editable=False)
        engine.inspect()
        res = engine.fill(1, "¡Hola ñandú!", delivery_mode="foreground")
        self.assertTrue(res.ok, res.message)
        self.assertEqual((res.path, res.verified, res.readback), ("xtest_paste", True, "¡Hola ñandú!"))
        self.assertEqual(ft.events, [("combo", "ctrl+a"), ("combo", "BackSpace"), ("combo", "ctrl+v")])
        self.assertEqual(fc.log, [("save", "PREV"), ("serve", "¡Hola ñandú!"), ("restore", "PREV")])
        self.assertEqual(fc.content, "PREV")
        self.assertEqual(fx.focused, ["0x100"])

    def test_fill_foreground_ascii_types_without_touching_clipboard(self):
        driver, engine, fx, ft, fc, fa = make_rig(editable=False)
        engine.inspect()
        res = engine.fill(1, "hello world", delivery_mode="foreground", submit=True)
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.path, "xtest")
        self.assertEqual(ft.events, [("combo", "ctrl+a"), ("combo", "BackSpace"), ("type", "hello world"),
                                     ("combo", "Return")])
        self.assertEqual(fc.log, [])

    def test_fill_ascii_missing_from_keymap_falls_back_to_paste(self):
        driver, engine, fx, ft, fc, fa = make_rig(editable=False, ascii_fails=True)
        engine.inspect()
        res = engine.fill(1, "a#b", delivery_mode="foreground")
        self.assertTrue(res.ok)
        self.assertEqual(res.path, "xtest_paste")
        self.assertEqual(fc.content, "PREV")

    def test_fill_focus_failure_sends_zero_keys(self):
        driver, engine, fx, ft, fc, fa = make_rig(editable=False, focused=False)
        engine.inspect()
        res = engine.fill(1, "¡Hola!", delivery_mode="foreground")
        self.assertEqual(res.code, "focus_failed")
        self.assertEqual((ft.events, fc.log), ([], []))

    def test_fill_focus_failure_when_active_window_is_another_process(self):
        driver, engine, fx, ft, fc, fa = make_rig(editable=False, atspi_pid=999)
        engine.inspect()
        res = engine.fill(1, "hola", delivery_mode="foreground")
        self.assertEqual(res.code, "focus_failed")
        self.assertEqual(ft.events, [])

    def test_fill_clipboard_unavailable(self):
        driver, engine, fx, ft, fc, fa = make_rig(editable=False, serve_ok=False)
        engine.inspect()
        res = engine.fill(1, "¡Hola!", delivery_mode="foreground")
        self.assertEqual(res.code, "paste_failed")
        self.assertNotIn(("combo", "ctrl+v"), ft.events)
        self.assertEqual(fc.content, "PREV")

    def test_fill_background_with_submit_needs_foreground(self):
        driver, engine, fx, ft, fc, fa = make_rig()
        engine.inspect()
        res = engine.fill(1, "query", submit=True, confirmed=True)
        self.assertEqual(res.code, "foreground_required")
        self.assertTrue(res.verified)
        res = engine.fill(1, "query", submit=True, confirmed=True, delivery_mode="foreground")
        self.assertTrue(res.ok)
        self.assertEqual(ft.events, [("combo", "Return")])


class RawInputTests(unittest.TestCase):
    def test_background_is_rejected_everywhere(self):
        driver, engine, fx, ft, fc, fa = make_rig()
        self.assertEqual(engine.click_xy(10, 10).code, "foreground_required")
        self.assertEqual(engine.scroll("down").code, "foreground_required")
        self.assertEqual(engine.keys("ctrl+s").code, "foreground_required")
        self.assertEqual(engine.type_text("hola").code, "foreground_required")
        # the driver enforces it too, not only the engine
        self.assertEqual(driver.click_xy(1, 1, delivery_mode="background").code, "foreground_required")
        self.assertEqual(driver.scroll("up", delivery_mode="background").code, "foreground_required")
        self.assertEqual(ft.events, [])

    def test_click_and_scroll(self):
        driver, engine, fx, ft, *_ = make_rig()
        self.assertTrue(engine.click_xy(120.4, 75, button="right", click_count=2, delivery_mode="foreground").ok)
        self.assertTrue(engine.scroll("down", 5, x=200, y=100, delivery_mode="foreground").ok)
        self.assertTrue(engine.scroll("left", 1, delivery_mode="foreground").ok)
        self.assertEqual(ft.events, [
            ("move", 120.4, 75), ("click", "right", 2),
            ("move", 200, 100), ("scroll", "down", 5), ("scroll", "left", 1),
        ])
        self.assertEqual(engine.click_xy(1, 1, button="side", delivery_mode="foreground").code, "invalid_button")
        self.assertEqual(engine.scroll("sideways", delivery_mode="foreground").code, "invalid_direction")

    def test_xtest_failure_is_reported(self):
        driver, engine, fx, ft, *_ = make_rig()
        ft.move_pointer = mock.Mock(side_effect=X11Error("cannot open X display"))
        self.assertEqual(engine.click_xy(1, 1, delivery_mode="foreground").code, "xtest_unavailable")

    def test_keys(self):
        driver, engine, fx, ft, *_ = make_rig()
        res = engine.keys("ctrl+shift+t", delivery_mode="foreground")
        self.assertTrue(res.ok)
        self.assertEqual((res.path, ft.events), ("xtest", [("combo", "ctrl+shift+t")]))
        self.assertEqual(engine.keys("ctrl+", delivery_mode="foreground").code, "invalid_combo")

    def test_a_paste_key_waits_for_the_pending_clipboard_restore(self):
        driver, engine, fx, ft, fc, fa = make_rig()
        engine.keys("ctrl+a", delivery_mode="foreground")
        self.assertEqual(fc.log, [])
        for combo in ("ctrl+v", "ctrl+shift+V", "shift+Insert"):
            engine.keys(combo, delivery_mode="foreground")
        self.assertEqual(fc.log, [("finish",)] * 3)

    def test_type_text_ascii_and_unicode(self):
        driver, engine, fx, ft, fc, fa = make_rig()
        res = engine.type_text("Hello!", delivery_mode="foreground")
        self.assertEqual((res.ok, res.path), (True, "xtest"))
        res = engine.type_text("¡Hola ñandú!\nadiós", delivery_mode="foreground")
        self.assertEqual((res.ok, res.path), (True, "xtest_paste"))
        self.assertEqual(ft.events, [("type", "Hello!"), ("combo", "ctrl+v")])
        self.assertEqual(fc.log, [("save", "PREV"), ("serve", "¡Hola ñandú!\nadiós"), ("restore", "PREV")])
        self.assertEqual(fc.content, "PREV")
        self.assertTrue(engine.type_text("", delivery_mode="foreground").ok)

    def test_type_text_clipboard_failure(self):
        driver, engine, fx, ft, fc, fa = make_rig(serve_ok=False)
        res = engine.type_text("ñ", delivery_mode="foreground")
        self.assertEqual(res.code, "type_failed")
        self.assertEqual(ft.events, [])
        self.assertEqual(fc.content, "PREV")


class DoctorTests(unittest.TestCase):
    def _names(self, checks):
        return {c.name: c for c in checks}

    def test_passes_with_x11_and_xtest_even_if_atspi_warns(self):
        driver, *_ = make_rig(atspi_ok=False)
        with mock.patch.dict(os.environ, {"NO_AT_BRIDGE": "1"}):
            checks = driver.doctor()
        by = self._names(checks)
        self.assertEqual(
            list(by), ["x11_display", "xtest_extension", "ewmh_wm", "atspi_bus", "accessibility_env", "pillow"]
        )
        self.assertTrue(by["x11_display"].ok and by["x11_display"].required)
        self.assertTrue(by["xtest_extension"].ok and by["xtest_extension"].required)
        self.assertIn("Xfwm4", by["ewmh_wm"].detail)
        self.assertFalse(by["atspi_bus"].ok or by["atspi_bus"].required)
        self.assertIn("visual fallback", by["atspi_bus"].detail)
        self.assertIn("NO_AT_BRIDGE=1", by["accessibility_env"].detail)
        self.assertTrue(format_doctor(checks).splitlines()[-1].startswith("All required checks passed."))

    def test_fails_when_x11_or_xtest_fails(self):
        for kwargs, name in (({"x11_ok": False}, "x11_display"), ({"xtest_ok": False}, "xtest_extension")):
            with self.subTest(name=name):
                driver, *_ = make_rig(**kwargs)
                by = self._names(driver.doctor())
                self.assertFalse(by[name].ok)
                self.assertTrue(by[name].required)
                self.assertIn("required check(s) failed", format_doctor(list(by.values())))

    def test_crashing_check_is_reported_not_raised(self):
        fx = FakeX11()
        fx.wm_name = mock.Mock(side_effect=RuntimeError("boom"))
        checks = run_doctor(fx, FakeXTest(), FakeAtspi())
        wm = next(c for c in checks if c.name == "ewmh_wm")
        self.assertFalse(wm.ok or wm.required)
        self.assertIn("boom", wm.detail)


class MakeDriverTests(unittest.TestCase):
    def test_aliases_instantiate_x11_driver_lazily(self):
        for alias in ("x11", "xfce", "cinnamon", "mate", "i3", "openbox", "x11_atspi"):
            with self.subTest(alias=alias):
                driver = make_driver(alias)
                self.assertIsInstance(driver, X11AtspiDriver)
                self.assertEqual(driver.name, "x11_atspi")
                self.assertEqual(driver.x11.dpy, 0)  # constructing never connects to X

    @unittest.skipIf(sys.platform == "win32", "Linux-only: X11 bot desktop autodetection")
    def test_autodetect_bot_desktop(self):
        driver = make_driver(env={"XDG_SESSION_TYPE": "x11", "DISPLAY": ":1"})
        self.assertIsInstance(driver, X11AtspiDriver)


if __name__ == "__main__":
    unittest.main()
