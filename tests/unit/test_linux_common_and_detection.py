"""linux_common (PNG, uinput abs pointer + keyboard) and driver autodetection. No real device is touched."""

from __future__ import annotations

import io
import struct
import sys
import unittest
import zlib
from unittest import mock

from kessel.cli.stdio_server import load_driver
from kessel.drivers import (
    DRIVER_ALIASES,
    KNOWN_DRIVERS,
    detect_driver_name,
    make_driver,
    resolve_driver_name,
)
from kessel.drivers.linux_common import som, uinput
from kessel.drivers.linux_common.atspi import default_map_atspi_rect, parse_atspi_id
from kessel.drivers.linux_common.som import encode_rgb_png, png_size
from kessel.drivers.linux_common.uinput import (
    ABS_MAX,
    EV_ABS,
    EV_KEY,
    INPUT_PROP_DIRECT,
    UI_ABS_SETUP,
    UI_DEV_CREATE,
    UI_DEV_DESTROY,
    UI_SET_ABSBIT,
    UI_SET_PROPBIT,
    UinputAbsPointer,
    UinputKeyboard,
    pack_uinput_abs_setup,
    parse_uinput_combo,
)
from kessel.core.types import Rect, Window

try:
    from PIL import Image
except ImportError:
    Image = None

RGB_2X2 = bytes([255, 0, 0, 0, 255, 0, 0, 0, 255, 10, 20, 30])


class FakeUinput:
    """Patches ``os``/``fcntl``/``time`` in the uinput module and records ioctls and written events."""

    def __init__(self, fail_on=None):
        self.ioctls: list[tuple[int, object]] = []
        self.events: list[tuple[int, int, int]] = []
        self.closed: list[int] = []
        self.fail_on = fail_on
        self.patches = [
            mock.patch.object(uinput.os, "open", return_value=11),
            mock.patch.object(uinput.os, "write", side_effect=self._write),
            mock.patch.object(uinput.os, "close", side_effect=self.closed.append),
            mock.patch.object(uinput.fcntl, "ioctl", side_effect=self._ioctl),
            mock.patch.object(uinput.time, "sleep"),
        ]

    def _ioctl(self, fd, req, arg=None):
        if req == self.fail_on:
            raise OSError("boom")
        self.ioctls.append((req, arg))

    def _write(self, fd, data):
        _, _, ev_type, code, value = struct.unpack("llHHi", data)
        self.events.append((ev_type, code, value))

    def __enter__(self):
        for p in self.patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in reversed(self.patches):
            p.stop()

    @property
    def requests(self):
        return [r for r, _ in self.ioctls]


class EncodeRgbPngTests(unittest.TestCase):
    def test_stdlib_fallback_is_a_valid_png(self):
        with mock.patch.object(som, "Image", None):
            png = encode_rgb_png(2, 2, RGB_2X2)
        self.assertTrue(png.startswith(som.PNG_MAGIC))
        self.assertEqual(png_size(png), (2, 2))

    @unittest.skipIf(Image is None, "Pillow not installed")
    def test_stdlib_fallback_decodes_to_exact_pixels(self):
        with mock.patch.object(som, "Image", None):
            png = encode_rgb_png(2, 2, RGB_2X2)
        with Image.open(io.BytesIO(png)) as img:
            self.assertEqual(img.mode, "RGB")
            self.assertEqual(img.tobytes(), RGB_2X2)

    def test_rows_are_left_unfiltered(self):
        """Pillow's adaptive filtering took 45 of the 60 ms of a screen capture; filter 0 is 3 times faster."""
        rgb = bytes(x for _ in range(8) for x in range(192))  # a gradient: Pillow would filter it
        png = encode_rgb_png(64, 8, rgb)
        at = png.index(b"IDAT")
        raw = zlib.decompress(png[at + 4:at + 4 + int.from_bytes(png[at - 4:at], "big")])
        self.assertEqual(raw, b"".join(b"\x00" + rgb[y * 192:(y + 1) * 192] for y in range(8)))

    def test_rejects_wrong_buffer_or_size(self):
        with self.assertRaises(ValueError):
            encode_rgb_png(2, 2, b"\x00" * 5)
        with self.assertRaises(ValueError):
            encode_rgb_png(0, 2, b"")


