"""Windows driver against fake Win32 and UI Automation backends: runs anywhere, no screen, no COM."""

from __future__ import annotations

import base64
import importlib.util
import sys
import types
import unittest
from dataclasses import replace
from unittest import mock

import kessel.drivers
from kessel.core.engine import KesselEngine
from kessel.core.safety import RiskGuard
from kessel.adapters.mcp.server import McpServer
from kessel.core.types import Element, Window
from kessel.drivers.windows_uia import WindowsUiaDriver
from kessel.drivers.windows_uia import driver as driver_module
from kessel.drivers.windows_uia import uia as U
from kessel.drivers.windows_uia import win32 as W

APP, OTHER, DIALOG = 0x100, 0x200, 0x300
APP_ID = "0x00000100"
CTRL, SHIFT, ENTER, BACKSPACE, TAB = 0x11, 0x10, 0x0D, 0x08, 0x09


def info(hwnd, **kw):
    base = {"pid": hwnd + 1, "title": f"Window {hwnd:x}", "class_name": "Cls",
            "exe": r"C:\Program Files\App\Notepad.EXE", "rect": (100, 50, 800, 600)}
    base.update(kw)
    return W.WindowInfo(hwnd, **base)


class FakeWin32:
    def __init__(self, *windows):
        self.windows = {w.hwnd: w for w in windows or (info(APP),)}  # topmost first
        self.foreground = next(iter(self.windows))
        self.available, self.error = True, ""
        self.events = []
        self.focus_works = self.close_works = self.desktop = True
        self.hit = None
        self.on_key = self.on_char = None
        self.blocked = False

    def input_desktop_available(self):
        return self.desktop

    def enum_windows(self):
        return list(self.windows)

    def window_info(self, hwnd):
        return self.windows.get(hwnd)

    def window_exists(self, hwnd):
        return hwnd in self.windows

    def foreground_window(self):
        return self.foreground

    def set_foreground(self, hwnd):
        if self.focus_works:
            self.foreground = hwnd

    def maximize(self, hwnd):
        self.windows[hwnd] = replace(self.windows[hwnd], maximized=True)

    def restore(self, hwnd):
        self.windows[hwnd] = replace(self.windows[hwnd], maximized=False, minimized=False)

    def post_close(self, hwnd):
        if self.close_works:
            del self.windows[hwnd]
        return True

    def root_window_at(self, x, y):
        return self.hit if self.hit is not None else self.foreground

    def monitors(self):
        return [W.Monitor("DISPLAY1", 0, 0, 1920, 1080, True), W.Monitor("DISPLAY2", -1280, 0, 1280, 1024)]

    def virtual_screen(self):
        return (-1280, 0, 3200, 1080)

    def capture_rgb(self, x, y, w, h):
        self.events.append(("capture", x, y, w, h))
        return bytes(w * h * 3)

    def set_cursor_pos(self, x, y):
        self.events.append(("move", x, y))

    def mouse_button(self, button, down):
        self.events.append(("button", button, down))

    def wheel(self, delta, *, horizontal=False):
        self.events.append(("wheel", delta, horizontal))

    def key(self, vk, down):
        if self.blocked:
            raise W.Win32Error("SendInput was blocked")
        self.events.append(("key", vk, down))
        if down and self.on_key:
            self.on_key(vk)

    def unicode_char(self, char):
        self.events.append(("char", char))
        if self.on_char:
            self.on_char(char)

    def vk_for_char(self, char):
        return {"+": (0xBB, 1), "-": (0xBD, 0)}.get(char)

    def pressed(self):
        return [e[1] for e in self.events if e[0] == "key" and e[2]]


def node(ref, control_type, name="", **kw):
    kw.setdefault("rect", (200, 150, 100, 40))
    kw["patterns"] = frozenset(kw.get("patterns", ()))
    return U.UiaNode(ref, control_type, name, **kw)


class FakeBackend:
    def __init__(self, *nodes, trees=None):
        root = node("root", U.WINDOW, "App")
        self.trees = trees or {APP: [root, *nodes]}
        self.nodes = {n.ref: n for tree in self.trees.values() for n in tree}
        self.available, self.error = True, ""
        self.calls = []
        self.errors = {}  # method -> UiaError
        self.focused = None
        self.focus_works = True
        self.truncated = False
        self.value_sticks = True
        self.on_action = None

    def _do(self, method, ref):
        self.calls.append((method, ref))
        if method in self.errors:
            raise self.errors[method]

    def read_tree(self, hwnd):
        self._do("read_tree", hwnd)
        return [self.nodes.get(n.ref, n) for n in self.trees.get(hwnd, [])], self.truncated

    def refresh(self, ref):
        if "refresh" in self.errors:
            raise self.errors["refresh"]
        return self.nodes.get(ref)

    def invoke(self, ref):
        self._do("invoke", ref)

    def toggle(self, ref):
        self._do("toggle", ref)
        if self.on_action:
            self.on_action(ref)

    def select(self, ref):
        self._do("select", ref)
        if self.on_action:
            self.on_action(ref)

    def expand_collapse(self, ref):
        self._do("expand_collapse", ref)

    def scroll_into_view(self, ref):
        self._do("scroll_into_view", ref)
        self.nodes[ref] = replace(self.nodes[ref], offscreen=False)

    def set_value(self, ref, text):
        self._do("set_value", ref)
        if self.value_sticks:
            self.nodes[ref] = replace(self.nodes[ref], value=text)

    def get_value(self, ref):
        self._do("get_value", ref)
        return self.nodes[ref].value

    def set_focus(self, ref):
        self._do("set_focus", ref)
        if self.focus_works:
            self.focused = ref

    def has_focus(self, ref):
        return self.focused == ref

    def made(self, method):
        return [ref for m, ref in self.calls if m == method]


def build(*nodes, windows=(), **kw):
    win32, backend = FakeWin32(*windows), FakeBackend(*nodes, **kw)
    return WindowsUiaDriver(win32, U.UiaClient(backend)), win32, backend


