"""T23: ``zwp_virtual_keyboard_v1`` client (real layout, real keycodes) and its ``wtype`` fallback."""

from __future__ import annotations

import os
import socket
import struct
import tempfile
import threading
import unittest
from unittest import mock

from kessel.drivers.hyprland_atspi import input_wl
from kessel.drivers.hyprland_atspi.driver import HyprlandAtspiDriver
from kessel.drivers.hyprland_atspi.hyprland import HyprlandClient, HyprlandError
from kessel.drivers.linux_common import wl_keyboard as wk
from kessel.drivers.linux_common.wlr_pointer import WL_DISPLAY_ID, wl_msg, wl_string

ES = {"layout": "es", "options": "shift:both_capslock_cancel", "group": 0}
SHIFT, CTRL = 1, 4
try:
    wk.Layout("es")
    HAVE_XKB = True
except wk.KeyboardUnavailable:
    HAVE_XKB = False


class Compositor:
    """Listening Wayland socket that records keymaps (text) and strokes ``(keycode, modifiers)``."""

    def __init__(self, *, expose=True) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "wl")
        self.expose, self.keymaps, self.strokes, self.states = expose, [], [], []
        self.connections, self.drop_after_keys = 0, None
        self.server = socket.socket(socket.AF_UNIX)
        self.server.bind(self.path)
        self.server.listen()
        self.conn, self.conns = None, []
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            self.connections += 1
            self.conn = conn
            self.conns.append(conn)
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def close(self):
        self.server.close()
        for conn in self.conns:
            conn.close()
        self.dir.cleanup()

    def _serve(self, conn):
        buf, fds, ids, mods, keys = b"", [], {}, 0, 0
        while True:
            try:
                data, got, _, _ = socket.recv_fds(conn, 65536, 4)
            except OSError:
                return
            if not data:
                return
            buf, fds = buf + data, fds + got
            while len(buf) >= 8:
                oid, word = struct.unpack_from("<II", buf)
                op, size = word & 0xFFFF, word >> 16
                if len(buf) < size:
                    break
                body, buf = buf[8:size], buf[size:]
                if oid == WL_DISPLAY_ID and op == 1:
                    reg = struct.unpack("<I", body)[0]
                    ids[reg] = "registry"
                    globals_ = ["wl_seat"] + ([wk.VK_INTERFACE] if self.expose else [])
                    for name, iface in enumerate(globals_, 1):
                        conn.sendall(wl_msg(reg, 0, struct.pack("<I", name) + wl_string(iface) + struct.pack("<I", 1)))
                elif oid == WL_DISPLAY_ID:
                    conn.sendall(wl_msg(struct.unpack("<I", body)[0], 0, struct.pack("<I", 0)))
                elif ids.get(oid) == "registry":
                    ids[struct.unpack("<I", body[-4:])[0]] = "seat" if b"wl_seat" in body else "manager"
                elif ids.get(oid) == "manager":
                    ids[struct.unpack("<II", body)[1]] = "keyboard"
                elif ids.get(oid) == "keyboard" and op == 0:
                    fd = fds.pop(0)
                    self.keymaps.append(os.pread(fd, struct.unpack("<II", body)[1], 0).rstrip(b"\0").decode())
                    os.close(fd)
                elif ids.get(oid) == "keyboard" and op == 2:
                    mods = struct.unpack("<IIII", body)[0]
                    self.states.append(mods)
                elif ids.get(oid) == "keyboard" and op == 1:
                    _, code, state = struct.unpack("<III", body)
                    keys += state
                    if self.drop_after_keys is not None and keys > self.drop_after_keys:
                        conn.close()
                        return
                    if state:
                        self.strokes.append((code, mods))