@unittest.skipIf(sys.platform == "win32", "Linux-only: /dev/uinput virtual pointer")
class UinputAbsPointerTests(unittest.TestCase):
    def test_abs_setup_struct(self):
        data = pack_uinput_abs_setup(1)
        self.assertEqual(len(data), 28)
        self.assertEqual(struct.unpack("<HHiiiiii", data), (1, 0, 0, 0, ABS_MAX, 0, 0, 0))
        self.assertEqual((UI_SET_ABSBIT, UI_SET_PROPBIT, UI_ABS_SETUP), (0x40045567, 0x4004556E, 0x401C5504))

    def test_setup_ioctls_and_teardown(self):
        with FakeUinput() as fake:
            with UinputAbsPointer() as ptr:
                self.assertIs(ptr.fd, 11)
            self.assertIn((UI_SET_PROPBIT, INPUT_PROP_DIRECT), fake.ioctls)
            self.assertEqual(fake.requests.count(UI_SET_ABSBIT), 2)
            self.assertEqual(fake.requests.count(UI_ABS_SETUP), 2)
            self.assertLess(fake.requests.index(UI_ABS_SETUP), fake.requests.index(UI_DEV_CREATE))
            self.assertEqual(fake.requests[-1], UI_DEV_DESTROY)
            self.assertEqual(fake.closed, [11])

    def test_move_abs_scaling(self):
        cases = [
            ((0, 0, 1920, 1080), (0, 0)),
            ((1920, 1080, 1920, 1080), (ABS_MAX, ABS_MAX)),
            ((960, 540, 1920, 1080), (round(ABS_MAX / 2), round(ABS_MAX / 2))),
            ((-50, 5000, 1920, 1080), (0, ABS_MAX)),  # clamped
        ]
        for (x, y, w, h), want in cases:
            with self.subTest(x=x, y=y), FakeUinput() as fake, UinputAbsPointer() as ptr:
                ptr.move_abs(x, y, w, h)
                axes = [(c, v) for t, c, v in fake.events if t == EV_ABS]
                self.assertEqual(axes, [(0, want[0]), (1, want[1])])

    def test_move_abs_negative_origin(self):
        with FakeUinput() as fake, UinputAbsPointer() as ptr:
            ptr.move_abs(0, 0, 3840, 1080, origin_x=-1920.0, origin_y=0.0)
            axes = {c: v for t, c, v in fake.events if t == EV_ABS}
        self.assertEqual(axes, {0: round(ABS_MAX / 2), 1: 0})

    def test_move_abs_rejects_empty_desktop(self):
        with FakeUinput(), UinputAbsPointer() as ptr, self.assertRaises(ValueError):
            ptr.move_abs(1, 1, 0, 1080)

    def test_teardown_when_setup_fails(self):
        with FakeUinput(fail_on=UI_ABS_SETUP) as fake:
            with self.assertRaises(OSError):
                with UinputAbsPointer():
                    self.fail("must not enter")
            self.assertEqual(fake.closed, [11])
            self.assertNotIn(UI_DEV_DESTROY, fake.requests)  # never created

    def test_teardown_when_body_raises(self):
        with FakeUinput() as fake:
            with self.assertRaises(RuntimeError):
                with UinputAbsPointer():
                    raise RuntimeError("body")
            self.assertEqual(fake.requests[-1], UI_DEV_DESTROY)
            self.assertEqual(fake.closed, [11])


@unittest.skipIf(sys.platform == "win32", "Linux-only: /dev/uinput virtual keyboard")
class UinputKeyboardTests(unittest.TestCase):
    def test_parse_valid_combos(self):
        self.assertEqual(parse_uinput_combo("ctrl+shift+s"), ([29, 42], 31))
        self.assertEqual(parse_uinput_combo("Return"), ([], 28))
        self.assertEqual(parse_uinput_combo("super+F5"), ([125], 63))
        self.assertEqual(parse_uinput_combo("ctrl+,"), ([29], 51))

    def test_parse_rejects_bad_combos(self):
        for combo in ("", "  ", "ctrl+", "ctrl+ctrl+a", "ctrl+control+a", "hyper+a", "ctrl+shift", "ctrl+nokey", "ctrl+?"):
            with self.subTest(combo=combo), self.assertRaises(ValueError):
                parse_uinput_combo(combo)

    def test_send_combo_presses_and_releases_in_order(self):
        with FakeUinput() as fake, UinputKeyboard() as kb:
            kb.send_combo("ctrl+shift+s")
        keys = [(c, v) for t, c, v in fake.events if t == EV_KEY]
        self.assertEqual(keys, [(29, 1), (42, 1), (31, 1), (31, 0), (42, 0), (29, 0)])

    def test_type_ascii_uses_shift_for_uppercase_and_symbols(self):
        with FakeUinput() as fake, UinputKeyboard() as kb:
            kb.type_ascii("aB!")
        keys = [(c, v) for t, c, v in fake.events if t == EV_KEY]
        self.assertEqual(
            keys,
            [(30, 1), (30, 0), (42, 1), (48, 1), (48, 0), (42, 0), (42, 1), (2, 1), (2, 0), (42, 0)],
        )

    def test_type_ascii_rejects_non_ascii_before_sending_anything(self):
        with FakeUinput() as fake, UinputKeyboard() as kb:
            with self.assertRaises(ValueError):
                kb.type_ascii("ok ñ")
            self.assertEqual(fake.events, [])
            self.assertEqual(fake.closed, [])  # still open: the caller's ``with`` closes it
        self.assertEqual(fake.closed, [11])

    def test_keyboard_declares_all_keys_it_may_press(self):
        with FakeUinput() as fake, UinputKeyboard():
            keybits = {a for r, a in fake.ioctls if r == uinput.UI_SET_KEYBIT}
        self.assertTrue({29, 42, 56, 125, 28, 57, 30}.issubset(keybits))