def element(driver, label):
    return next(e for e in driver.inspect().elements if e.label == label)


def typing_into(win32, backend, ref):
    """Make the fake keyboard edit ``ref``: Ctrl+A / Backspace clear it, characters append."""
    def key(vk):
        if vk == BACKSPACE:
            backend.nodes[ref] = replace(backend.nodes[ref], value="")

    def char(c):
        backend.nodes[ref] = replace(backend.nodes[ref], value=backend.nodes[ref].value + c)

    win32.on_key, win32.on_char = key, char


class FastWaits(unittest.TestCase):
    def setUp(self):
        for name in ("FOCUS_WAIT", "STATE_WAIT", "CLOSE_WAIT", "READBACK_WAIT"):
            patcher = mock.patch.object(driver_module, name, 0)
            patcher.start()
            self.addCleanup(patcher.stop)


class WindowTests(FastWaits):
    def test_list_is_bottom_to_top_and_skips_shell_tool_and_hidden_windows(self):
        driver, _, _ = build(windows=(
            info(APP), info(OTHER, exe="", class_name="Legacy"),
            info(0x1, class_name="Shell_TrayWnd"), info(0x2, toolwindow=True), info(0x3, visible=False),
            info(0x4, title=""), info(0x5, cloaked=1), info(0x6, rect=(0, 0, 0, 0)),
        ))
        windows = driver.list_windows()
        self.assertEqual([w.id for w in windows], ["0x00000200", APP_ID])
        self.assertEqual([w.app for w in windows], ["Legacy", "notepad"])
        self.assertTrue(windows[1].focused)

    def test_minimized_other_desktop_and_monitor_relative_rect(self):
        driver, _, _ = build(windows=(
            info(APP, rect=(-1000, 10, 500, 400)), info(OTHER, minimized=True, rect=(0, 0, 0, 0)),
            info(DIALOG, cloaked=W.CLOAKED_SHELL),
        ))
        by_id = {w.id: w for w in driver.list_windows()}
        self.assertEqual(by_id[APP_ID].rect.monitor, "DISPLAY2")
        self.assertEqual((by_id[APP_ID].rect.x, by_id[APP_ID].rect.global_rect), (280, (-1000, 10, 500, 400)))
        self.assertFalse(by_id["0x00000200"].on_screen)
        self.assertEqual((by_id["0x00000300"].on_screen, by_id["0x00000300"].workspace), (False, "other"))

    def test_modal_dialog_is_reported_and_blocks_its_owner(self):
        driver, win32, _ = build(windows=(
            info(DIALOG, owner=APP, title="", class_name="#32770", pid=APP + 1), info(APP, enabled=False),
        ))
        dialog = driver.list_windows()[-1]
        self.assertEqual((dialog.modal, dialog.transient_for), (True, APP_ID))
        for result in (driver.focus_window(APP_ID), driver.close_window(APP_ID), driver.toggle_maximize(APP_ID)):
            self.assertEqual(result.code, "modal_dialog_open")
            self.assertEqual(result.data["dialog"], "0x00000300")
        self.assertEqual(KesselEngine(driver).blocking_modal(APP_ID).id, "0x00000300")

    def test_focus_is_verified(self):
        driver, win32, _ = build(windows=(info(APP), info(OTHER)))
        self.assertTrue(driver.focus_window("0x00000200").verified)
        self.assertEqual(win32.foreground, OTHER)
        win32.focus_works = False
        self.assertEqual(driver.focus_window(APP_ID).code, "focus_failed")
        self.assertEqual(driver.focus_window("0x999").code, "window_not_found")
        self.assertEqual(driver.focus_window("notepad").code, "window_not_found")

    def test_close_and_maximize(self):
        driver, win32, _ = build(windows=(info(APP), info(OTHER)))
        self.assertTrue(driver.toggle_maximize(APP_ID).ok)
        self.assertTrue(win32.windows[APP].maximized)
        self.assertTrue(driver.toggle_maximize(APP_ID).ok)
        self.assertFalse(win32.windows[APP].maximized)
        self.assertTrue(driver.close_window(APP_ID).verified)
        win32.close_works = False
        still = driver.close_window("0x00000200")
        self.assertEqual((still.ok, still.verified, still.effect), (True, False, "unverifiable"))
        self.assertEqual(driver.move_window(APP_ID, "2").code, "not_supported")


