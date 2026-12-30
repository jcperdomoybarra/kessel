"""Pure unit tests for safe input (wtype/wl-copy/AT-SPI fakes) and the one-shot CLI.

Nothing here touches the real desktop: every process goes through a patched ``input_wl._run``.
"""

import contextlib
import io
import json
import os
import subprocess
import sys
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from kessel.cli.main import main, select_element
from kessel.core.driver import OSDriver
from kessel.core.engine import KesselEngine
from kessel.core.types import ActionResult, DoctorCheck, Element, MediaState, Snapshot, Window
from kessel.drivers.hyprland_atspi import input_wl
from kessel.drivers.hyprland_atspi.input_wl import (
    combo_to_wtype_args,
    fill_atspi,
    send_keys,
    type_raw,
)

A = "org.a11y.atspi."
FIELD = (":1.42", "/org/a11y/atspi/accessible/7")
WINDOW = (":1.42", "/org/a11y/atspi/accessible/2")
APP = (":1.42", "/org/a11y/atspi/accessible/root")


def _unpack(args):
    return args.unpack() if hasattr(args, "unpack") else args


class FakeAtspi:
    """Minimal AT-SPI: one field inside one window, with switchable capabilities."""

    def __init__(self, *, editable=True, focused=True, pid=4242, title="Compose - Brave"):
        self.editable = editable
        self.focused = focused
        self.pid = pid
        self.title = title
        self.text = ""
        self.calls = []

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
            return ({FIELD: 79, WINDOW: 23, APP: 75}[o],)
        if method in ("GrabFocus", "DoAction"):
            return (True,)
        if method == "Get":
            _, name = _unpack(args)
            if name == "CharacterCount":
                return (len(self.text),)
            if name == "Name":
                return ({FIELD: "", WINDOW: self.title, APP: "brave"}[o],)
            if name == "Parent":
                return ({FIELD: WINDOW, WINDOW: APP}[o],)
        raise RuntimeError(f"unexpected {iface}.{method}")


class FakeHypr:
    def __init__(self, pid=4242, title="Compose - Brave"):
        self.active = {"pid": pid, "title": title, "address": "0xabc"}
        self.focused = []

    def active_window(self):
        return self.active

    def focus_window(self, window_id):
        self.focused.append(window_id)
        return ActionResult(True, "focus_window")


class FakeProcs:
    """Records every command; simulates the clipboard and pastes into a FakeAtspi field."""

    def __init__(self, atspi=None, clipboard="PREV", paste_works=True,
                 types="text/plain;charset=utf-8\ntext/plain\n", typed_read_fails=False, copy_failures=0):
        self.atspi = atspi
        self.clipboard = clipboard
        self.paste_works = paste_works
        self.types = types
        self.typed_read_fails = typed_read_fails
        self.copy_failures = copy_failures
        self.calls = []
        self.timeouts = []

    def __call__(self, args, *, input_text=None, timeout=2.0, capture=False, new_session=False):
        self.calls.append((list(args), input_text))
        self.timeouts.append((args[0], timeout, new_session))
        if args[:2] == ["wl-paste", "--list-types"]:
            return (0, self.types) if self.clipboard is not None else (1, "")
        if args[:2] == ["wl-paste", "--type"] and self.typed_read_fails:
            return 1, ""
        if args[0] == "wl-paste":
            return (0, self.clipboard) if self.clipboard is not None else (1, "")
        if args == ["wl-copy", "--"]:
            if self.copy_failures:
                self.copy_failures -= 1
                return 1, ""
            self.clipboard = input_text
            return 0, ""
        if args == ["wl-copy", "--clear"]:
            self.clipboard = None
            return 0, ""
        if args[0] == "wtype":
            if self.paste_works and self.atspi is not None and "v" in args:
                self.atspi.text = self.clipboard
            return 0, ""
        return 1, ""

    def named(self, tool):
        return [c for c in self.calls if c[0][0] == tool]