class DetectDriverTests(unittest.TestCase):
    @unittest.skipIf(sys.platform == "win32", "Linux-only: X11/Wayland/desktop env detection matrix")
    def test_matrix(self):
        cases = {
            "kessel_driver alias": ({"KESSEL_DRIVER": "XFCE", "XDG_SESSION_TYPE": "wayland"}, "x11_atspi"),
            "kessel_driver canonical": ({"KESSEL_DRIVER": "gnome_wayland"}, "gnome_wayland"),
            "kessel_driver wins over hyprland": (
                {"KESSEL_DRIVER": "kde", "HYPRLAND_INSTANCE_SIGNATURE": "abc"}, "kde_wayland"),
            "bot desktop": (
                {"XDG_SESSION_TYPE": "x11", "DISPLAY": ":1", "XDG_CURRENT_DESKTOP": "XFCE"}, "x11_atspi"),
            "x11 type beats hyprland var": (
                {"XDG_SESSION_TYPE": "X11", "HYPRLAND_INSTANCE_SIGNATURE": "abc"}, "x11_atspi"),
            "hyprland wayland+display": (
                {"HYPRLAND_INSTANCE_SIGNATURE": "abc", "WAYLAND_DISPLAY": "wayland-1", "DISPLAY": ":0",
                 "XDG_SESSION_TYPE": "wayland"}, "hyprland_atspi"),
            "mint xfce": ({"DISPLAY": ":0", "XDG_CURRENT_DESKTOP": "XFCE", "XDG_SESSION_TYPE": "x11"}, "x11_atspi"),
            "mint cinnamon": ({"DISPLAY": ":0", "XDG_CURRENT_DESKTOP": "X-Cinnamon"}, "x11_atspi"),
            "kde plasma wayland": (
                {"WAYLAND_DISPLAY": "wayland-0", "XDG_CURRENT_DESKTOP": "KDE", "DISPLAY": ":0"}, "kde_wayland"),
            "plasma session token": (
                {"XDG_SESSION_TYPE": "wayland", "DESKTOP_SESSION": "plasmawayland:plasma"}, "kde_wayland"),
            "ubuntu gnome wayland": (
                {"WAYLAND_DISPLAY": "wayland-0", "XDG_CURRENT_DESKTOP": "ubuntu:GNOME", "DISPLAY": ":0"},
                "gnome_wayland"),
            "pop": ({"XDG_SESSION_TYPE": "wayland", "XDG_CURRENT_DESKTOP": "pop:GNOME"}, "gnome_wayland"),
            "hyprland by desktop token": (
                {"WAYLAND_DISPLAY": "wayland-1", "XDG_CURRENT_DESKTOP": "Hyprland"}, "hyprland_atspi"),
            "wayland unknown desktop with display": (
                {"WAYLAND_DISPLAY": "wayland-1", "XDG_CURRENT_DESKTOP": "weston", "DISPLAY": ":0"}, "x11_atspi"),
            "wayland unknown desktop without display": ({"WAYLAND_DISPLAY": "wayland-1"}, "hyprland_atspi"),
            "x11 pure": ({"DISPLAY": ":0"}, "x11_atspi"),
            "empty env": ({}, "x11_atspi"),
            "empty kessel_driver ignored": ({"KESSEL_DRIVER": "", "DISPLAY": ":0"}, "x11_atspi"),
        }
        for label, (env, want) in cases.items():
            with self.subTest(label):
                self.assertEqual(detect_driver_name(env), want)

    def test_invalid_kessel_driver(self):
        with self.assertRaises(ValueError):
            detect_driver_name({"KESSEL_DRIVER": "not-a-driver"})

    def test_defaults_to_os_environ(self):
        with mock.patch.dict("os.environ", {"KESSEL_DRIVER": "mutter"}, clear=True):
            self.assertEqual(detect_driver_name(), "gnome_wayland")

    def test_resolve(self):
        self.assertEqual(resolve_driver_name(" Hyprland "), "hyprland_atspi")
        self.assertEqual(resolve_driver_name("KWIN"), "kde_wayland")
        self.assertEqual(resolve_driver_name("x11_atspi"), "x11_atspi")
        self.assertIsNone(resolve_driver_name("nope"))
        self.assertIsNone(resolve_driver_name(""))
        self.assertTrue(set(DRIVER_ALIASES.values()) <= set(KNOWN_DRIVERS))