class InspectTests(FastWaits):
    def test_roles_labels_values_states_and_rects(self):
        driver, _, _ = build(
            node("pane", U.PANE, "container"),
            node("ok", U.BUTTON, " OK ", patterns=["invoke"], enabled=False),
            node("check", U.CHECK_BOX, "Wrap", toggle_state=1, patterns=["toggle"]),
            node("edit", U.EDIT, "Name", value="x" * 900, patterns=["value"], focused=True),
            node("pass", U.EDIT, "Password", password=True, value="secret", patterns=["value"]),
            node("help", U.BUTTON, "", help_text="Save file", automation_id="btnSave"),
            node("bare", U.BUTTON, "", automation_id="btnDelete"),
            node("text", U.TEXT, "Status: ready"), node("empty", U.TEXT, ""),
            node("gone", U.BUTTON, "Hidden", offscreen=True), node("menu", U.MENU, "popup"),
        )
        snap = driver.inspect()
        by_ref = {e.native_ref: e for e in snap.elements}
        self.assertEqual(sorted(by_ref), sorted(["ok", "check", "edit", "pass", "help", "bare", "text"]))
        self.assertEqual([e.index for e in snap.elements], list(range(1, 8)))
        self.assertEqual((snap.width, snap.height, snap.mode), (800, 600, "ax"))
        self.assertEqual(by_ref["ok"].label, "OK")
        self.assertEqual(by_ref["ok"].attributes["states"], ["disabled"])
        self.assertEqual(by_ref["check"].attributes["states"], ["checked"])
        self.assertEqual((by_ref["edit"].role, len(by_ref["edit"].value)), ("entry", U.VALUE_LIMIT))
        self.assertTrue(by_ref["edit"].attributes["editable"])
        self.assertEqual((by_ref["pass"].role, by_ref["pass"].value), ("password text", ""))
        self.assertEqual(by_ref["help"].label, "Save file")
        self.assertEqual(by_ref["bare"].label, "")
        self.assertTrue(by_ref["bare"].attributes["unnamed"])
        self.assertEqual(by_ref["ok"].rect.global_rect, (200, 150, 100, 40))
        all_nodes = driver.inspect(seen_only=False).elements
        self.assertIn("gone", [e.native_ref for e in all_nodes])

    def test_pressable_generic_controls_become_actionable_roles(self):
        self.assertEqual(U.role_of(node(1, U.CUSTOM, "Delete", patterns=["invoke"])), "button")
        self.assertEqual(U.role_of(node(1, U.TEXT, "Delete", patterns=["invoke"])), "button")
        self.assertEqual(U.role_of(node(1, U.GROUP, "Card", focusable=True)), "button")
        self.assertEqual(U.role_of(node(1, U.IMAGE, "", patterns=["invoke"])), "icon")
        self.assertEqual(U.role_of(node(1, U.PANE, "", focusable=True)), "panel")
        self.assertEqual(U.role_of(node(1, U.DOCUMENT, "", patterns=["invoke"])), "document text")

    def test_truncation(self):
        driver, _, backend = build(*(node(i, U.BUTTON, f"b{i}") for i in range(5)))
        snap = driver.inspect(max_elements=3)
        self.assertEqual((len(snap.elements), snap.truncated), (3, True))
        backend.truncated = True
        self.assertTrue(driver.inspect().truncated)

    def test_virtualized_list_is_reported_as_truncated_with_hint(self):
        driver, _, _ = build(
            node("items", U.LIST, "Items View", vertical_percent=0.0665, item_container=True),
            node("row", U.LIST_ITEM, "file.txt"),
        )
        snap = driver.inspect()
        self.assertTrue(snap.truncated)
        self.assertIn("more content is scrolled out of view", snap.note)
        self.assertIn("'Items View' shows 0.1% of it", snap.note)
        self.assertEqual(snap.truncated_hint, "scroll to see the rest, see note")
        server = McpServer(KesselEngine(driver, risk_guard=RiskGuard(),
                                        cdp=mock.Mock(is_enabled=lambda: False)))
        text = server._describe(snap, None, (800, 600))
        self.assertIn("truncated: true (scroll to see the rest, see note)", text)
        self.assertNotIn("raise max_elements", text)

    def test_scrolled_containers_skip_non_scrollable_and_irrelevant_lists(self):
        driver, _, _ = build(
            node("items", U.LIST, "Items View", vertical_percent=None, item_container=True),
            node("row", U.LIST_ITEM, "file.txt"),
        )
        snap = driver.inspect()
        self.assertFalse(snap.truncated)
        self.assertEqual(snap.truncated_hint, "")
        driver, _, _ = build(
            node("items", U.LIST, "Items View", vertical_percent=0.5, item_container=False),
            node("row", U.LIST_ITEM, "file.txt"),
        )
        self.assertFalse(driver.inspect(seen_only=False).truncated)
        self.assertTrue(driver.inspect().truncated)  # seen_only=True trusts the visible scroll percent

    def test_horizontal_scroll_counts_only_without_a_column_header(self):
        cases = (
            ("header + horizontal only", True, 50.0, None, False),
            ("header + vertical only", True, None, 50.0, True),
            ("no header + horizontal only", False, 50.0, None, True),
            ("header + both axes", True, 50.0, 20.0, True),
        )
        for label, has_header, horizontal, vertical, truncated in cases:
            with self.subTest(label):
                driver, _, _ = build(
                    node("items", U.LIST, "Items View", has_header=has_header,
                         horizontal_percent=horizontal, vertical_percent=vertical, item_container=True),
                    node("row", U.LIST_ITEM, "file.txt"),
                )
                self.assertEqual(driver.inspect().truncated, truncated)

    def test_max_elements_cap_keeps_the_raise_max_advice(self):
        driver, _, _ = build(
            node("items", U.LIST, "Items View", vertical_percent=0.0665, item_container=True),
            node("b1", U.BUTTON, "One"), node("b2", U.BUTTON, "Two"),
        )
        snap = driver.inspect(max_elements=1)
        self.assertEqual((len(snap.elements), snap.truncated, snap.truncated_hint), (1, True, ""))
        server = McpServer(KesselEngine(driver, risk_guard=RiskGuard(),
                                        cdp=mock.Mock(is_enabled=lambda: False)))
        self.assertIn("truncated: true (raise max_elements)", server._describe(snap, None, (800, 600)))

    def test_only_three_smallest_scrolled_containers_are_named(self):
        driver, _, _ = build(
            node("a", U.LIST, "Alpha", vertical_percent=50.0, item_container=True),
            node("b", U.TREE, "Tiny", vertical_percent=0.02, item_container=True),
            node("c", U.DATA_GRID, "Middle", vertical_percent=10.0, item_container=True),
            node("d", U.TABLE, "", vertical_percent=20.0, item_container=True),
            node("row", U.LIST_ITEM, "file.txt"),
        )
        note = driver.inspect().note
        self.assertIn("'Tiny' shows 0.1% of it", note)
        self.assertIn("'Middle' shows 10.0% of it", note)
        self.assertIn("'list' shows 20.0% of it", note)
        self.assertNotIn("Alpha", note)
        self.assertLess(note.index("Tiny"), note.index("Middle"))
        self.assertLess(note.index("Middle"), note.index("list"))

    def test_notes_when_there_is_nothing_to_read(self):
        driver, win32, backend = build()
        self.assertTrue(driver.inspect().note.startswith("no controls exposed"))
        backend.errors["read_tree"] = U.UiaError("failed", "access denied")
        self.assertIn("access denied", driver.inspect().note)
        backend.available, backend.error = False, "No module named 'comtypes'"
        self.assertIn("comtypes", driver.inspect().note)
        win32.foreground = 0
        self.assertEqual(driver.inspect().note, "no focused window")

    def test_verify_fresh(self):
        driver, _, backend = build(node("b", U.BUTTON, "Next"))
        item = element(driver, "Next")
        self.assertEqual(driver.verify_element_fresh(item), (True, ""))
        backend.nodes["b"] = replace(backend.nodes["b"], name="Delete")
        self.assertFalse(driver.verify_element_fresh(item)[0])
        backend.nodes["b"] = node("b", U.HYPERLINK, "Next")
        self.assertEqual(driver.verify_element_fresh(item), (False, "its role changed"))
        del backend.nodes["b"]
        self.assertEqual(driver.verify_element_fresh(item), (False, "the control no longer exists"))