def field(window_id="0xabc"):
    return Element(3, "entry", "", native_ref=FIELD,
                   attributes={"atspi_role_id": 79, "editable": True, "window_id": window_id})


class ComboTests(unittest.TestCase):
    def test_simple_keys(self):
        self.assertEqual(combo_to_wtype_args("a"), ["-k", "a"])
        self.assertEqual(combo_to_wtype_args("Return"), ["-k", "Return"])
        self.assertEqual(combo_to_wtype_args("enter"), ["-k", "Return"])
        self.assertEqual(combo_to_wtype_args("escape"), ["-k", "Escape"])
        self.assertEqual(combo_to_wtype_args("esc"), ["-k", "Escape"])
        self.assertEqual(combo_to_wtype_args("backspace"), ["-k", "BackSpace"])
        self.assertEqual(combo_to_wtype_args("space"), ["-k", "space"])
        self.assertEqual(combo_to_wtype_args("pagedown"), ["-k", "Next"])
        self.assertEqual(combo_to_wtype_args("f12"), ["-k", "F12"])

    def test_modifiers(self):
        self.assertEqual(combo_to_wtype_args("ctrl+a"), ["-M", "ctrl", "-k", "a", "-m", "ctrl"])
        self.assertEqual(
            combo_to_wtype_args("ctrl+shift+s"),
            ["-M", "ctrl", "-M", "shift", "-k", "s", "-m", "shift", "-m", "ctrl"],
        )
        self.assertEqual(
            combo_to_wtype_args("super+shift+4"),
            ["-M", "logo", "-M", "shift", "-k", "4", "-m", "shift", "-m", "logo"],
        )
        self.assertEqual(combo_to_wtype_args("alt+f4"), ["-M", "alt", "-k", "F4", "-m", "alt"])
        self.assertEqual(combo_to_wtype_args("Control + Up"), ["-M", "ctrl", "-k", "Up", "-m", "ctrl"])
        self.assertEqual(combo_to_wtype_args("cmd+left")[:2], ["-M", "logo"])

    def test_invalid(self):
        for bad in ("", "   ", "+", "ctrl+", "+a", "ctrl++a", "ctrl", "ctrl+shift",
                    "hyper+a", "ctrl+ctrl+a", "ctrl+not a key", None):
            with self.subTest(combo=bad), self.assertRaises(ValueError):
                combo_to_wtype_args(bad)


class PressTests(unittest.TestCase):
    def methods(self, atspi):
        return [m for _, _, m in atspi.calls]

    def test_editable_press_also_grabs_focus(self):
        atspi = FakeAtspi()
        self.assertTrue(input_wl.press_atspi(atspi, field()).ok)
        self.assertEqual(self.methods(atspi), ["GetState", "GrabFocus", "DoAction"])
        atspi = FakeAtspi()
        self.assertTrue(input_wl.press_atspi(atspi, Element(0, "password text", "", native_ref=FIELD)).ok)
        self.assertIn("GrabFocus", self.methods(atspi))

    def test_button_press_does_not_grab_focus(self):
        atspi = FakeAtspi()
        self.assertTrue(input_wl.press_atspi(atspi, Element(0, "button", "OK", native_ref=FIELD)).ok)
        self.assertEqual(self.methods(atspi), ["GetState", "DoAction", "GetState"])  # the last: is it still down?

    def test_grab_focus_failure_keeps_the_doaction_result(self):
        class NoFocus(FakeAtspi):
            def call(self, o, iface, method, args=None, ms=3000):
                if method == "GrabFocus":
                    self.calls.append((o, iface, method))
                    raise RuntimeError("org.freedesktop.DBus.Error.UnknownMethod")
                return super().call(o, iface, method, args, ms)

        res = input_wl.press_atspi(NoFocus(), field())
        self.assertEqual((res.ok, res.path), (True, "atspi_action"))