class MakeAndLoadDriverTests(unittest.TestCase):
    def test_make_driver_hyprland_alias(self):
        driver = make_driver("hyprland")
        self.assertEqual(driver.name, "hyprland_atspi")

    def test_make_driver_missing_module_is_a_clear_import_error(self):
        with mock.patch.dict("kessel.drivers._DRIVER_CLASSES", {"x11_atspi": ("kessel.drivers.nonexistent_x", "X")}):
            with self.assertRaises(ImportError) as cm:
                make_driver("x11")
        self.assertIn("kessel.drivers.nonexistent_x", str(cm.exception))

    def test_make_driver_unknown_name(self):
        with self.assertRaises(ValueError):
            make_driver("not-a-driver")

    @unittest.skipIf(sys.platform == "win32", "Linux-only: Hyprland session autodetection")
    def test_make_driver_autodetect(self):
        driver = make_driver(env={"HYPRLAND_INSTANCE_SIGNATURE": "abc", "WAYLAND_DISPLAY": "w"})
        self.assertEqual(driver.name, "hyprland_atspi")

    def test_load_driver_short_alias(self):
        self.assertEqual(load_driver("hyprland").name, "hyprland_atspi")

    def test_load_driver_module_factory(self):
        driver = load_driver("tests.unit.stdio_mock:make_driver")
        self.assertTrue(hasattr(driver, "name"))

    def test_load_driver_empty_autodetects(self):
        with mock.patch("kessel.drivers.make_driver", return_value="sentinel") as mk:
            self.assertEqual(load_driver(None), "sentinel")
            self.assertEqual(load_driver(""), "sentinel")
        self.assertEqual(mk.call_count, 2)


class AtspiHelpersTests(unittest.TestCase):
    def test_parse_atspi_id(self):
        self.assertEqual(
            parse_atspi_id("atspi::1.23:/org/a11y/atspi/accessible/5"), (":1.23", "/org/a11y/atspi/accessible/5")
        )
        for bad in ("0xabc", "atspi:", "atspi:nobus", "atspi::1.2:", ""):
            with self.subTest(bad=bad):
                self.assertIsNone(parse_atspi_id(bad))

    def test_default_map_rect_with_and_without_window_rect(self):
        win = Window("w", 1, "app", "t", rect=Rect(100, 50, 800, 600, "M", (100, 50, 800, 600)))
        rect = default_map_atspi_rect([10, 20, 30, 40], [0, 0, 800, 600], win)
        self.assertEqual(rect.global_rect, (110, 70, 30, 40))
        self.assertEqual(rect.monitor, "M")
        scaled = default_map_atspi_rect([10, 20, 30, 40], [0, 0, 1600, 1200], win)  # window is 2x in AT-SPI
        self.assertEqual(scaled.global_rect, (105, 60, 15, 20))
        bare = default_map_atspi_rect([10, 20, 30, 40], [0, 0, 800, 600])
        self.assertIsNone(bare.global_rect)
        self.assertEqual((bare.x, bare.y, bare.w, bare.h), (10, 20, 30, 40))
        self.assertIsNone(default_map_atspi_rect([1, 2, 0, 5], None, win))
        self.assertIsNone(default_map_atspi_rect(None, None, win))

    def test_inspect_window_mapped_handles_registry_error_in_find_window(self):
        from kessel.drivers.linux_common.atspi import AtspiClient

        client = AtspiClient()
        win = Window("0x1", 42, "Xfce4-terminal", "KesselQA")
        with mock.patch.object(client, "_connect"), \
             mock.patch.object(client, "find_window", side_effect=RuntimeError("NameHasNoOwner")):
            snap = client.inspect_window_mapped(win)
        self.assertEqual(snap.elements, [])
        self.assertIn("AT-SPI bus unreachable", snap.note)
        self.assertIn("NameHasNoOwner", snap.note)


if __name__ == "__main__":
    unittest.main()