class PressTests(FastWaits):
    def test_invoke_runs_in_background_without_touching_input(self):
        driver, win32, backend = build(node("b", U.BUTTON, "OK", patterns=["invoke"]))
        result = driver.press(element(driver, "OK"))
        self.assertEqual((result.ok, result.path, result.effect), (True, "uia_invoke", "unverifiable"))
        self.assertEqual(backend.made("invoke"), ["b"])
        self.assertEqual(win32.events, [])

    def test_toggle_and_select_are_verified(self):
        driver, _, backend = build(
            node("c", U.CHECK_BOX, "Wrap", toggle_state=0, patterns=["toggle", "invoke"]),
            node("l", U.LIST_ITEM, "Row", selected=False, patterns=["selection_item", "invoke"]),
        )
        unchanged = driver.press(element(driver, "Wrap"))
        self.assertEqual((unchanged.code, unchanged.effect), ("not_verified", "suspected_noop"))
        backend.on_action = lambda ref: backend.nodes.update(
            {ref: replace(backend.nodes[ref], toggle_state=1, selected=True)})
        for label, path in (("Wrap", "uia_toggle"), ("Row", "uia_selection_item")):
            result = driver.press(element(driver, label))
            self.assertEqual((result.ok, result.verified, result.path), (True, True, path))
        self.assertEqual(backend.made("invoke"), [])

    def test_failures(self):
        driver, _, backend = build(node("b", U.BUTTON, "OK", patterns=["invoke", "toggle"]))
        item = element(driver, "OK")
        for kind, code in (("timeout", "no_reply"), ("gone", "stale_element"),
                           ("disabled", "element_disabled"), ("failed", "action_failed")):
            backend.errors["invoke"] = U.UiaError(kind)
            self.assertEqual(driver.press(item).code, code)
        self.assertEqual(backend.made("toggle"), [])  # never a second action after an unclear failure
        backend.errors["invoke"] = U.UiaError("not_supported")
        backend.on_action = lambda ref: backend.nodes.update({ref: replace(backend.nodes[ref], toggle_state=1)})
        self.assertEqual(driver.press(item).path, "uia_toggle")
        backend.nodes["b"] = replace(backend.nodes["b"], enabled=False)
        self.assertEqual(driver.press(item).code, "element_disabled")
        del backend.nodes["b"]
        self.assertEqual(driver.press(item).code, "stale_element")
        self.assertEqual(driver.press(Element(1, "button")).code, "action_failed")

    def test_pointer_fallback_needs_foreground_and_an_unoccluded_point(self):
        driver, win32, backend = build(
            node("b", U.BUTTON, "Go", offscreen=True, patterns=["scroll_item"]),
            node("t", U.TEXT, "Plain"), windows=(info(APP), info(OTHER)),
        )
        item = next(e for e in driver.inspect(seen_only=False).elements if e.label == "Go")
        self.assertEqual(driver.press(item).code, "foreground_required")
        self.assertEqual(win32.events, [])
        win32.foreground, win32.hit = OTHER, OTHER
        self.assertEqual(driver.press(item, delivery_mode="foreground").code, "window_occluded")
        self.assertEqual(win32.events, [])
        win32.hit = None
        result = driver.press(item, delivery_mode="foreground")
        self.assertEqual((result.ok, result.path), (True, "pointer"))
        self.assertEqual(win32.events, [("move", 250, 170), ("button", "left", True), ("button", "left", False)])
        self.assertEqual(backend.made("scroll_into_view"), ["b"])
        label = element(driver, "Plain")
        self.assertEqual(driver.press(label, delivery_mode="foreground").code, "action_failed")