class DisabledPressTests(unittest.TestCase):
    """Thunar's greyed-out 'Atrás' reported a successful press (no ENABLED/SENSITIVE state)."""

    class Atspi:
        def __init__(self, bits):
            self.bits, self.calls = bits, []

        def call(self, obj, iface, method, args=None, ms=3000):
            self.calls.append(method)
            return ([self.bits, 0],) if method == "GetState" else (True,)

    def test_insensitive_element_is_not_pressed(self):
        enabled, sensitive, showing = 1 << 8, 1 << 24, 1 << 25
        element = Element(0, "button", "Atrás", native_ref=FIELD)
        for bits in (showing, showing | enabled):
            with self.subTest(bits=bits):
                atspi = self.Atspi(bits)
                res = input_wl.press_atspi(atspi, element)
                self.assertEqual((res.ok, res.code), (False, "element_disabled"))
                self.assertNotIn("DoAction", atspi.calls)
        # GTK4 never sets ENABLED, and its buttons act 250 ms after the press
        for bits, waits in ((showing | enabled | sensitive, 0), (showing | sensitive, 1)):
            with self.subTest(bits=bits), mock.patch("kessel.drivers.linux_common.atspi_actions.time.sleep") as sleep:
                atspi = self.Atspi(bits)
                self.assertTrue(input_wl.press_atspi(atspi, element).ok)
                self.assertIn("DoAction", atspi.calls)
                self.assertEqual(sleep.call_count, waits)


class HeldPressTests(unittest.TestCase):
    """A Qt button stays PRESSED for 100 ms and acts when released: typing at once landed in the closing dialog."""

    class Atspi:
        def __init__(self, held, gone=False):
            self.held, self.gone, self.calls, self.released = held, gone, [], False

        def call(self, obj, iface, method, args=None, ms=3000):
            self.calls.append(method)
            if method != "GetState":
                return (True,)
            bits = 1 << 8 | 1 << 24 | 1 << 25
            if "DoAction" in self.calls:
                if self.held <= 0:
                    self.released = True
                    if self.gone:
                        raise RuntimeError("org.freedesktop.DBus.Error.UnknownObject")
                else:
                    self.held -= 1
                    bits |= 1 << 20
            return ([bits, 0],)

    def press(self, atspi, role="button"):
        with mock.patch("kessel.drivers.linux_common.atspi_actions.time.sleep"):
            return input_wl.press_atspi(atspi, Element(0, role, "Descartar", native_ref=FIELD))

    def test_waits_until_the_button_is_released(self):
        for gone in (False, True):  # its dialog may take the button away with it
            with self.subTest(gone=gone):
                atspi = self.Atspi(5, gone)
                self.assertTrue(self.press(atspi).ok)
                self.assertTrue(atspi.released)

    def test_a_button_that_stays_down_does_not_hang(self):  # one with its menu open
        atspi = self.Atspi(10**9)
        started = time.monotonic()
        self.assertTrue(self.press(atspi).ok)
        self.assertLess(time.monotonic() - started, 1)

    def test_other_controls_are_not_asked_again(self):  # PRESSED is a toggle's lasting state
        atspi = self.Atspi(5)
        self.assertTrue(self.press(atspi, "toggle button").ok)
        self.assertEqual(atspi.calls, ["GetState", "DoAction"])


class FillTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.multiple(input_wl, PASTE_POLL=0.05, PASTE_GRACE=0.0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _fill(self, atspi, procs, text="hola mundo", **kw):
        with mock.patch.object(input_wl, "_run", procs):
            hypr = kw.pop("hypr", None) or FakeHypr()
            return fill_atspi(atspi, hypr, field(), text, window_id="0xabc", **kw)

    def test_editable_text_in_background(self):
        atspi, procs = FakeAtspi(editable=True), FakeProcs()
        res = self._fill(atspi, procs)
        self.assertTrue(res.ok)
        self.assertTrue(res.verified)
        self.assertEqual(
            (res.delivery_mode, res.path, res.effect, res.readback),
            ("background", "atspi_editable_text", "confirmed", "hola mundo"),
        )
        self.assertEqual(procs.calls, [])

    def test_editable_text_submit_needs_foreground(self):
        atspi, procs = FakeAtspi(editable=True), FakeProcs()
        res = self._fill(atspi, procs, submit=True)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, "foreground_required")
        self.assertEqual(res.readback, "hola mundo")
        self.assertEqual(procs.calls, [])

    def test_editable_text_submit_in_foreground_sends_return(self):
        atspi, procs = FakeAtspi(editable=True), FakeProcs()
        res = self._fill(atspi, procs, submit=True, delivery_mode="foreground")
        self.assertTrue(res.ok)
        self.assertEqual(procs.named("wtype"), [(["wtype", "-k", "Return"], None)])

    def test_no_editable_text_in_background_touches_nothing(self):
        atspi, procs = FakeAtspi(editable=False), FakeProcs()
        res = self._fill(atspi, procs)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, "foreground_required")
        self.assertEqual(procs.calls, [])  # no wtype, no clipboard

    def test_foreground_without_focus_sends_no_key(self):
        atspi, procs = FakeAtspi(editable=False, focused=False), FakeProcs()
        hypr = FakeHypr()
        with mock.patch.object(input_wl.time, "sleep"):
            res = self._fill(atspi, procs, delivery_mode="foreground", hypr=hypr)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, "focus_failed")
        self.assertEqual(procs.calls, [])
        self.assertEqual(hypr.focused, ["0xabc", "0xabc"])  # tried to focus the window

    def test_focus_requires_same_pid_and_title(self):
        for hypr in (FakeHypr(pid=1), FakeHypr(title="Other window")):
            atspi, procs = FakeAtspi(editable=False), FakeProcs()
            with self.subTest(active=hypr.active), mock.patch.object(input_wl.time, "sleep"):
                res = self._fill(atspi, procs, delivery_mode="foreground", hypr=hypr)
                self.assertEqual(res.code, "focus_failed")
                self.assertEqual(procs.calls, [])

    def test_foreground_paste_verified_and_clipboard_restored(self):
        atspi = FakeAtspi(editable=False)
        procs = FakeProcs(atspi, clipboard="PREV")
        res = self._fill(atspi, procs, delivery_mode="foreground")
        self.assertTrue(res.ok)
        self.assertEqual((res.path, res.effect, res.readback), ("wtype_paste", "confirmed", "hola mundo"))
        copies = [c[1] for c in procs.named("wl-copy")]
        self.assertEqual(copies, ["hola mundo", "PREV"])
        self.assertEqual(procs.clipboard, "PREV")
        wtype_args = procs.named("wtype")[0][0]
        self.assertEqual(wtype_args[1:9], ["-M", "ctrl", "-k", "a", "-m", "ctrl", "-k", "BackSpace"])

    def test_foreground_paste_restores_clipboard_even_if_readback_fails(self):
        atspi = FakeAtspi(editable=False)
        procs = FakeProcs(atspi, clipboard="PREV", paste_works=False)
        res = self._fill(atspi, procs, delivery_mode="foreground")
        self.assertFalse(res.ok)
        self.assertFalse(res.verified)
        self.assertEqual(res.effect, "suspected_noop")
        self.assertEqual(procs.calls[-1], (["wl-copy", "--"], "PREV"))
        self.assertEqual(procs.clipboard, "PREV")

    def test_non_text_clipboard_is_cleared_not_left_with_our_text(self):
        atspi = FakeAtspi(editable=False)
        procs = FakeProcs(atspi, clipboard=None)
        res = self._fill(atspi, procs, delivery_mode="foreground")
        self.assertTrue(res.ok)
        self.assertEqual(procs.calls[-1], (["wl-copy", "--clear"], None))

    def test_empty_text_clears_without_clipboard(self):
        atspi = FakeAtspi(editable=False)
        atspi.text = "old"
        procs = FakeProcs(atspi)
        with mock.patch.object(input_wl, "_wtype", side_effect=lambda a, timeout=3.0: setattr(atspi, "text", "") or True):
            res = self._fill(atspi, procs, text="", delivery_mode="foreground")
        self.assertTrue(res.ok)
        self.assertEqual(procs.calls, [])  # wl-paste/wl-copy never called

    def test_paste_then_submit_rechecks_focus(self):
        atspi = FakeAtspi(editable=False)
        procs = FakeProcs(atspi)
        res = self._fill(atspi, procs, delivery_mode="foreground", submit=True)
        self.assertTrue(res.ok)
        self.assertEqual(procs.named("wtype")[-1][0], ["wtype", "-k", "Return"])