@unittest.skipUnless(HAVE_XKB, "libxkbcommon or its layouts are not installed")
class LayoutTest(unittest.TestCase):
    def test_uses_the_physical_keys(self):
        es = wk.Layout("es")
        self.assertEqual([es.char_stroke(c) for c in "aAñ"], [(30, 0), (30, SHIFT), (39, 0)])
        self.assertEqual([es.keysym_stroke(k)[0] for k in ("Home", "End", "BackSpace", "Return", "F12")],
                         [102, 107, 14, 28, 88])
        self.assertEqual(wk.Layout("us").char_stroke("/"), (53, 0))  # never the keypad slash

    def test_spanish_text_needs_no_other_keymap(self):
        es = wk.Layout("es")
        for c in "áéíóúÁÉÍÓÚüÜñÑçÇ¿?¡!@#€~^`´{}[]\\|“”‘’–—…×ºª":
            self.assertIn(ord(c), es.chars, c)
            self.assertLess(es.char_stroke(c)[0], 248)

    def test_extra_characters_use_keys_chromium_knows_and_nobody_binds(self):
        """F13-F24 carry compositor shortcuts; Chromium drops keycodes missing from its dom_code_data.inc."""
        rare = "".join(chr(0x4E00 + i) for i in range(4 * len(wk.SPARE_KEYS)))
        es = wk.Layout("es", extra=rare)
        used = {es.char_stroke(c)[0] for c in rare} | {wk.Layout("es").char_stroke(c)[0] for c in wk.EXTRA_CHARS}
        self.assertFalse(used & set(range(183, 195)))
        in_chromium = {*range(2, 14), 48, 49, 51, *range(90, 95), 122, 123, 129, 132, 134, 136, 138, 209}
        self.assertLessEqual(used, in_chromium)

    def test_a_character_with_a_real_key_keeps_it(self):
        self.assertEqual(wk.Layout("es").char_stroke("~")[0], 5)

    def test_unknown_layout(self):
        with self.assertRaises(wk.KeyboardUnavailable):
            wk.Layout("no-such-layout")


@unittest.skipUnless(HAVE_XKB, "libxkbcommon or its layouts are not installed")
class VirtualKeyboardTest(unittest.TestCase):
    def setUp(self):
        self.comp = Compositor()
        self.addCleanup(self.comp.close)
        self.kb = wk.WlVirtualKeyboard(lambda: dict(ES), socket_path=self.comp.path)
        self.addCleanup(self.kb.close)

    def test_one_keymap_and_one_connection_for_many_calls(self):
        for args in (["--", "hoLa"], ["-k", "Home"], ["-M", "ctrl", "-k", "a", "-m", "ctrl"], ["-k", "BackSpace"]):
            self.assertTrue(self.kb.run(args))
        self.assertEqual(self.comp.strokes, [(35, 0), (24, 0), (38, SHIFT), (30, 0), (102, 0), (30, CTRL), (14, 0)])
        self.assertEqual((len(self.comp.keymaps), self.comp.connections), (1, 1))
        self.assertEqual(self.comp.states[-1], 0)  # nothing is left held

    def test_rare_characters_get_their_own_keymap_then_back(self):
        self.assertTrue(self.kb.run(["--", "a😀"]))
        self.assertTrue(self.kb.run(["--", "b"]))
        # libxkbcommon < 1.13 writes U0001F600, newer ones 0x101f600
        self.assertEqual(["1f600" in k.lower() for k in self.comp.keymaps], [True, False])
        self.assertEqual(self.comp.connections, 2)  # new keymap, new keyboard: fcitx5 ignores it otherwise
        self.assertEqual(self.comp.strokes[0], (30, 0))
        self.assertEqual(len(self.comp.strokes), 3)

    def test_too_many_rare_characters_send_nothing(self):
        with self.assertRaises(wk.KeyboardUnavailable):
            self.kb.run(["--", "".join(chr(0x4E00 + i) for i in range(80))])
        self.assertEqual(self.comp.strokes, [])

    def test_reconnects_after_the_compositor_dropped_the_connection(self):
        self.assertTrue(self.kb.run(["-k", "Home"]))
        self.comp.conn.shutdown(socket.SHUT_RDWR)
        self.assertTrue(self.kb.run(["-k", "End"]))
        self.assertEqual(self.comp.strokes, [(102, 0), (107, 0)])
        self.assertEqual(self.comp.connections, 2)

    def test_a_break_midway_is_a_failure_and_never_retyped_with_wtype(self):
        self.comp.drop_after_keys = 1
        with mock.patch.object(input_wl, "_wtype") as wtype:
            res = input_wl.type_raw("hola", delivery_mode="foreground", keyboard=self.kb)
        self.assertEqual((res.ok, res.code), (False, "type_failed"))
        wtype.assert_not_called()

    def test_without_the_protocol_or_a_layout_nothing_is_sent(self):
        plain = Compositor(expose=False)
        self.addCleanup(plain.close)
        for kb in (wk.WlVirtualKeyboard(lambda: dict(ES), socket_path=plain.path),
                   wk.WlVirtualKeyboard(lambda: {}, socket_path=self.comp.path),
                   wk.WlVirtualKeyboard(lambda: dict(ES), socket_path="/nonexistent/wl")):
            with self.assertRaises(wk.KeyboardUnavailable):
                kb.run(["-k", "Home"])
        self.assertEqual(self.comp.strokes, [])