class FillTests(FastWaits):
    def test_background_value_pattern_is_verified(self):
        driver, win32, _ = build(node("e", U.EDIT, "Name", patterns=["value"]))
        result = driver.fill(element(driver, "Name"), "Ada\nLovelace")
        self.assertEqual((result.ok, result.verified, result.path), (True, True, "uia_value"))
        self.assertEqual(win32.events, [])

    def test_submit_needs_foreground(self):
        driver, win32, _ = build(node("e", U.EDIT, "Name", patterns=["value"]))
        item = element(driver, "Name")
        refused = driver.fill(item, "x", submit=True)
        self.assertEqual((refused.code, refused.verified), ("foreground_required", True))
        self.assertEqual(win32.events, [])
        sent = driver.fill(item, "x", submit=True, delivery_mode="foreground")
        self.assertTrue(sent.ok)
        self.assertEqual(win32.pressed(), [ENTER])

    def test_enter_is_not_sent_without_verified_focus(self):
        driver, win32, backend = build(node("e", U.EDIT, "Name", patterns=["value"]))
        backend.focus_works = False
        result = driver.fill(element(driver, "Name"), "x", submit=True, delivery_mode="foreground")
        self.assertEqual((result.code, result.verified), ("focus_failed", True))
        self.assertEqual(win32.events, [])

    def test_keyboard_fallback_only_with_foreground_and_focus(self):
        driver, win32, backend = build(node("e", U.EDIT, "Name", value="old"))
        item = element(driver, "Name")
        self.assertEqual(driver.fill(item, "new").code, "foreground_required")
        backend.focus_works = False
        self.assertEqual(driver.fill(item, "new", delivery_mode="foreground").code, "focus_failed")
        self.assertEqual(win32.events, [])
        backend.focus_works = True
        typing_into(win32, backend, "e")
        result = driver.fill(item, "new", delivery_mode="foreground")
        self.assertEqual((result.ok, result.verified, result.readback, result.path), (True, True, "new", "sendinput"))
        self.assertEqual(win32.pressed(), [CTRL, ord("A"), BACKSPACE])

    def test_rejected_value_falls_back_and_unwritten_text_is_reported(self):
        driver, win32, backend = build(node("e", U.EDIT, "Name", value="old", patterns=["value"]))
        backend.value_sticks = False
        item = element(driver, "Name")
        result = driver.fill(item, "new", delivery_mode="foreground")
        self.assertEqual((result.code, result.effect), ("not_verified", "suspected_noop"))

    def test_line_breaks_never_become_a_bare_enter(self):
        driver, win32, backend = build(node("e", U.EDIT, "Name"), node("d", U.DOCUMENT, "Body"))
        refused = driver.fill(element(driver, "Name"), "a\nb", delivery_mode="foreground")
        self.assertEqual(refused.code, "not_supported")
        self.assertEqual(win32.events, [])
        typing_into(win32, backend, "d")
        driver.fill(element(driver, "Body"), "a\r\nb", delivery_mode="foreground")
        keys = [e for e in win32.events if e[0] == "key"]
        at = keys.index(("key", ENTER, True))
        self.assertEqual(keys[at - 1], ("key", SHIFT, True))

    def test_password_is_never_read_back(self):
        driver, _, backend = build(node("p", U.EDIT, "Password", password=True, patterns=["value"]))
        result = driver.fill(element(driver, "Password"), "hunter2")
        self.assertEqual((result.ok, result.verified, result.effect, result.readback),
                         (True, None, "unverifiable", None))
        self.assertEqual(backend.made("get_value"), [])

    def test_read_only_and_non_text_controls(self):
        driver, win32, _ = build(
            node("r", U.EDIT, "Log", read_only=True, patterns=["value"]), node("b", U.BUTTON, "OK"))
        self.assertEqual(driver.fill(element(driver, "Log"), "x").code, "action_failed")
        self.assertEqual(driver.fill(element(driver, "OK"), "x", delivery_mode="foreground").code, "action_failed")
        self.assertEqual(win32.events, [])


class RawInputTests(FastWaits):
    def test_everything_needs_foreground(self):
        driver, win32, _ = build()
        for result in (driver.keys("ctrl+s"), driver.type_text("a"),
                       driver.click_xy(1, 1, delivery_mode="background"),
                       driver.scroll("down", delivery_mode="background")):
            self.assertEqual(result.code, "foreground_required")
        self.assertEqual(win32.events, [])

    def test_key_combos(self):
        driver, win32, _ = build()
        for combo, expected in (
            ("ctrl+shift+s", [CTRL, SHIFT, ord("S")]), ("Return", [ENTER]), ("alt+f4", [0x12, 0x73]),
            ("A", [SHIFT, ord("A")]), ("ctrl+plus", [CTRL, SHIFT, 0xBB]), ("win", [0x5B]),
        ):
            win32.events.clear()
            self.assertTrue(driver.keys(combo, delivery_mode="foreground").ok, combo)
            self.assertEqual(win32.pressed(), expected, combo)
            self.assertEqual([e[1] for e in win32.events if not e[2]], expected[::-1], combo)
        for combo in ("", "ctrl+", "hyper+a", "ctrl+nope", "ctrl+€"):
            self.assertEqual(driver.keys(combo, delivery_mode="foreground").code, "invalid_combo", combo)
        win32.blocked = True
        self.assertEqual(driver.keys("a", delivery_mode="foreground").code, "keys_failed")

    def test_keys_single_non_ascii_character_uses_unicode_input(self):
        driver, win32, _ = build()
        for char in ("ñ", "€", "→"):
            win32.events.clear()
            result = driver.keys(char, delivery_mode="foreground")
            self.assertTrue(result.ok, (char, result))
            self.assertEqual(win32.events, [("char", char)], char)

    def test_type_text(self):
        driver, win32, _ = build()
        self.assertTrue(driver.type_text("é\t€", delivery_mode="foreground").ok)
        self.assertEqual([e[1] for e in win32.events if e[0] == "char"], ["é", "€"])
        self.assertEqual(win32.pressed(), [TAB])
        self.assertEqual(driver.type_text("a\x00", delivery_mode="foreground").code, "type_failed")

    def test_click_and_scroll(self):
        driver, win32, _ = build()
        self.assertTrue(driver.click_xy(-100.4, 20, button="right", click_count=2).ok)
        self.assertEqual(win32.events[0], ("move", -100, 20))
        self.assertEqual(len([e for e in win32.events if e[0] == "button"]), 4)
        self.assertEqual(driver.click_xy(5000, 0).code, "out_of_bounds")
        self.assertEqual(driver.click_xy(1, 1, button="x1").code, "invalid_button")
        win32.events.clear()
        self.assertTrue(driver.scroll("down", 2, x=10, y=10).ok)
        self.assertEqual(win32.events, [("move", 10, 10), ("wheel", -120, False), ("wheel", -120, False)])
        win32.events.clear()
        driver.scroll("right", 1)
        self.assertEqual(win32.events, [("wheel", 120, True)])
        self.assertEqual(driver.scroll("sideways").code, "invalid_direction")
        self.assertEqual(driver.media_status(), [])
        self.assertEqual(driver.media_control("pause").code, "not_supported")