class RawInputTests(unittest.TestCase):
    def test_background_is_rejected(self):
        procs = FakeProcs()
        with mock.patch.object(input_wl, "_run", procs):
            for res in (send_keys("ctrl+a"), type_raw("hola"),
                        send_keys("ctrl+a", delivery_mode="background")):
                self.assertFalse(res.ok)
                self.assertEqual(res.code, "foreground_required")
        self.assertEqual(procs.calls, [])

    def test_foreground_keys_and_type(self):
        procs = FakeProcs()
        with mock.patch.object(input_wl, "_run", procs):
            self.assertTrue(send_keys("ctrl+shift+s", delivery_mode="foreground").ok)
            self.assertTrue(type_raw("hola", delivery_mode="foreground").ok)
            self.assertEqual(send_keys("ctrl+", delivery_mode="foreground").code, "invalid_combo")
        self.assertEqual(procs.calls[0][0][0], "wtype")
        self.assertEqual(procs.calls[1][0], ["wtype", "--", "hola"])

    def test_multiline_type_is_pasted_and_clipboard_restored(self):
        procs = FakeProcs(clipboard="PREV")
        with mock.patch.object(input_wl, "_run", procs), mock.patch.object(input_wl, "PASTE_GRACE", 0.0):
            res = type_raw("a\nb", delivery_mode="foreground")
        self.assertTrue(res.ok)
        self.assertNotIn(["wtype", "--", "a\nb"], [c[0] for c in procs.calls])
        self.assertEqual(procs.clipboard, "PREV")


    def test_text_above_the_bmp_is_pasted_not_typed(self):
        # Chromium cuts keysyms above U+FFFF to 16 bits, so a typed emoji arrives as another character
        procs = FakeProcs(clipboard="PREV")
        with mock.patch.object(input_wl, "_run", procs), mock.patch.object(input_wl, "PASTE_GRACE", 0.0):
            res = type_raw("hola \U0001F600", delivery_mode="foreground")
        self.assertTrue(res.ok)
        self.assertEqual(res.path, "wtype_paste")
        self.assertNotIn(["wtype", "--", "hola \U0001F600"], [c[0] for c in procs.calls])
        self.assertEqual(procs.clipboard, "PREV")

    def test_bmp_text_is_still_typed(self):
        procs = FakeProcs(clipboard="PREV")
        with mock.patch.object(input_wl, "_run", procs):
            res = type_raw("ñ ✓ €", delivery_mode="foreground")
        self.assertEqual(res.path, "wtype")