class InputPathTest(unittest.TestCase):
    """input_wl: virtual keyboard first, ``wtype`` with the same arguments when it is unavailable."""

    def _keyboard(self, **kw):
        return mock.Mock(run=mock.Mock(**kw))

    def test_keys_and_text_go_through_the_keyboard(self):
        kb = self._keyboard(return_value=True)
        with mock.patch.object(input_wl, "_wtype") as wtype:
            keys = input_wl.send_keys("ctrl+a", delivery_mode="foreground", keyboard=kb)
            text = input_wl.type_raw("hola", delivery_mode="foreground", keyboard=kb)
        self.assertEqual([(r.ok, r.path) for r in (keys, text)], [(True, "virtual_keyboard")] * 2)
        self.assertEqual([c.args[0] for c in kb.run.call_args_list],
                         [["-M", "ctrl", "-k", "a", "-m", "ctrl"], ["--", "hola"]])
        wtype.assert_not_called()

    def test_falls_back_to_wtype(self):
        kb = self._keyboard(side_effect=wk.KeyboardUnavailable("x"))
        with mock.patch.object(input_wl, "_wtype", return_value=True) as wtype:
            res = input_wl.send_keys("Home", delivery_mode="foreground", keyboard=kb)
        self.assertEqual((res.ok, res.path), (True, "wtype"))
        self.assertEqual(wtype.call_args.args[0], ["-k", "Home"])

    def test_driver_passes_its_keyboard_everywhere(self):
        driver = HyprlandAtspiDriver(hypr=mock.Mock(), atspi=mock.Mock(), mpris=mock.Mock())
        with mock.patch.object(input_wl, "send_keys") as keys, mock.patch.object(input_wl, "type_raw") as text, \
                mock.patch.object(input_wl, "fill_atspi") as fill:
            driver.keys("Home", delivery_mode="foreground")
            driver.type_text("a", delivery_mode="foreground")
            driver.fill(mock.Mock(attributes={}), "a")
        for call in (keys, text, fill):
            self.assertIs(call.call_args.kwargs["keyboard"], driver.keyboard)


class HyprlandLayoutTest(unittest.TestCase):
    def test_main_keyboard_names_and_group(self):
        client = HyprlandClient()
        boards = [{"name": "a", "layout": "us", "main": False},
                  {"name": "b", "layout": "es,us", "variant": "", "options": "caps:none", "main": True,
                   "active_layout_index": 1}]
        with mock.patch.object(client, "_query", return_value={"keyboards": boards}):
            self.assertEqual(client.keyboard_layout(), {"layout": "es,us", "variant": "", "options": "caps:none",
                                                        "model": "", "rules": "", "group": 1})
        for answer in ({"return_value": {}}, {"return_value": None}, {"side_effect": HyprlandError("x")}):
            with mock.patch.object(client, "_query", **answer):
                self.assertEqual(client.keyboard_layout(), {})


if __name__ == "__main__":
    unittest.main()