class CaptureTests(FastWaits):
    def test_window_capture_with_elements(self):
        driver, win32, _ = build(node("b", U.BUTTON, "OK"))
        snap = driver.capture_visual(driver.list_windows()[0])
        self.assertEqual((snap.mode, snap.width, snap.height), ("som", 800, 600))
        self.assertTrue(base64.b64decode(snap.image_b64).startswith(b"\x89PNG"))
        self.assertTrue(snap.note.startswith("origin=100,50; size=800x600;"))
        self.assertEqual(win32.events, [("capture", 100, 50, 800, 600)])

    def test_capture_is_clipped_and_whole_screen_has_the_virtual_origin(self):
        driver, _, _ = build(windows=(info(APP, rect=(1800, 1000, 400, 300)),))
        snap = driver.capture_visual(driver.list_windows()[0], annotate_som=False)
        self.assertEqual((snap.width, snap.height, snap.mode), (120, 80, "vision"))
        self.assertTrue(driver.capture_visual(None).note.startswith("origin=-1280,0; size=3200x1080;"))

    def test_occluded_and_minimized_windows_are_not_captured(self):
        cover = info(OTHER, rect=(0, 0, 1920, 1080))
        driver, win32, _ = build(windows=(cover, info(APP)))
        target = Window(APP_ID, APP + 1, "notepad", "t")
        snap = driver.capture_visual(target)
        self.assertIsNone(snap.image_b64)
        self.assertIn("window_occluded", snap.note)
        for harmless in (replace(cover, transparent=True), replace(cover, pid=APP + 1),
                         replace(cover, rect=(0, 0, 300, 1080))):
            win32.windows[OTHER] = harmless
            self.assertIsNotNone(driver.capture_visual(target, annotate_som=False).image_b64)
        win32.windows[APP] = replace(win32.windows[APP], minimized=True)
        self.assertIsNone(driver.capture_visual(target).image_b64)
        self.assertIn("no longer exists", driver.capture_visual(Window("0x999", 1, "a", "t")).note)


class EngineTests(FastWaits):
    def engine(self, driver):
        return KesselEngine(driver, risk_guard=RiskGuard(), cdp=mock.Mock(is_enabled=lambda: False))

    def test_risk_guard_applies_to_pressable_custom_controls(self):
        driver, _, backend = build(node("x", U.CUSTOM, "Delete account", patterns=["invoke"]))
        engine = self.engine(driver)
        snap = engine.inspect(APP_ID)
        self.assertEqual(engine.press(0, snapshot_id=snap.snapshot_id).code, "confirmation_required")
        self.assertEqual(backend.made("invoke"), [])
        self.assertTrue(engine.press(0, snapshot_id=snap.snapshot_id, confirmed=True).ok)

    def test_enter_in_a_dialog_is_gated(self):
        tree = [node("root", U.WINDOW), node("q", U.TEXT, "Delete all files?"),
                node("y", U.BUTTON, "Delete", focused=True, is_default=True), node("n", U.BUTTON, "Cancel")]
        driver, win32, _ = build(
            trees={DIALOG: tree},
            windows=(info(DIALOG, owner=APP, pid=APP + 1), info(APP, enabled=False)),
        )
        dialog = driver.list_windows()[-1]
        self.assertEqual(driver.read_dialog(dialog),
                         ([("Delete", True, True), ("Cancel", False, False)], True, ["Delete all files?"]))
        result = self.engine(driver).keys("enter", delivery_mode="foreground", window=dialog)
        self.assertEqual(result.code, "confirmation_required")
        self.assertEqual(win32.events, [])

    def test_spanish_clear_button_press_is_allowed_but_other_borrar_stays_blocked(self):
        driver, _, backend = build(
            node("clear", U.BUTTON, "Borrar", automation_id="clearButton", patterns=["invoke"]))
        engine = self.engine(driver)
        snap = engine.inspect(APP_ID)
        self.assertTrue(engine.press(0, snapshot_id=snap.snapshot_id).ok)
        self.assertEqual(backend.made("invoke"), ["clear"])

        for label, aid in (("Borrar", ""), ("Borrar", "deleteButton"), ("Borrar", "clearHistoryButton"),
                           ("Borrar", "PrimaryButton"), ("Borrar todo", "clearButton"),
                           ("Eliminar", "clearButton")):
            driver, _, backend = build(
                node("b", U.BUTTON, label, automation_id=aid, patterns=["invoke"]))
            engine = self.engine(driver)
            snap = engine.inspect(APP_ID)
            result = engine.press(0, snapshot_id=snap.snapshot_id)
            self.assertEqual(result.code, "confirmation_required", (label, aid))
            self.assertEqual(backend.made("invoke"), [], (label, aid))

    def test_spanish_clear_button_in_a_dialog_is_still_blocked(self):
        tree = [node("root", U.WINDOW),
                node("clear", U.BUTTON, "Borrar", automation_id="clearButton", patterns=["invoke"])]
        driver, _, backend = build(
            trees={DIALOG: tree},
            windows=(info(DIALOG, owner=APP, pid=APP + 1), info(APP, enabled=False)),
        )
        dialog = driver.list_windows()[-1]
        engine = self.engine(driver)
        snap = engine.inspect(dialog.id)
        self.assertEqual(engine.press(0, snapshot_id=snap.snapshot_id).code, "confirmation_required")
        self.assertEqual(backend.made("invoke"), [])


class DoctorTests(unittest.TestCase):
    def test_off_windows_it_says_so(self):
        if sys.platform == "win32":
            self.skipTest("needs a non-Windows host")
        driver = WindowsUiaDriver()
        checks = driver.doctor()
        self.assertEqual([(c.name, c.ok, c.required) for c in checks], [("win32", False, True)])
        self.assertIn("Windows only", checks[0].detail)
        self.assertEqual(driver.list_windows(), [])
        self.assertIn("Windows only", driver.inspect().note)
        self.assertIn("Windows only", driver.capture_visual().note)
        self.assertEqual(driver.focus_window(APP_ID).code, "window_not_found")
        self.assertEqual(driver.keys("a", delivery_mode="foreground").code, "keys_failed")
        self.assertEqual(driver.click_xy(1, 1).code, "action_failed")
        self.assertFalse(U.ComtypesUiaBackend().available)

    def test_missing_comtypes_is_an_optional_check(self):
        driver, win32, backend = build()
        backend.available, backend.error = False, "No module named 'comtypes'"
        checks = {c.name: c for c in driver.doctor()}
        self.assertTrue(checks["win32"].ok and checks["desktop"].ok)
        self.assertEqual((checks["uia"].ok, checks["uia"].required), (False, False))
        self.assertIn("pip install comtypes", checks["uia"].detail)
        win32.desktop = False
        self.assertFalse({c.name: c for c in driver.doctor()}["desktop"].ok)


    def test_doctor_reports_ocr_discovery_as_optional(self):
        driver, win32, backend = build()
        with mock.patch("kessel.perception.resolve_tesseract_bin",
                        return_value=r"C:\Program Files\Tesseract-OCR\tesseract.exe"):
            checks = {c.name: c for c in driver.doctor()}
        self.assertIn("ocr", checks)
        self.assertFalse(checks["ocr"].required)
        self.assertIn(r"C:\Program Files\Tesseract-OCR\tesseract.exe", checks["ocr"].detail)