class ClipboardTests(unittest.TestCase):
    LONG = "".join(chr(0x41 + i % 26) for i in range(9_991)) + " ñ€ 🙂\nend"  # 10.000 chars, non-ASCII

    def test_long_text_is_saved_and_restored(self):
        self.assertEqual(len(self.LONG), 10_000)
        procs = FakeProcs(clipboard=self.LONG)
        with mock.patch.object(input_wl, "_run", procs):
            prev = input_wl.save_clipboard()
            self.assertEqual(prev, self.LONG)
            self.assertTrue(input_wl._wl_copy("prueba kessel"))
            input_wl.restore_clipboard(prev)
        self.assertEqual(procs.clipboard, self.LONG)
        self.assertIn((["wl-paste", "--type", "text/plain;charset=utf-8", "--no-newline"], None), procs.calls)
        self.assertEqual([t for t in procs.timeouts if t[0] == "wl-paste"],
                         [("wl-paste", 1.0, False), ("wl-paste", 1.5, False)])
        self.assertTrue(all(t == ("wl-copy", 2.0, True) for t in procs.timeouts if t[0] == "wl-copy"))

    def test_long_multiline_type_restores_long_clipboard(self):
        procs = FakeProcs(clipboard=self.LONG)
        with mock.patch.object(input_wl, "_run", procs), mock.patch.object(input_wl, "PASTE_GRACE", 0.0):
            self.assertTrue(type_raw("prueba\nkessel", delivery_mode="foreground").ok)
        self.assertEqual(procs.clipboard, self.LONG)

    def test_utf8_mime_falls_back_to_plain_read(self):
        procs = FakeProcs(clipboard="hola", typed_read_fails=True)
        with mock.patch.object(input_wl, "_run", procs):
            self.assertEqual(input_wl.save_clipboard(), "hola")
        self.assertEqual([c[0][1] for c in procs.named("wl-paste")], ["--list-types", "--type", "--no-newline"])

    def test_plain_only_mime_skips_typed_read(self):
        procs = FakeProcs(clipboard="hola", types="text/plain\n")
        with mock.patch.object(input_wl, "_run", procs):
            self.assertEqual(input_wl.save_clipboard(), "hola")
        self.assertEqual([c[0][1] for c in procs.named("wl-paste")], ["--list-types", "--no-newline"])

    def test_image_clipboard_is_saved_and_restored_with_its_type(self):
        procs = FakeProcs(clipboard="x", types="image/bmp\nimage/png\n")
        with mock.patch.object(input_wl, "_run", procs), \
                mock.patch.object(input_wl, "_wl_paste_bytes", return_value=b"PNG") as paste, \
                mock.patch.object(input_wl, "_wl_copy_bytes", return_value=True) as copy:
            prev = input_wl.save_clipboard()
            input_wl.restore_clipboard(prev)
        paste.assert_called_once_with("image/png")
        copy.assert_called_once_with("image/png", b"PNG")

    def test_restore_retries_once_after_a_failed_copy(self):
        procs = FakeProcs(clipboard="ours", copy_failures=1)
        with mock.patch.object(input_wl, "_run", procs), mock.patch.object(input_wl.time, "sleep") as sleep:
            input_wl.restore_clipboard("PREV")
        self.assertEqual(procs.clipboard, "PREV")
        self.assertEqual(len(procs.named("wl-copy")), 2)
        sleep.assert_called_once_with(0.05)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


class FakeDriver(OSDriver):
    name = "fake"

    def __init__(self, elements):
        self.elements = elements
        self.windows = [
            Window("0xabc", 4242, "brave-browser", "X - Brave", workspace="2", focused=True),
            Window("0xdef", 99, "kitty", "~/Projects", workspace="1"),
        ]
        self.calls = []

    def doctor(self):
        return [DoctorCheck("hyprland_socket", True, "ok"), DoctorCheck("pillow", False, "no", required=False)]

    def list_windows(self):
        return self.windows

    def move_window(self, window_id, workspace, *, follow=False):
        self.calls.append(("move_window", window_id, workspace, follow))
        return ActionResult(True, "move_window")

    def focus_window(self, window_id):
        self.calls.append(("focus_window", window_id))
        return ActionResult(True, "focus_window")

    def inspect(self, window=None, *, seen_only=True, max_elements=200):
        self.calls.append(("inspect", window.id if window else None))
        return Snapshot("", window, [replace(e) for e in self.elements])

    def capture_visual(self, window=None, *, annotate_som=True):
        return Snapshot("", window, mode="visual", note="not implemented")

    def press(self, element, *, delivery_mode="background"):
        self.calls.append(("press", element.label))
        return ActionResult(True, "press", path="atspi_action", effect="unverifiable")

    def fill(self, element, text, *, submit=False, delivery_mode="background"):
        self.calls.append(("fill", element.label, text, submit, delivery_mode))
        return ActionResult(True, "fill", verified=True, readback=text, delivery_mode=delivery_mode)

    def keys(self, combo, *, delivery_mode="background"):
        self.calls.append(("keys", combo, delivery_mode))
        return input_wl._foreground_required("keys", delivery_mode, "keys") if delivery_mode != "foreground" \
            else ActionResult(True, "keys", delivery_mode=delivery_mode)

    def type_text(self, text, *, delivery_mode="background"):
        return ActionResult(True, "type_text")

    def click_xy(self, x, y, *, button="left", click_count=1, delivery_mode="foreground"):
        return ActionResult(False, "click_xy", code="not_implemented")

    def scroll(self, direction, amount=3, *, x=None, y=None, delivery_mode="foreground"):
        return ActionResult(False, "scroll", code="not_implemented")

    def media_status(self):
        return [MediaState("org.mpris.MediaPlayer2.spotify", "Playing", title="Song")]

    def media_control(self, action, player=None):
        self.calls.append(("media_control", action, player))
        return ActionResult(True, "media_control", message=f"{action} sent")

    def verify_element_fresh(self, element):
        return True, ""

    def named(self, name):
        return [c for c in self.calls if c[0] == name]