class FakeElement:
    """A cached ``IUIAutomationElement``."""

    def __init__(self, props, children=(), patterns=None):
        self.props, self.children, self.patterns = props, list(children), patterns or {}

    def GetCachedPropertyValue(self, prop):
        return self.props.get(prop, None if prop == 30001 else False)

    GetCurrentPropertyValue = GetCachedPropertyValue

    def BuildUpdatedCache(self, _cache):
        if self.props.get("gone"):
            error = OSError("gone")
            error.hresult = 0x80040201 - (1 << 32)  # comtypes reports it signed
            raise error
        return self

    def GetCurrentPattern(self, pattern_id):
        return self.patterns.get(pattern_id)


class FakeWalker:
    def __init__(self, root):
        self.next = {}
        self._link(root)

    def _link(self, element):
        for a, b in zip(element.children, element.children[1:]):
            self.next[a] = b
        for child in element.children:
            self._link(child)

    def GetFirstChildElementBuildCache(self, element, _cache):
        return element.children[0] if element.children else None

    def GetNextSiblingElementBuildCache(self, element, _cache):
        return self.next.get(element)


class ComtypesBackendTests(unittest.TestCase):
    def setUp(self):
        value = mock.Mock(CurrentValue="typed")
        unknown = mock.Mock()
        unknown.QueryInterface.return_value = value
        self.value = value
        self.button = FakeElement({30003: U.BUTTON, 30005: "OK", 30001: (1.0, 2.0, 30.0, 40.0), 30010: True,
                                   30031: True, 30096: 0x100})
        self.edit = FakeElement({30003: U.EDIT, 30043: True, 30045: "hi", 30046: False}, patterns={10002: unknown})
        self.pane = FakeElement({30003: U.PANE}, [self.edit])
        self.root = FakeElement({30003: U.WINDOW}, [self.button, self.pane])
        automation = mock.Mock(ControlViewWalker=FakeWalker(self.root))
        automation.ElementFromHandleBuildCache.return_value = self.root
        automation.ReservedNotSupportedValue = object()
        self.automation = automation
        self.backend = U.ComtypesUiaBackend(lambda: (automation, types.SimpleNamespace(
            IUIAutomationValuePattern="value", IUIAutomationInvokePattern="invoke")))

    def test_walks_in_document_order_and_maps_properties(self):
        nodes, truncated = self.backend.read_tree(APP)
        self.assertEqual([n.ref for n in nodes], [self.root, self.button, self.pane, self.edit])
        self.assertFalse(truncated)
        button, edit = nodes[1], nodes[3]
        self.assertEqual((button.name, button.rect, button.is_default), ("OK", (1, 2, 30, 40), True))
        self.assertEqual(button.patterns, {"invoke"})
        self.assertEqual((edit.value, edit.read_only, edit.rect), ("hi", False, None))
        self.assertTrue(self.backend.read_tree(APP, max_nodes=2)[1])

    def test_patterns_and_errors(self):
        self.assertEqual(self.backend.get_value(self.edit), "typed")
        self.backend.set_value(self.edit, "new")
        self.value.SetValue.assert_called_once_with("new")
        with self.assertRaises(U.UiaError) as caught:
            self.backend.invoke(self.button)
        self.assertEqual(caught.exception.kind, "not_supported")
        self.value.SetValue.side_effect = type("COMError", (Exception,), {"hresult": 0x80131505 - (1 << 32)})()
        with self.assertRaises(U.UiaError) as caught:
            self.backend.set_value(self.edit, "new")
        self.assertEqual(caught.exception.kind, "timeout")
        self.button.props["gone"] = True
        self.assertIsNone(self.backend.refresh(self.button))

    def test_not_supported_sentinel_is_treated_as_missing(self):
        sentinel = object()
        self.automation.ReservedNotSupportedValue = sentinel
        value = mock.Mock(CurrentValue="typed")
        unknown = mock.Mock()
        unknown.QueryInterface.return_value = value
        element = FakeElement(
            {30003: U.EDIT, 30005: sentinel, 30010: True, 30019: sentinel, 30022: sentinel,
             30001: sentinel, 30031: sentinel, 30043: True, 30045: sentinel, 30046: sentinel,
             30079: sentinel, 30086: sentinel, 30096: sentinel, 30034: sentinel, 30054: sentinel,
             30056: sentinel, 30057: sentinel, 30058: sentinel, 30108: sentinel},
            patterns={10002: unknown},
        )
        element.GetCurrentPropertyValue = lambda prop: sentinel if prop == 30008 else element.props.get(prop)
        root = FakeElement({30003: U.WINDOW}, [element])
        self.automation.ElementFromHandleBuildCache.return_value = root
        automation = self.automation
        self.automation.ControlViewWalker = FakeWalker(root)
        self.backend = U.ComtypesUiaBackend(lambda: (automation, types.SimpleNamespace(
            IUIAutomationValuePattern="value", IUIAutomationInvokePattern="invoke")))
        nodes, _ = self.backend.read_tree(APP)
        node = nodes[1]
        self.assertEqual((node.name, node.password, node.rect, node.offscreen), ("", False, None, False))
        self.assertEqual((node.toggle_state, node.selected, node.read_only, node.is_default),
                         (None, None, False, False))
        self.assertEqual((node.horizontal_percent, node.vertical_percent, node.item_container, node.has_header),
                         (None, None, False, False))
        self.assertEqual(node.patterns, {"value"})
        self.assertEqual(node.value, "")
        self.assertFalse(self.backend.has_focus(element))
        self.assertEqual(self.backend.get_value(element), "typed")

    def test_scroll_and_item_container_properties(self):
        lst = FakeElement({30003: U.LIST, 30005: "Items View", 30001: (0.0, 0.0, 200.0, 100.0),
                           30034: True, 30054: 80.0, 30056: 5.0, 30057: True, 30058: True, 30108: True})
        root = FakeElement({30003: U.WINDOW}, [lst])
        self.automation.ElementFromHandleBuildCache.return_value = root
        self.automation.ControlViewWalker = FakeWalker(root)
        nodes, _ = self.backend.read_tree(APP)
        self.assertEqual((nodes[1].horizontal_percent, nodes[1].vertical_percent, nodes[1].item_container),
                         (80.0, 5.0, True))

    def test_read_tree_marks_containers_with_a_direct_header_child(self):
        header = FakeElement({30003: U.HEADER, 30005: "Name"})
        headered = FakeElement({30003: U.LIST, 30005: "Items View"}, [header])
        plain = FakeElement({30003: U.LIST, 30005: "Other"})
        nested = FakeElement({30003: U.LIST, 30005: "Nested"},
                             [FakeElement({30003: U.PANE}, [FakeElement({30003: U.HEADER})])])
        root = FakeElement({30003: U.WINDOW}, [headered, plain, nested])
        self.automation.ElementFromHandleBuildCache.return_value = root
        self.automation.ControlViewWalker = FakeWalker(root)
        nodes, _ = self.backend.read_tree(APP)
        by_ref = {n.ref: n for n in nodes}
        self.assertTrue(by_ref[headered].has_header)
        self.assertFalse(by_ref[plain].has_header)
        self.assertFalse(by_ref[nested].has_header)

    def test_header_probe_com_error_is_ignored(self):
        class Flaky(FakeElement):
            def __init__(self, props, children=()):
                super().__init__(props, children)
                self.failed = False

            def GetCachedPropertyValue(self, prop):
                if prop == 30003 and not self.failed:  # first call is the header probe in read_tree
                    self.failed = True
                    error = OSError("An event was unable to invoke any of the subscribers")
                    error.hresult = -2147220991  # EVENT_E_ALL_SUBSCRIBERS_FAILED, as comtypes raises it
                    raise error
                return super().GetCachedPropertyValue(prop)

        header = Flaky({30003: U.HEADER, 30005: "Name"})
        headered = FakeElement({30003: U.LIST, 30005: "Items View"}, [header])
        root = FakeElement({30003: U.WINDOW}, [headered])
        self.automation.ElementFromHandleBuildCache.return_value = root
        self.automation.ControlViewWalker = FakeWalker(root)
        nodes, _ = self.backend.read_tree(APP)
        self.assertEqual([n.name for n in nodes], ["", "Items View", "Name"])
        self.assertFalse({n.ref: n for n in nodes}[headered].has_header)

    def test_loader_failure_is_reported_not_raised(self):
        def loader():
            raise ImportError("No module named 'comtypes'")

        backend = U.ComtypesUiaBackend(loader)
        self.assertFalse(backend.available)
        self.assertIn("comtypes", backend.error)