def el(label, role="button", **attrs):
    return Element(0, role, label, native_ref=object(), attributes=attrs)


DEFAULT_ELEMENTS = [
    el("Programar post"),
    el("Post"),
    el("Home", role="link"),
    el("", role="entry", editable=True),
    el("Search", role="entry", editable=True),
]


def run_cli(argv, elements=None):
    driver = FakeDriver(DEFAULT_ELEMENTS if elements is None else elements)
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = main(argv, engine=KesselEngine(driver))
    return code, out.getvalue(), err.getvalue(), driver


class CliTests(unittest.TestCase):
    def test_doctor_json(self):
        code, out, _, _ = run_cli(["doctor", "--json"])
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertTrue(data["ok"])
        self.assertEqual([c["name"] for c in data["checks"]][:2], ["hyprland_socket", "pillow"])
        self.assertEqual(data["checks"][-1]["name"], "cdp")  # engine appends the (optional) CDP check
        self.assertEqual(json.loads(run_cli(["--json", "doctor"])[1]), data)  # global position too

    def test_doctor_required_failure_exits_1(self):
        driver = FakeDriver([])
        driver.doctor = lambda: [DoctorCheck("atspi_bus", False, "down")]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["doctor"], engine=KesselEngine(driver)), 1)

    def test_windows_json(self):
        code, out, _, _ = run_cli(["windows", "--json"])
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual([w["id"] for w in data], ["0xabc", "0xdef"])
        self.assertEqual(data[0]["workspace"], "2")
        code, out, _, _ = run_cli(["windows"])
        self.assertIn("0xdef", out)
        self.assertIn("pid:99", out)

    def test_inspect_json(self):
        code, out, _, driver = run_cli(["inspect", "kitty", "--json"])
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertTrue(data["snapshot_id"])
        self.assertEqual([e["label"] for e in data["elements"]][:2], ["Programar post", "Post"])
        self.assertEqual(driver.named("inspect"), [("inspect", "0xdef")])
        code, out, _, _ = run_cli(["inspect", "kitty"])
        self.assertIn("[1] button | Post |  | -", out)

    def test_inspect_unknown_window(self):
        code, out, _, _ = run_cli(["inspect", "nope", "--json"])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["code"], "window_not_found")

    def test_press_risky_without_confirmation_exits_2(self):
        code, out, _, driver = run_cli(["press", "brave", "--match", "Post", "--json"])
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out)["code"], "confirmation_required")
        self.assertEqual(driver.named("press"), [])

    def test_press_risky_with_confirmation_exits_0(self):
        code, out, _, driver = run_cli(["press", "brave", "--match", "Post", "--confirmed", "--json"])
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out)["ok"])
        self.assertEqual(driver.named("press"), [("press", "Post")])

    def test_press_match_prefers_exact_over_partial(self):
        code, out, _, driver = run_cli(["press", "brave", "--match", "post", "--confirmed", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(driver.named("press"), [("press", "Post")])
        self.assertEqual(json.loads(out)["data"]["element"]["label"], "Post")

    def test_press_by_index_and_unknown_window_never_hits_focused(self):
        code, _, _, driver = run_cli(["press", "brave", "--index", "2"])
        self.assertEqual(code, 0)
        self.assertEqual(driver.named("press"), [("press", "Home")])
        code, _, err, driver = run_cli(["press", "nope", "--index", "2"])
        self.assertEqual(code, 1)
        self.assertIn("window_not_found", err)
        self.assertEqual(driver.calls, [])

    def test_ambiguous_match_is_an_error(self):
        code, out, _, driver = run_cli(
            ["press", "brave", "--match", "save", "--json"], elements=[el("Save draft"), el("Save as")]
        )
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["code"], "ambiguous_match")
        self.assertEqual(driver.named("press"), [])

    def test_fill(self):
        code, out, _, driver = run_cli(
            ["fill", "brave", "--match", "search", "hola", "--foreground", "--json"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(driver.named("fill"), [("fill", "Search", "hola", False, "foreground")])
        code, _, _, driver = run_cli(["fill", "brave", "--index", "3", "x", "--submit"])
        self.assertEqual(driver.named("fill"), [("fill", "", "x", True, "background")])

    def test_keys(self):
        code, out, _, driver = run_cli(["keys", "ctrl+l", "--json"])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["code"], "foreground_required")
        code, _, _, driver = run_cli(["keys", "ctrl+l", "--window", "kitty", "--foreground"])
        self.assertEqual(code, 0)
        self.assertEqual(driver.calls, [("focus_window", "0xdef"), ("keys", "ctrl+l", "foreground")])

    def test_move_and_focus(self):
        code, _, _, driver = run_cli(["move", "kitty", "3", "--follow"])
        self.assertEqual((code, driver.calls), (0, [("move_window", "0xdef", "3", True)]))
        code, _, _, driver = run_cli(["focus", "brave"])
        self.assertEqual((code, driver.calls), (0, [("focus_window", "0xabc")]))

    def test_media(self):
        code, out, _, _ = run_cli(["media", "status", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)[0]["status"], "Playing")
        code, out, _, driver = run_cli(["media", "pause"])
        self.assertEqual(code, 0)
        self.assertEqual(driver.named("media_control"), [("media_control", "pause", None)])
        self.assertIn("pause sent", out)

    def test_usage_errors_exit_1_not_2(self):
        for argv in ([], ["press", "brave"], ["media", "rewind"], ["inspect", "--max", "x"]):
            with self.subTest(argv=argv):
                self.assertEqual(run_cli(argv)[0], 1)

    def test_cli_output_never_crashes_with_non_cp1252_characters(self):
        repo = Path(__file__).resolve().parents[2]
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(repo), env.get("PYTHONPATH"))))
        env["PYTHONUTF8"] = "0"
        env["PYTHONIOENCODING"] = "cp1252"
        cmd = [sys.executable, "-m", "kessel.cli.main", "doctor", "--driver",
               "tests.unit.stdio_mock:make_unicode_driver"]
        for extra in ((), ("--json",)):
            with self.subTest(extra=extra):
                res = subprocess.run([*cmd, *extra], cwd=repo, env=env, capture_output=True, timeout=20)
                err = res.stderr.decode("utf-8", "replace")
                self.assertEqual(res.returncode, 0, err)
                self.assertIn("ñ € →", res.stdout.decode("utf-8"))

    def test_select_element_fill_prefers_editable(self):
        elements = [el("Search", role="button"), el("Search", role="entry", editable=True)]
        hit, _, _ = select_element(elements, match="search", action="fill")
        self.assertEqual(hit.role, "entry")


if __name__ == "__main__":
    unittest.main()