class SelectAllShortcutTests(unittest.TestCase):
    """Spanish Notepad binds Ctrl+A to Abrir; select-all is Ctrl+E there."""

    def test_spanish_notepad_uses_ctrl_e(self):
        driver = object.__new__(WindowsUiaDriver)
        win = Window(APP_ID, 1, "notepad", "Sin título: Bloc de notas", focused=True)
        self.assertEqual(driver.select_all_keys(win), ("ctrl+e", ""))
        win2 = Window(APP_ID, 1, "notepad", "*borrador.txt: Bloc de notas", focused=True)
        self.assertEqual(driver.select_all_keys(win2), ("ctrl+e", ""))

    def test_english_notepad_and_other_apps_keep_ctrl_a(self):
        driver = object.__new__(WindowsUiaDriver)
        for app, title in (("notepad", "Untitled - Notepad"), ("calc", "Calculadora"),
                           ("code", "file - Visual Studio Code")):
            with self.subTest(app=app):
                win = Window(APP_ID, 1, app, title, focused=True)
                self.assertEqual(driver.select_all_keys(win), ("ctrl+a", ""))


class RegistrationTests(unittest.TestCase):
    def registry(self, platform):
        """A private copy of ``kessel.drivers`` as imported on ``platform``."""
        spec = importlib.util.spec_from_file_location("_kessel_drivers_copy", kessel.drivers.__file__)
        module = importlib.util.module_from_spec(spec)
        with mock.patch.object(sys, "platform", platform):
            spec.loader.exec_module(module)
        return module

    def test_windows(self):
        drivers = self.registry("win32")
        for name in ("windows", "win32", "uia", "WINDOWS_UIA"):
            self.assertEqual(drivers.resolve_driver_name(name), "windows_uia")
        with mock.patch.object(sys, "platform", "win32"):
            self.assertEqual(drivers.detect_driver_name({}), "windows_uia")
            self.assertEqual(drivers.detect_driver_name({"DISPLAY": ":0"}), "windows_uia")
        self.assertIsInstance(drivers.make_driver("windows"), WindowsUiaDriver)

    def test_linux_is_untouched(self):
        drivers = self.registry("linux")
        self.assertNotIn("windows_uia", drivers.KNOWN_DRIVERS)
        self.assertIsNone(drivers.resolve_driver_name("windows"))
        with mock.patch.object(sys, "platform", "linux"):
            self.assertEqual(drivers.detect_driver_name({"XDG_SESSION_TYPE": "x11"}), "x11_atspi")


if __name__ == "__main__":
    unittest.main()
