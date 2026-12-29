"""Pure unit tests for the KDE (KWin) and GNOME (Mutter) Wayland drivers: no compositor, no AT-SPI bus,
no uinput, no clipboard tools. Unit-tested only; live QA on real KDE/GNOME sessions is still pending.

``KWinClient``/``MutterClient`` get a fake command runner, the AT-SPI client, MPRIS, uinput devices,
the clipboard helpers and the capture tool are fakes.
"""

import contextlib
import json
import os
import unittest
from unittest import mock

from kessel.core.engine import KesselEngine
from kessel.core.types import ActionResult, Element, Rect, Window
from kessel.drivers import make_driver
from kessel.drivers.gnome_wayland import GnomeWaylandDriver
from kessel.drivers.gnome_wayland import driver as gnome_driver
from kessel.drivers.gnome_wayland import mutter
from kessel.drivers.gnome_wayland.mutter import MutterClient, parse_mutter_monitors, parse_window_calls_list
from kessel.drivers.kde_wayland import KdeWaylandDriver
from kessel.drivers.kde_wayland import driver as kde_driver
from kessel.drivers.kde_wayland import kwin
from kessel.drivers.kde_wayland.kwin import (
    KWinClient,
    KWinError,
    build_close_script,
    build_focus_script,
    build_list_script,
    build_move_script,
    desktop_bounds_from_windows,
    parse_kscreen_outputs,
    parse_kwin_windows,
)
from kessel.drivers.linux_common import som
from kessel.drivers.linux_common import wayland_input as wl
from kessel.drivers.linux_common.atspi import default_map_atspi_rect
from kessel.drivers.linux_common.doctor import format_doctor
from kessel.drivers.linux_common.som import encode_rgb_png, png_size

A = "org.a11y.atspi."
FIELD = (":1.42", "/org/a11y/atspi/accessible/7")
BUTTON = (":1.42", "/org/a11y/atspi/accessible/8")
WINDOW = (":1.42", "/org/a11y/atspi/accessible/2")
APP = (":1.42", "/org/a11y/atspi/accessible/root")
KATE_ID = "{6f1c0a52-0000-4000-8000-000000000001}"
ATSPI_WIN_ID = "atspi::1.42:/org/a11y/atspi/accessible/2"
BOX = (0.0, 0.0, 800.0, 600.0)
WIDE_BOX = (-1920.0, 0.0, 3840.0, 1080.0)


def _unpack(args):
    return args.unpack() if hasattr(args, "unpack") else args


def kate(*, pid=4242, title="Doc - Kate", on_screen=True, focused=True, wid=KATE_ID, rect=(100, 50, 400, 300)):
    r = Rect(*rect, "", tuple(float(v) for v in rect)) if rect else None
    return Window(wid, pid, "org.kde.kate", title, "1", focused, on_screen, r)


class FakeAtspi:
    """One window with a button and an entry; switchable EditableText and focus."""

    def __init__(self, *, editable=True, focused=True, pid=4242, title="Doc - Kate", available=True,
                 focus_on_grab=False, windows=None):
        self.editable, self.focused, self.pid, self.title = editable, focused, pid, title
        self.available, self.focus_on_grab = available, focus_on_grab
        self.windows = windows if windows is not None else [
            Window(ATSPI_WIN_ID, pid, "kate", title, rect=Rect(100, 50, 400, 300, "", (100, 50, 400, 300)))
        ]
        self.text = ""
        self.calls = []
        self.page_texts_result = []
        self.page_texts_calls = []
        self.fresh_result = (True, "")
        self.fresh_calls = []

    def is_available(self):
        return (True, "AT-SPI bus ok (3 apps)") if self.available else (False, "AT-SPI bus unreachable: no bus")

    def pid_of(self, bus_name):
        return self.pid

    def list_accessible_windows(self):
        return list(self.windows)

    def page_texts(self, window):
        self.page_texts_calls.append(window)
        return list(self.page_texts_result)

    def verify_fresh(self, element):
        self.fresh_calls.append(element)
        return self.fresh_result

    def inspect_window_mapped(self, window, *, map_rect=None, seen_only=True, max_elements=200):
        from kessel.core.types import Snapshot
        snap = Snapshot(snapshot_id="", window=window, mode="ax")
        mapper = map_rect or (lambda ext, wext: default_map_atspi_rect(ext, wext, window))
        win_ext = (0, 0, 400, 300)
        for i, (ref, role, label, ext) in enumerate(
            [(BUTTON, "button", "OK", (10, 20, 80, 30)), (FIELD, "entry", "", (10, 60, 200, 24))], start=1
        ):
            snap.elements.append(Element(
                i, role, label, rect=mapper(ext, win_ext), native_ref=ref,
                attributes={"atspi_role_id": {"button": 43, "entry": 79}[role], "editable": role == "entry"},
            ))
        snap.width, snap.height = 400, 300
        return snap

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
        if method == "GrabFocus":
            if self.focus_on_grab:
                self.focused = True
            return (True,)
        if method == "DoAction":
            return (True,)
        if method == "Get":
            _, name = _unpack(args)
            if name == "CharacterCount":
                return (len(self.text),)
            if name == "Name":
                return ({FIELD: "", BUTTON: "OK", WINDOW: self.title, APP: "kate"}[o],)
            if name == "Parent":
                return ({FIELD: WINDOW, BUTTON: WINDOW, WINDOW: APP}[o],)
        raise RuntimeError(f"unexpected {iface}.{method}")


class FakeMpris:
    def status(self):
        return []

    def control(self, action, player=None):
        return ActionResult(True, "media_control", message=action)


class FakeKeyboard:
    """Ephemeral keyboard: records combos/typing and applies them to the fake AT-SPI field."""

    def __init__(self, atspi, clip, ascii_fails=False, deny=False):
        self.atspi, self.clip, self.ascii_fails, self.deny = atspi, clip, ascii_fails, deny
        self.events, self.opened, self.closed = [], 0, 0

    def __call__(self):
        return self

    def __enter__(self):
        if self.deny:
            raise PermissionError("denied")
        self.opened += 1
        return self

    def __exit__(self, *exc):
        self.closed += 1

    def send_combo(self, combo):
        from kessel.drivers.linux_common.uinput import parse_uinput_combo
        parse_uinput_combo(combo)
        self.events.append(("combo", combo))
        if combo == "ctrl+v":
            self.atspi.text = self.clip.content
        elif combo == "backspace":
            self.atspi.text = ""

    def type_ascii(self, text):
        if self.ascii_fails:
            raise ValueError("cannot type")
        self.events.append(("type", text))
        self.atspi.text += text


class FakePointer:
    def __init__(self, deny=False):
        self.events, self.opened, self.closed, self.deny = [], 0, 0, deny

    def __call__(self):
        return self

    def __enter__(self):
        if self.deny:
            raise PermissionError("denied")
        self.opened += 1
        return self

    def __exit__(self, *exc):
        self.closed += 1

    def move_abs(self, x, y, w, h, ox=0.0, oy=0.0):
        self.events.append(("move_abs", x, y, w, h, ox, oy))

    def click(self, button="left", count=1):
        self.events.append(("click", button, count))

    def scroll(self, direction, amount=3):
        self.events.append(("scroll", direction, amount))


class FakeClip:
    def __init__(self, content="PREV", wl_copy=True):
        self.content, self.has_wl_copy, self.log = content, wl_copy, []

    def patches(self):
        def copy(text):
            self.log.append(("copy", text))
            self.content = text
            return True

        def restore(prev):
            self.log.append(("restore", prev))
            self.content = prev

        def save():
            self.log.append(("save", self.content))
            return self.content

        return [
            mock.patch.object(wl, "have_wl_copy", lambda: self.has_wl_copy),
            mock.patch.object(wl, "wl_copy", copy),
            mock.patch.object(wl, "save_clipboard", save),
            mock.patch.object(wl, "restore_clipboard", restore),
            mock.patch.object(wl.time, "sleep", lambda s: None),
        ]


def solid_png(w, h):
    return encode_rgb_png(w, h, b"\x20\x40\x60" * (w * h))


class WaylandTestCase(unittest.TestCase):
    def patch_clipboard(self, clip):
        for p in clip.patches():
            p.start()
            self.addCleanup(p.stop)


# ---------------------------------------------------------------------------
# KDE: pure helpers
# ---------------------------------------------------------------------------


class KWinParserTests(unittest.TestCase):
    RAW = json.dumps([
        {"id": KATE_ID, "pid": 4242, "resourceClass": "org.kde.kate", "caption": "Doc - Kate", "desktop": 2,
         "active": True, "minimized": False, "x": 10, "y": 20, "width": 400, "height": 300},
        {"id": "{b}", "pid": 7, "resourceClass": "firefox", "caption": "Web", "desktop": -1,
         "active": False, "minimized": True, "x": 0, "y": 0, "width": 800, "height": 600},
        {"id": "{c}", "pid": 8, "resourceClass": "dolphin", "caption": "Files", "desktop": 1,
         "active": False, "minimized": False, "onCurrentDesktop": False, "x": 0, "y": 0, "width": 0, "height": 0},
        {"pid": 9, "caption": "no id"},
        "junk",
    ])

    def test_parse_kwin_windows(self):
        wins = parse_kwin_windows(self.RAW)
        self.assertEqual([w.id for w in wins], [KATE_ID, "{b}", "{c}"])
        k, ff, fm = wins
        self.assertEqual((k.pid, k.app, k.title, k.workspace, k.focused, k.on_screen),
                         (4242, "org.kde.kate", "Doc - Kate", "2", True, True))
        self.assertEqual(k.rect.global_rect, (10.0, 20.0, 400.0, 300.0))
        self.assertEqual((k.rect.x, k.rect.y, k.rect.w, k.rect.h), (10.0, 20.0, 400.0, 300.0))
        self.assertEqual((ff.workspace, ff.on_screen, ff.focused), ("all", False, False))
        self.assertEqual((fm.on_screen, fm.rect), (False, None))  # other desktop, empty geometry

    def test_parse_kwin_windows_is_forgiving(self):
        for raw in ("", "not json", "{}", "null", None, "42"):
            self.assertEqual(parse_kwin_windows(raw), [])

    def test_desktop_bounds_from_windows(self):
        self.assertEqual(desktop_bounds_from_windows([]), (0.0, 0.0, 1920.0, 1080.0))
        self.assertEqual(desktop_bounds_from_windows([], fallback=(1280, 720)), (0.0, 0.0, 1280.0, 720.0))
        far = kate(rect=(1800, 100, 600, 400))
        left = kate(wid="{l}", rect=(-500, -50, 300, 200))
        self.assertEqual(desktop_bounds_from_windows([far, left, kate(rect=None)]), (-500.0, -50.0, 2900.0, 1130.0))

    def test_parse_kscreen_outputs(self):
        raw = json.dumps({"outputs": [
            {"name": "eDP-1", "enabled": True, "primary": True, "scale": 1.5, "pos": {"x": 0, "y": 0},
             "size": {"width": 2880, "height": 1800}},
            {"name": "HDMI-A-1", "enabled": True, "scale": 1.0, "pos": {"x": 1920, "y": -100},
             "size": {"width": 1080, "height": 1920}, "rotation": 2},
            {"name": "DP-1", "enabled": False, "pos": {"x": 5000, "y": 0}, "size": {"width": 1920, "height": 1080}},
            {"name": "bad", "enabled": True},
        ]})
        outs = parse_kscreen_outputs(raw)
        self.assertEqual([o["name"] for o in outs], ["eDP-1", "HDMI-A-1"])
        self.assertEqual((outs[0]["x"], outs[0]["y"], outs[0]["width"], outs[0]["height"]), (0, 0, 1920, 1200))
        self.assertTrue(outs[0]["primary"])
        self.assertEqual((outs[1]["x"], outs[1]["y"], outs[1]["width"], outs[1]["height"]), (1920, -100, 1920, 1080))
        self.assertEqual(kwin.box_from_outputs(outs), (0.0, -100.0, 3840.0, 1300.0))

    def test_parse_kscreen_outputs_old_format_and_junk(self):
        raw = json.dumps({"outputs": [{"name": "A", "currentModeId": "m1", "pos": {"x": 0, "y": 0},
                                       "modes": [{"id": "m1", "size": {"width": 1600, "height": 900}}]}]})
        self.assertEqual(parse_kscreen_outputs(raw)[0]["width"], 1600)
        for bad in ("", "nope", "[]", '{"outputs": 3}'):
            self.assertEqual(parse_kscreen_outputs(bad), [])
        self.assertIsNone(kwin.box_from_outputs([]))

    def test_scripts_are_generated_and_tagged(self):
        lst = build_list_script("tok1")
        self.assertIn("workspace.windowList()", lst)
        self.assertIn('"tok1"', lst)
        self.assertIn("KESSEL_KWIN", lst)
        self.assertIn("workspace.activeWindow = target", build_focus_script(KATE_ID))
        self.assertIn(json.dumps(KATE_ID), build_focus_script(KATE_ID))
        close = build_close_script(KATE_ID)
        self.assertIn("target.closeWindow()", close)
        self.assertIn("KESSEL_KWIN", close)
        self.assertIn('"tok2"', build_close_script(KATE_ID, "tok2"))
        mv = build_move_script(KATE_ID, "2", True)
        self.assertIn("target.desktops = [dest]", mv)
        self.assertIn("FOLLOW = true", mv)
        self.assertIn("FOLLOW = false", build_move_script(KATE_ID, "2"))

    def test_scripts_escape_hostile_strings(self):
        hostile = 'a"); workspace.quit(); ("' + chr(92) + chr(10) + chr(0x2028) + "'x"
        lit = json.dumps(hostile)
        self.assertEqual(json.loads(lit), hostile)
        for script, benign in (
            (build_focus_script(hostile), build_focus_script("x")),
            (build_close_script(hostile), build_close_script("x")),
            (build_move_script(hostile, hostile), build_move_script("x", "y")),
        ):
            self.assertIn(lit, script)
            self.assertNotIn(hostile, script)  # only ever present as an escaped, quoted literal
            self.assertNotIn(chr(0x2028), script)
            self.assertEqual(script.count(chr(10)), benign.count(chr(10)))  # no payload newline leaks out
        # both payload quotes are backslash-escaped, so they can never close the string early
        self.assertEqual(lit.count(chr(92) + '"'), 2)

    def test_marker_and_busctl_parsers(self):
        self.assertEqual(kwin.parse_busctl_int("i 12\n"), 12)
        self.assertEqual(kwin.parse_busctl_int("i -1"), -1)
        self.assertIsNone(kwin.parse_busctl_int("oops"))
        log = "x\nkwin_wayland: js: KESSEL_KWIN:abc:[1]\nKESSEL_KWIN:other:[2]\njs: KESSEL_KWIN:abc:[3]\n"
        self.assertEqual(kwin.extract_marker_payload(log, "abc"), "[3]")
        self.assertIsNone(kwin.extract_marker_payload(log, "zzz"))


# ---------------------------------------------------------------------------
# KDE: KWinClient transport (ephemeral scripts)
# ---------------------------------------------------------------------------


class FakeKWinBus:
    """Fake ``busctl``/``journalctl`` runner that executes the KWin scripting protocol."""

    def __init__(self, payload="[]", load_rc=0, script_id="i 9", journal=True, kscreen=None, available=True):
        self.payload, self.load_rc, self.script_id, self.journal = payload, load_rc, script_id, journal
        self.kscreen, self.available = kscreen, available
        self.calls, self.sources, self.paths, self.token = [], [], [], None
        self.loaded = set()

    def __call__(self, args, timeout):
        self.calls.append(args)
        if args[:2] == ["kscreen-doctor", "-j"]:
            return (0, self.kscreen) if self.kscreen is not None else (1, "")
        if args[0] == "busctl":
            if "status" in args:
                return (0, "") if self.available else (1, "")
            if "loadScript" in args:
                path, name = args[-2], args[-1]
                with open(path, encoding="utf-8") as f:
                    self.sources.append(f.read())
                self.paths.append(path)
                self.token = name.removeprefix("kessel_")
                if self.load_rc == 0 and not self.script_id.startswith("i -"):
                    self.loaded.add(name)
                return (self.load_rc, self.script_id)
            if "start" in args:
                return (0, "")
            if "unloadScript" in args:
                self.loaded.discard(args[-1])
                return (0, "b true")
        if args[0] == "journalctl":
            if not self.journal:
                return (0, "nothing here\n")
            return (0, f"Jan 1 kwin_wayland: js: KESSEL_KWIN:{self.token}:{self.payload}\n")
        return (1, "")


class KWinClientTests(unittest.TestCase):
    def test_script_lifecycle_and_cleanup(self):
        bus = FakeKWinBus(payload=TestKdeRig.LIST_JSON)
        client = KWinClient(runner=bus)
        wins = client.list_windows()
        self.assertEqual([w.id for w in wins], [KATE_ID])
        flat = [" ".join(a) for a in bus.calls if a[0] == "busctl"]
        self.assertTrue(any("loadScript ss" in c for c in flat))
        self.assertTrue(any(c.endswith(" start") for c in flat))
        self.assertTrue(any("unloadScript s kessel_" in c for c in flat))
        self.assertEqual(bus.loaded, set())            # unloaded
        self.assertFalse(os.path.exists(bus.paths[0]))  # temp file deleted
        self.assertIn("workspace.windowList()", bus.sources[0])
        self.assertIn(f'"{bus.token}"', bus.sources[0])
        self.assertTrue(all(a[:2] == ["busctl", "--user"] or a[0] in ("journalctl", "kscreen-doctor") for a in bus.calls))

    def test_unload_and_delete_even_when_script_never_answers(self):
        bus = FakeKWinBus(journal=False)
        client = KWinClient(runner=bus, timeout=0.05)
        res = client.focus_window(KATE_ID)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, "focus_failed")
        self.assertEqual(bus.loaded, set())
        self.assertFalse(os.path.exists(bus.paths[0]))
        with self.assertRaises(KWinError):
            client.list_windows()

    def test_load_refused(self):
        bus = FakeKWinBus(script_id="i -1")
        client = KWinClient(runner=bus)
        self.assertEqual(client.move_window(KATE_ID, "2").code, "move_failed")
        self.assertEqual(bus.loaded, set())
        self.assertFalse(os.path.exists(bus.paths[0]))
        self.assertFalse(any("unloadScript" in a for a in bus.calls))  # nothing was loaded

    def test_focus_and_move_results(self):
        bus = FakeKWinBus(payload='{"ok": true}')
        client = KWinClient(runner=bus)
        self.assertTrue(client.focus_window(KATE_ID).ok)
        res = client.move_window(KATE_ID, "Work", follow=True)
        self.assertTrue(res.ok)
        self.assertIn('"Work"', bus.sources[-1])
        self.assertIn("FOLLOW = true", bus.sources[-1])
        res = client.close_window(KATE_ID)
        self.assertTrue(res.ok)
        self.assertEqual((res.action, res.path), ("close_window", "kwin_script"))
        self.assertIn("target.closeWindow()", bus.sources[-1])
        self.assertIn(json.dumps(KATE_ID), bus.sources[-1])
        bus.payload = '{"ok": false, "error": "not_found"}'
        self.assertEqual(client.focus_window("{x}").code, "window_not_found")
        self.assertEqual(client.close_window("{x}").code, "window_not_found")
        bus.payload = '{"ok": false, "error": "no_such_desktop"}'
        res = client.move_window(KATE_ID, "99")
        self.assertEqual(res.code, "move_failed")
        self.assertIn("no_such_desktop", res.message)
        bus.payload = "garbage"
        self.assertEqual(client.focus_window(KATE_ID).code, "focus_failed")
        self.assertEqual(client.close_window(KATE_ID).code, "close_failed")

    def test_script_runner_injection_and_active_window(self):
        seen = []
        client = KWinClient(script_runner=lambda src, tok: seen.append((src, tok)) or TestKdeRig.LIST_JSON)
        self.assertEqual(client.active_window().id, KATE_ID)
        self.assertEqual(seen[0][1] in seen[0][0], True)

    def test_is_available(self):
        self.assertTrue(KWinClient(runner=FakeKWinBus()).is_available()[0])
        ok, detail = KWinClient(runner=FakeKWinBus(available=False)).is_available()
        self.assertFalse(ok)
        self.assertIn("org.kde.KWin", detail)

    def test_desktop_box_from_kscreen_then_windows_then_default(self):
        raw = json.dumps({"outputs": [
            {"name": "A", "enabled": True, "scale": 1, "pos": {"x": 0, "y": 0}, "size": {"width": 1920, "height": 1080}},
            {"name": "B", "enabled": True, "scale": 1, "pos": {"x": -1280, "y": 0}, "size": {"width": 1280, "height": 1024}},
        ]})
        self.assertEqual(KWinClient(runner=FakeKWinBus(kscreen=raw)).desktop_box(), (-1280.0, 0.0, 3200.0, 1080.0))
        bus = FakeKWinBus(payload=json.dumps([{"id": "w", "width": 500, "height": 400, "x": 2000, "y": 0}]))
        self.assertEqual(KWinClient(runner=bus).desktop_box(), (0.0, 0.0, 2500.0, 1080.0))
        bus = FakeKWinBus(journal=False)
        self.assertEqual(KWinClient(runner=bus, timeout=0.05).desktop_box(), (0.0, 0.0, 1920.0, 1080.0))


# ---------------------------------------------------------------------------
# KDE driver + engine
# ---------------------------------------------------------------------------


class FakeKWin:
    def __init__(self, windows=None, box=BOX, available=True, active_error=False):
        self.windows = windows if windows is not None else [kate()]
        self.box, self.available, self.active_error = box, available, active_error
        self.focused, self.moved, self.closed = [], [], []

    def is_available(self):
        return (True, "org.kde.KWin reachable on the session bus") if self.available else (
            False, "org.kde.KWin is not on the session bus")

    def list_windows(self):
        if not self.available:
            raise KWinError("no KWin")
        return list(self.windows)

    def active_window(self):
        if self.active_error:
            raise KWinError("no KWin")
        return next((w for w in self.list_windows() if w.focused), None)

    def focus_window(self, window_id):
        self.focused.append(window_id)
        return ActionResult(True, "focus_window", message=f"Focused {window_id}")

    def move_window(self, window_id, workspace, follow=False):
        self.moved.append((window_id, workspace, follow))
        return ActionResult(True, "move_window", message=f"Moved {window_id} to workspace {workspace}")

    def close_window(self, window_id):
        self.closed.append(window_id)
        return ActionResult(True, "close_window", path="kwin_script", message=f"Closed {window_id}")

    def desktop_box(self):
        return self.box


class TestKdeRig(WaylandTestCase):
    LIST_JSON = json.dumps([{"id": KATE_ID, "pid": 4242, "resourceClass": "org.kde.kate", "caption": "Doc - Kate",
                             "desktop": 1, "active": True, "minimized": False, "x": 100, "y": 50,
                             "width": 400, "height": 300}])

    def rig(self, *, windows=None, box=BOX, editable=True, focused=True, atspi_pid=4242, clip="PREV",
            wl_copy=True, focus_on_grab=False, ascii_fails=False, capture=None, deny=False):
        self.fk = FakeKWin(windows=windows, box=box)
        self.fa = FakeAtspi(editable=editable, focused=focused, pid=atspi_pid, focus_on_grab=focus_on_grab)
        self.clip = FakeClip(clip, wl_copy)
        self.patch_clipboard(self.clip)
        self.kb = FakeKeyboard(self.fa, self.clip, ascii_fails=ascii_fails, deny=deny)
        self.ptr = FakePointer(deny=deny)
        self.shots = []
        self.driver = KdeWaylandDriver(
            kwin=self.fk, atspi=self.fa, mpris=FakeMpris(), abs_pointer_factory=self.ptr,
            keyboard_factory=self.kb,
            capture_runner=capture or (lambda: self.shots.append(1) or solid_png(int(box[2]), int(box[3]))),
        )
        self.engine = KesselEngine(self.driver)
        return self.engine


class KdeWindowTests(TestKdeRig):
    def test_identity_and_aliases(self):
        self.assertEqual(KdeWaylandDriver.name, "kde_wayland")
        for alias in ("kde", "plasma", "kwin", "kde_wayland"):
            driver = make_driver(alias)
            self.assertIsInstance(driver, KdeWaylandDriver)

    def test_list_focus_move(self):
        engine = self.rig(windows=[kate(), kate(wid="{b}", title="Other", focused=False)])
        self.assertEqual([w.id for w in engine.list_windows()], [KATE_ID, "{b}"])
        self.assertTrue(engine.focus_window("Other").ok)
        self.assertEqual(self.fk.focused, ["{b}"])
        res = engine.move_window("Doc", "3", follow=True)
        self.assertTrue(res.ok)
        self.assertEqual(self.fk.moved, [(KATE_ID, "3", True)])
        self.assertEqual(engine.focus_window("nothing").code, "window_not_found")

    def test_list_falls_back_to_atspi_when_kwin_is_gone(self):
        engine = self.rig()
        self.fk.available = False
        wins = engine.list_windows()
        self.assertEqual([w.id for w in wins], [ATSPI_WIN_ID])

    def test_inspect_maps_window_id_and_global_rects(self):
        engine = self.rig()
        snap = engine.inspect()  # focused window comes from KWin
        self.assertEqual(snap.window.id, KATE_ID)
        self.assertEqual(len(snap.elements), 2)
        self.assertTrue(all(e.attributes["window_id"] == KATE_ID for e in snap.elements))
        self.assertEqual(snap.elements[0].rect.global_rect, (110.0, 70.0, 80.0, 30.0))

    def test_inspect_without_window(self):
        engine = self.rig(windows=[kate(focused=False)])
        self.assertEqual(self.driver.inspect().note, "no focused window")
        self.fk.active_error = True
        self.assertIn("KWin unavailable", self.driver.inspect().note)

    def test_press(self):
        engine = self.rig()
        engine.inspect()
        res = engine.press(0)
        self.assertTrue(res.ok)
        self.assertEqual(res.path, "atspi_action")
        self.assertIn((BUTTON, A + "Action", "DoAction"), self.fa.calls)
        self.assertEqual(self.kb.events, [])

    def test_close_window_uses_native_kwin(self):
        engine = self.rig()
        res = engine.close_window("Doc")
        self.assertTrue(res.ok)
        self.assertEqual(res.path, "kwin_script")
        self.assertEqual(self.fk.closed, [KATE_ID])
        self.assertEqual((self.fk.focused, self.kb.events), ([], []))

    def test_page_texts_and_verify_fresh_forward_to_atspi(self):
        self.rig()
        win = kate()
        self.fa.page_texts_result = ["No Git", "Settings"]
        self.assertEqual(self.engine.page_texts(win), ["No Git", "Settings"])
        self.assertEqual(self.fa.page_texts_calls, [win])
        element = Element(0, "button", "OK", native_ref=BUTTON)
        self.fa.fresh_result = (False, "element moved")
        self.assertEqual(self.driver.verify_element_fresh(element), (False, "element moved"))
        self.assertEqual(self.fa.fresh_calls, [element])
        self.fa.fresh_result = (True, "")
        self.assertEqual(self.driver.verify_element_fresh(element), (True, ""))

    def test_dialog_and_focus_helpers_forward_to_atspi(self):
        self.rig()
        win = kate()
        with mock.patch.object(kde_driver, "select_all_keys", return_value=("ctrl+e", "")) as sel, \
                mock.patch.object(kde_driver, "non_text_focus", return_value=("button", "OK")) as non_text, \
                mock.patch.object(kde_driver, "read_dialog", return_value=(["OK"], True, ["¿Seguro?"])) as dialog:
            self.assertEqual(self.engine.select_all_keys(win), ("ctrl+e", ""))
            self.assertEqual(self.driver.non_text_focus(win), ("button", "OK"))
            self.assertEqual(self.engine.dialog_texts(win), ["¿Seguro?"])
        sel.assert_called_once_with(self.fa, win)
        non_text.assert_called_once_with(self.fa, win)
        dialog.assert_called_once_with(self.fa, win)

    def test_media_passthrough(self):
        self.rig()
        self.assertEqual(self.driver.media_status(), [])
        self.assertEqual(self.driver.media_control("play").message, "play")


class KdeFillTests(TestKdeRig):
    def test_fill_background_editable_text(self):
        engine = self.rig()
        engine.inspect()
        res = engine.fill(1,"¡Hola ñandú!")
        self.assertTrue(res.ok, res.message)
        self.assertEqual((res.path, res.delivery_mode, res.readback), ("atspi_editable_text", "background", "¡Hola ñandú!"))
        self.assertEqual((self.kb.events, self.clip.log, self.fk.focused, self.kb.opened), ([], [], [], 0))

    def test_fill_background_rejected_when_widget_needs_keys(self):
        engine = self.rig(editable=False)
        engine.inspect()
        res = engine.fill(1,"hola")
        self.assertEqual(res.code, "foreground_required")
        self.assertEqual((self.kb.events, self.kb.opened), ([], 0))

    def test_fill_foreground_ascii_types_with_verified_focus(self):
        engine = self.rig(editable=False)
        engine.inspect()
        res = engine.fill(1,"hello world", delivery_mode="foreground", submit=True)
        self.assertTrue(res.ok, res.message)
        self.assertEqual((res.path, res.verified, res.readback), ("uinput", True, "hello world"))
        self.assertEqual(self.kb.events, [("combo", "ctrl+a"), ("combo", "backspace"), ("type", "hello world"),
                                          ("combo", "enter")])
        self.assertEqual(self.clip.log, [])
        self.assertEqual((self.kb.opened, self.kb.closed), (2, 2))  # ephemeral devices, always closed

    def test_fill_foreground_raises_window_and_grabs_focus_first(self):
        engine = self.rig(editable=False, focused=False, focus_on_grab=True)
        engine.inspect()
        res = engine.fill(1,"abc", delivery_mode="foreground")
        self.assertTrue(res.ok, res.message)
        self.assertEqual(self.fk.focused, [KATE_ID])
        self.assertIn((FIELD, A + "Component", "GrabFocus"), self.fa.calls)

    def test_fill_foreground_unicode_pastes_and_restores_clipboard(self):
        engine = self.rig(editable=False)
        engine.inspect()
        res = engine.fill(1,"¡Hola ñandú!", delivery_mode="foreground")
        self.assertTrue(res.ok, res.message)
        self.assertEqual((res.path, res.readback), ("wl_paste", "¡Hola ñandú!"))
        self.assertEqual(self.kb.events, [("combo", "ctrl+a"), ("combo", "backspace"), ("combo", "ctrl+v")])
        self.assertEqual(self.clip.log, [("save", "PREV"), ("copy", "¡Hola ñandú!"), ("restore", "PREV")])
        self.assertEqual(self.clip.content, "PREV")

    def test_fill_foreground_multiline_pastes(self):
        engine = self.rig(editable=False)
        engine.inspect()
        res = engine.fill(1,"uno\ndos", delivery_mode="foreground")
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.path, "wl_paste")
        self.assertNotIn(("combo", "enter"), self.kb.events)

    def test_fill_unicode_without_wl_copy_touches_nothing(self):
        engine = self.rig(editable=False, wl_copy=False)
        engine.inspect()
        res = engine.fill(1,"¡Hola!", delivery_mode="foreground")
        self.assertEqual(res.code, "paste_failed")
        self.assertEqual((self.kb.events, self.kb.opened), ([], 0))
        res = engine.fill(1,"plain", delivery_mode="foreground")  # ASCII still works without wl-copy
        self.assertTrue(res.ok)

    def test_fill_without_focus_sends_zero_keys(self):
        engine = self.rig(editable=False, focused=False)
        engine.inspect()
        res = engine.fill(1,"hola", delivery_mode="foreground")
        self.assertEqual(res.code, "focus_failed")
        self.assertEqual((self.kb.events, self.kb.opened), ([], 0))

    def test_fill_refuses_when_another_window_is_active(self):
        engine = self.rig(editable=False, atspi_pid=999)  # AT-SPI says FOCUSED but KWin's active window is another pid
        engine.inspect()
        res = engine.fill(1,"hola", delivery_mode="foreground")
        self.assertEqual(res.code, "focus_failed")
        self.assertEqual(self.kb.events, [])
        engine = self.rig(editable=False, windows=[kate(title="Different title", focused=True)])
        engine.inspect()
        self.assertEqual(engine.fill(1,"hola", delivery_mode="foreground").code, "focus_failed")
        self.assertEqual(self.kb.events, [])

    def test_fill_background_with_submit_needs_foreground(self):
        engine = self.rig()
        engine.inspect()
        res = engine.fill(1,"query", submit=True, confirmed=True)
        self.assertEqual(res.code, "foreground_required")
        self.assertTrue(res.verified)
        res = engine.fill(1,"query", submit=True, confirmed=True, delivery_mode="foreground")
        self.assertTrue(res.ok, res.message)
        self.assertEqual(self.kb.events, [("combo", "enter")])

    def test_fill_submit_without_focus_does_not_send_enter(self):
        engine = self.rig()
        engine.inspect()
        self.fa.focused = False
        res = engine.fill(1,"query", submit=True, confirmed=True, delivery_mode="foreground")
        self.assertEqual(res.code, "focus_failed")
        self.assertEqual(self.kb.events, [])

    def test_fill_uinput_denied(self):
        engine = self.rig(editable=False, deny=True)
        engine.inspect()
        res = engine.fill(1,"hola", delivery_mode="foreground")
        self.assertEqual(res.code, "uinput_unavailable")

    def test_fill_not_verified_when_field_does_not_change(self):
        engine = self.rig(editable=False)
        engine.inspect()
        self.kb.type_ascii = lambda text: self.kb.events.append(("type", text))  # swallowed by the app
        res = engine.fill(1,"hola", delivery_mode="foreground")
        self.assertFalse(res.ok)
        self.assertEqual((res.code, res.effect), ("not_verified", "suspected_noop"))

    def test_fill_lost_clear_is_not_reported_as_written(self):
        engine = self.rig(editable=False)
        engine.inspect()
        self.fa.text = "viejo "
        send = self.kb.send_combo
        self.kb.send_combo = lambda combo: None if combo == "backspace" else send(combo)
        with mock.patch.object(wl, "PASTE_POLL", 0.02):
            res = engine.fill(1, "hola", delivery_mode="foreground")
        self.assertFalse(res.ok)
        self.assertEqual((res.code, res.effect, res.readback), ("not_verified", "suspected_noop", "viejo hola"))

    def test_fill_lost_keys_with_old_text_containing_target_is_not_written(self):
        engine = self.rig(editable=False)
        engine.inspect()
        self.fa.text = "hola mundo"
        self.kb.send_combo = lambda combo: self.kb.events.append(("combo", combo))
        self.kb.type_ascii = lambda text: self.kb.events.append(("type", text))
        with mock.patch.object(wl, "PASTE_POLL", 0.02):
            res = engine.fill(1, "hola", delivery_mode="foreground")
        self.assertFalse(res.ok)
        self.assertEqual((res.code, res.readback), ("not_verified", "hola mundo"))

    def test_fill_invisible_editor_marker_does_not_count_as_text(self):
        engine = self.rig(editable=False)
        engine.inspect()
        self.fa.text = "\ufeff"  # rich editors keep their zero-width marker after clearing
        self.kb.send_combo = lambda combo: self.kb.events.append(("combo", combo))
        with mock.patch.object(wl, "PASTE_POLL", 0.02):
            res = engine.fill(1, "", delivery_mode="foreground")
        self.assertTrue(res.ok, res.message)
        self.assertEqual((res.verified, res.readback), (True, "\ufeff"))


class KdeRawInputTests(TestKdeRig):
    def test_background_is_rejected_everywhere(self):
        engine = self.rig()
        self.assertEqual(engine.click_xy(10, 10).code, "foreground_required")
        self.assertEqual(engine.scroll("down").code, "foreground_required")
        self.assertEqual(engine.keys("ctrl+s").code, "foreground_required")
        self.assertEqual(engine.type_text("hola").code, "foreground_required")
        self.assertEqual(self.driver.click_xy(1, 1, delivery_mode="background").code, "foreground_required")
        self.assertEqual(self.driver.scroll("up", delivery_mode="background").code, "foreground_required")
        self.assertEqual((self.ptr.opened, self.kb.opened), (0, 0))

    def test_click_xy_uses_the_desktop_box(self):
        engine = self.rig(box=WIDE_BOX)
        res = engine.click_xy(-1500.5, 200, button="right", click_count=2, delivery_mode="foreground")
        self.assertTrue(res.ok, res.message)
        self.assertEqual(self.ptr.events, [("move_abs", -1500.5, 200, 3840.0, 1080.0, -1920.0, 0.0),
                                           ("click", "right", 2)])
        self.assertEqual((self.ptr.opened, self.ptr.closed), (1, 1))
        self.assertEqual(engine.click_xy(1, 1, button="side", delivery_mode="foreground").code, "invalid_button")

    def test_scroll(self):
        engine = self.rig()
        self.assertTrue(engine.scroll("down", 5, x=200, y=100, delivery_mode="foreground").ok)
        self.assertTrue(engine.scroll("left", 1, delivery_mode="foreground").ok)
        self.assertEqual(self.ptr.events, [("move_abs", 200, 100, 800.0, 600.0, 0.0, 0.0), ("scroll", "down", 5),
                                           ("scroll", "left", 1)])
        self.assertEqual(engine.scroll("sideways", delivery_mode="foreground").code, "invalid_direction")

    def test_pointer_failures(self):
        engine = self.rig(deny=True)
        self.assertEqual(engine.click_xy(1, 1, delivery_mode="foreground").code, "uinput_unavailable")
        self.assertEqual(engine.scroll("up", delivery_mode="foreground").code, "uinput_unavailable")
        engine = self.rig(box=(0.0, 0.0, 0.0, 0.0))
        self.assertEqual(self.driver.click_xy(1, 1, delivery_mode="foreground").ok, True)  # fake pointer accepts it

    def test_keys(self):
        engine = self.rig()
        res = engine.keys("ctrl+shift+t", delivery_mode="foreground")
        self.assertTrue(res.ok)
        self.assertEqual((res.path, self.kb.events), ("uinput", [("combo", "ctrl+shift+t")]))
        bad = engine.keys("ctrl+", delivery_mode="foreground")
        self.assertEqual(bad.code, "invalid_combo")
        self.assertEqual(len(self.kb.events), 1)

    def test_type_text(self):
        engine = self.rig()
        res = engine.type_text("Hello, World!", delivery_mode="foreground")
        self.assertTrue(res.ok)
        self.assertEqual((res.path, self.kb.events), ("uinput", [("type", "Hello, World!")]))
        res = engine.type_text("ñandú\nlínea 2", delivery_mode="foreground")
        self.assertEqual(res.path, "wl_paste")
        self.assertEqual(self.clip.log, [("save", "PREV"), ("copy", "ñandú\nlínea 2"), ("restore", "PREV")])
        self.assertEqual(self.kb.events[-1], ("combo", "ctrl+v"))

    def test_type_text_edge_cases(self):
        engine = self.rig(wl_copy=False)
        self.assertTrue(engine.type_text("", delivery_mode="foreground").ok)
        self.assertEqual(engine.type_text("ñ", delivery_mode="foreground").code, "type_failed")
        self.assertEqual(self.kb.events, [])


class KdeCaptureTests(TestKdeRig):
    def test_crops_to_window_with_origin_and_som(self):
        crops = []

        def fake_crop(png, l, t, r, b):
            crops.append((l, t, r, b))
            return solid_png(r - l, b - t)

        engine = self.rig()
        with mock.patch.object(wl, "crop_png", fake_crop):
            snap = engine.capture_visual("Doc")
        self.assertEqual(crops, [(100, 50, 500, 350)])
        self.assertEqual((snap.width, snap.height), (400, 300))
        self.assertEqual(png_size(__import__("base64").b64decode(snap.image_b64)), (400, 300))
        self.assertIn("origin=100,50; size=400x300", snap.note)
        self.assertIn("1 PNG px = 1 logical px; global = origin + pixel", snap.note)
        self.assertEqual(snap.mode, "som")
        self.assertEqual(len(snap.elements), 2)
        self.assertEqual(self.shots, [1])

    def test_without_som_is_plain_vision(self):
        engine = self.rig()
        with mock.patch.object(wl, "crop_png", lambda png, l, t, r, b: solid_png(r - l, b - t)):
            snap = engine.capture_visual("Doc", annotate_som=False)
        self.assertEqual((snap.mode, snap.elements), ("vision", []))

    def test_hidpi_scale_maps_logical_to_physical_pixels(self):
        crops = []
        engine = self.rig(capture=lambda: solid_png(1600, 1200))  # 2x physical for an 800x600 logical desktop
        with mock.patch.object(wl, "crop_png", lambda png, l, t, r, b: crops.append((l, t, r, b)) or solid_png(r - l, b - t)), \
                mock.patch.object(som, "Image", None):  # no Pillow: not resized, and the note says so
            snap = engine.capture_visual("Doc", annotate_som=False)
        self.assertEqual(crops, [(200, 100, 1000, 700)])
        self.assertIn("physical px (not resized)", snap.note)
        self.assertIn("multiply image coordinates by 0.5000", snap.note)

    def test_without_pillow_returns_whole_desktop(self):
        engine = self.rig()
        with mock.patch.object(wl, "Image", None):
            snap = engine.capture_visual("Doc", annotate_som=False)
        self.assertIn("Pillow missing", snap.note)
        self.assertIn("origin=0,0; size=800x600", snap.note)
        self.assertEqual((snap.width, snap.height), (800, 600))

    def test_whole_desktop_when_no_window(self):
        engine = self.rig(box=WIDE_BOX, capture=lambda: solid_png(96, 54))
        snap = self.driver.capture_visual(None)
        self.assertIn("origin=-1920,0; size=3840x1080", snap.note)
        self.assertIsNotNone(snap.image_b64)

    def test_refuses_window_that_is_not_on_screen(self):
        engine = self.rig(windows=[kate(on_screen=False)])
        snap = engine.capture_visual("Doc")
        self.assertIsNone(snap.image_b64)
        self.assertIn("not capturing", snap.note)
        self.assertEqual(self.shots, [])  # the capture tool never ran

    def test_window_outside_desktop(self):
        engine = self.rig(windows=[kate(rect=(5000, 5000, 100, 100))])
        snap = engine.capture_visual("Doc")
        self.assertIsNone(snap.image_b64)
        self.assertIn("outside the desktop", snap.note)

    def test_capture_tool_failures(self):
        def boom():
            raise wl.CaptureError("spectacle is not installed")

        engine = self.rig(capture=boom)
        snap = engine.capture_visual("Doc")
        self.assertIsNone(snap.image_b64)
        self.assertIn("spectacle is not installed", snap.note)
        engine = self.rig(capture=lambda: b"not a png")
        self.assertIn("did not return a PNG", engine.capture_visual("Doc").note)

    def test_spectacle_command_line(self):
        with mock.patch.object(wl, "run_binary", return_value=solid_png(2, 2)) as run_binary:
            self.assertEqual(png_size(kde_driver.spectacle_capture()), (2, 2))
        self.assertEqual(run_binary.call_args[0][0], ["spectacle", "-b", "-n", "-f", "-o", "-"])
        with mock.patch.object(wl, "run_binary", return_value=None):
            with self.assertRaises(wl.CaptureError):
                kde_driver.spectacle_capture()


class KdeDoctorTests(TestKdeRig):
    def test_doctor_checks_and_requirements(self):
        self.rig()
        with mock.patch.object(kde_driver.shutil, "which", return_value="/usr/bin/spectacle"):
            checks = self.driver.doctor()
        self.assertEqual([c.name for c in checks],
                         ["kwin_dbus", "atspi_bus", "accessibility_env", "uinput_access", "spectacle", "pillow"])
        self.assertEqual([c.required for c in checks], [True, True, False, False, False, False])
        self.assertTrue(checks[0].ok and checks[1].ok and checks[4].ok)

    def test_doctor_fails_without_kwin_and_survives_crashes(self):
        self.rig()
        self.fk.available = False
        self.fa.available = False
        with mock.patch.object(kde_driver.shutil, "which", return_value=None):
            checks = {c.name: c for c in self.driver.doctor()}
        self.assertFalse(checks["kwin_dbus"].ok)
        self.assertFalse(checks["atspi_bus"].ok)
        self.assertFalse(checks["spectacle"].ok)
        self.assertFalse(checks["spectacle"].required)
        self.assertIn("2 required check(s) failed", format_doctor(list(checks.values())))
        self.fa.is_available = mock.Mock(side_effect=RuntimeError("boom"))
        crashed = [c for c in self.driver.doctor() if c.name == "atspi_bus"]
        self.assertIn("check crashed", crashed[0].detail)
        self.assertTrue(crashed[0].required)


# ---------------------------------------------------------------------------
# GNOME: pure helpers
# ---------------------------------------------------------------------------

WC_LIST = json.dumps([
    {"id": 1001, "pid": 4242, "wm_class": "org.gnome.TextEditor", "title": "Doc - Text Editor", "workspace": 0,
     "focus": True, "in_current_workspace": True, "x": 100, "y": 50, "width": 400, "height": 300},
    {"id": 1002, "pid": 7, "wm_class": "firefox", "title": "Web", "workspace": 2, "focus": False,
     "in_current_workspace": False, "x": 0, "y": 0, "width": 0, "height": 0},
    {"pid": 1}, "junk",
])


def current_state(second_scale=2.0, transform=0):
    def monitor(conn, w, h):
        return [[conn, "V", "P", "S"], [
            ["800x600@60", 800, 600, 60.0, 1.0, [1.0], {}],
            [f"{w}x{h}@60", w, h, 60.0, 1.0, [1.0, 2.0], {"is-current": {"type": "b", "data": True}}],
        ], {}]

    return [7,
            [monitor("eDP-1", 1920, 1080), monitor("DP-1", 3840, 2160)],
            [[0, 0, 1.0, 0, True, [["eDP-1", "V", "P", "S"]], {}],
             [1920, 0, second_scale, transform, False, [["DP-1", "V", "P", "S"]], {}]],
            {}]


class MutterParserTests(unittest.TestCase):
    def test_parse_window_calls_list(self):
        wins = parse_window_calls_list(WC_LIST)
        self.assertEqual([w.id for w in wins], ["1001", "1002"])
        a, b = wins
        self.assertEqual((a.pid, a.app, a.title, a.workspace, a.focused, a.on_screen),
                         (4242, "org.gnome.TextEditor", "Doc - Text Editor", "1", True, True))
        self.assertEqual(a.rect.global_rect, (100.0, 50.0, 400.0, 300.0))
        self.assertEqual((b.workspace, b.on_screen, b.rect), ("3", False, None))
        for raw in ("", "nope", "{}", None, "7"):
            self.assertEqual(parse_window_calls_list(raw), [])

    def test_parse_mutter_monitors_from_get_current_state(self):
        self.assertEqual(parse_mutter_monitors(current_state()), (0.0, 0.0, 3840.0, 1080.0))
        # a rotated second monitor: 3840x2160 -> 2160x3840 -> /2 = 1080x1920
        self.assertEqual(parse_mutter_monitors(current_state(2.0, 1)), (0.0, 0.0, 3000.0, 1920.0))

    def test_parse_mutter_monitors_from_plain_rects_and_fallback(self):
        self.assertEqual(parse_mutter_monitors([{"x": -1280, "y": 0, "width": 1280, "height": 1024},
                                                {"x": 0, "y": 0, "width": 1920, "height": 1080}]),
                         (-1280.0, 0.0, 3200.0, 1080.0))
        for bad in (None, [], {}, "x", [1, 2], [1, [], [], {}], [{"width": 0, "height": 0}]):
            self.assertEqual(parse_mutter_monitors(bad), (0.0, 0.0, 1920.0, 1080.0))

    def test_parse_mutter_monitors_without_current_flag_uses_first_listed_mode(self):
        state = current_state()
        for mon in state[1]:
            for mode in mon[1]:
                mode[6] = {}
        # no mode is flagged current: the first listed one (800x600) is used for both monitors
        self.assertEqual(parse_mutter_monitors(state), (0.0, 0.0, 1920.0 + 400.0, 600.0))


# ---------------------------------------------------------------------------
# GNOME: MutterClient (with / without window-calls)
# ---------------------------------------------------------------------------


class FakeShellBus:
    def __init__(self, window_calls=True, windows_json=WC_LIST, state=None, fail=()):
        self.window_calls, self.windows_json, self.state, self.fail = window_calls, windows_json, state, set(fail)
        self.calls = []

    def __call__(self, args, timeout):
        self.calls.append(args)
        text = " ".join(args)
        if "introspect" in args:
            return (0, "NAME TYPE\n org.gnome.Shell.Extensions.Windows interface\n") if self.window_calls else (1, "")
        for method in self.fail:
            if f" {method}" in text:
                return (1, "")
        if " List" in text:
            return (0, json.dumps({"type": "s", "data": [self.windows_json]}))
        if " Activate" in text or " MoveToWorkspace" in text or " Close" in text:
            return (0, "")
        if "GetCurrentState" in text:
            return (0, json.dumps({"type": "(ua(...))", "data": self.state})) if self.state else (1, "")
        return (1, "")


class MutterClientTests(unittest.TestCase):
    def test_probe_is_cached(self):
        bus = FakeShellBus()
        client = MutterClient(runner=bus)
        self.assertTrue(client.has_window_calls())
        self.assertTrue(client.has_window_calls())
        self.assertEqual(sum("introspect" in a for a in bus.calls), 1)
        bus = FakeShellBus(window_calls=False)
        client = MutterClient(runner=bus)
        self.assertFalse(client.has_window_calls() or client.has_window_calls())
        self.assertEqual(len(bus.calls), 1)

    def test_with_window_calls_lists_focuses_and_moves(self):
        bus = FakeShellBus()
        client = MutterClient(runner=bus)
        atspi = FakeAtspi()
        wins = client.list_windows(atspi)
        self.assertEqual([w.id for w in wins], ["1001", "1002"])  # opaque windows too, AT-SPI not used
        self.assertEqual(atspi.calls, [])
        res = client.focus_window("1002", atspi)
        self.assertTrue(res.ok)
        self.assertEqual(res.path, "window_calls")
        self.assertIn("busctl --user --json=short call org.gnome.Shell /org/gnome/Shell/Extensions/Windows "
                      "org.gnome.Shell.Extensions.Windows Activate u 1002", [" ".join(a) for a in bus.calls])
        res = client.move_window("1001", "3", follow=True)
        self.assertTrue(res.ok)
        self.assertIn("follow is not supported", res.message)
        self.assertTrue(any(" ".join(a).endswith("Windows MoveToWorkspace uu 1001 2") for a in bus.calls))

    def test_close_window_with_and_without_extension(self):
        bus = FakeShellBus()
        client = MutterClient(runner=bus)
        res = client.close_window("1001")
        self.assertTrue(res.ok)
        self.assertEqual((res.action, res.path), ("close_window", "window_calls"))
        self.assertIn("busctl --user --json=short call org.gnome.Shell /org/gnome/Shell/Extensions/Windows "
                      "org.gnome.Shell.Extensions.Windows Close u 1001", [" ".join(a) for a in bus.calls])
        self.assertEqual(client.close_window("abc").code, "close_failed")
        failed = MutterClient(runner=FakeShellBus(fail=("Close",)))
        self.assertEqual(failed.close_window("1001").code, "close_failed")
        no_ext = MutterClient(runner=FakeShellBus(window_calls=False))
        res = no_ext.close_window("1001")
        self.assertEqual(res.code, "extension_required")
        self.assertIn("window-calls", res.message)

    def test_window_calls_failures(self):
        client = MutterClient(runner=FakeShellBus(fail=("Activate", "MoveToWorkspace")))
        self.assertEqual(client.focus_window("1001", FakeAtspi()).code, "focus_failed")
        self.assertEqual(client.move_window("1001", "2").code, "move_failed")
        self.assertEqual(client.move_window("abc", "2").code, "move_failed")
        self.assertEqual(client.move_window("1001", "0").code, "move_failed")
        self.assertEqual(client.move_window("1001", "Work").code, "move_failed")

    def test_list_falls_back_to_atspi_if_extension_call_breaks(self):
        client = MutterClient(runner=FakeShellBus(fail=("List",)))
        atspi = FakeAtspi()
        self.assertEqual([w.id for w in client.list_windows(atspi)], [ATSPI_WIN_ID])

    def test_zero_setup_mode(self):
        bus = FakeShellBus(window_calls=False)
        client = MutterClient(runner=bus)
        atspi = FakeAtspi()
        self.assertEqual([w.id for w in client.list_windows(atspi)], [ATSPI_WIN_ID])
        res = client.focus_window(ATSPI_WIN_ID, atspi)
        self.assertTrue(res.ok)
        self.assertEqual(res.path, "atspi_grab_focus")
        self.assertIn((WINDOW, A + "Component", "GrabFocus"), atspi.calls)
        res = client.move_window(ATSPI_WIN_ID, "2")
        self.assertEqual(res.code, "extension_required")
        self.assertIn("window-calls", res.message)
        res = client.focus_window("1001", atspi)  # a numeric (extension) id with no extension
        self.assertEqual(res.code, "extension_required")
        self.assertIn("window-calls", res.message)
        self.assertFalse(any("Activate" in " ".join(a) for a in bus.calls))

    def test_zero_setup_grab_focus_refused(self):
        atspi = FakeAtspi()
        atspi.call = mock.Mock(side_effect=RuntimeError("no Component"))
        res = MutterClient(runner=FakeShellBus(window_calls=False)).focus_window(ATSPI_WIN_ID, atspi)
        self.assertEqual(res.code, "focus_failed")

    def test_desktop_box(self):
        self.assertEqual(MutterClient(runner=FakeShellBus(state=current_state())).desktop_box(), (0.0, 0.0, 3840.0, 1080.0))
        self.assertEqual(MutterClient(runner=FakeShellBus()).desktop_box(), (0.0, 0.0, 1920.0, 1080.0))


# ---------------------------------------------------------------------------
# GNOME driver + engine
# ---------------------------------------------------------------------------


class TestGnomeRig(WaylandTestCase):
    def rig(self, *, window_calls=False, box_state=None, editable=True, focused=True, atspi_pid=4242,
            clip="PREV", wl_copy=True, capture=None, windows_json=None, atspi_windows=None):
        self.bus = FakeShellBus(window_calls=window_calls, state=box_state or current_state(),
                                windows_json=windows_json or WC_LIST)
        self.fa = FakeAtspi(editable=editable, focused=focused, pid=atspi_pid, title="Doc - Text Editor",
                            windows=atspi_windows)
        self.clip = FakeClip(clip, wl_copy)
        self.patch_clipboard(self.clip)
        self.kb = FakeKeyboard(self.fa, self.clip)
        self.ptr = FakePointer()
        self.shots = []
        self.driver = GnomeWaylandDriver(
            mutter=MutterClient(runner=self.bus), atspi=self.fa, mpris=FakeMpris(),
            abs_pointer_factory=self.ptr, keyboard_factory=self.kb,
            capture_runner=capture or (lambda: self.shots.append(1) or solid_png(96, 54)),
        )
        self.engine = KesselEngine(self.driver)
        return self.engine


class GnomeDriverTests(TestGnomeRig):
    def test_identity_and_aliases(self):
        self.assertEqual(GnomeWaylandDriver.name, "gnome_wayland")
        for alias in ("gnome", "mutter", "gnome_wayland"):
            self.assertIsInstance(make_driver(alias), GnomeWaylandDriver)

    def test_zero_setup_windows_focus_move(self):
        engine = self.rig()
        self.assertEqual([w.id for w in engine.list_windows()], [ATSPI_WIN_ID])
        self.assertTrue(engine.focus_window("Doc").ok)
        res = engine.move_window("Doc", "2")
        self.assertEqual(res.code, "extension_required")
        self.assertIn("window-calls", res.message)

    def test_full_mode_windows_focus_move(self):
        engine = self.rig(window_calls=True)
        self.assertEqual([w.id for w in engine.list_windows()], ["1001", "1002"])
        self.assertTrue(engine.focus_window("Web").ok)
        self.assertTrue(engine.move_window("Web", "2").ok)

    def test_list_windows_survives_total_failure(self):
        self.rig()
        self.fa.list_accessible_windows = mock.Mock(side_effect=RuntimeError("no bus"))
        self.assertEqual(self.driver.list_windows(), [])

    def test_close_native_with_extension_and_fallback_without(self):
        engine = self.rig(window_calls=True)
        res = engine.close_window("1001")
        self.assertTrue(res.ok)
        self.assertEqual(res.path, "window_calls")
        self.assertIn(" Close u 1001", [f" {' '.join(a)}" for a in self.bus.calls][-1])
        self.assertEqual(self.kb.events, [])
        engine = self.rig()  # zero-setup: focus + Alt+F4, like the engine fallback
        res = engine.close_window("Doc")
        self.assertTrue(res.ok)
        self.assertEqual((res.action, self.kb.events), ("close_window", [("combo", "alt+f4")]))

    def test_page_texts_and_verify_fresh_forward_to_atspi(self):
        self.rig()
        win = self.engine.list_windows()[0]
        self.fa.page_texts_result = ["Visible page text"]
        self.assertEqual(self.engine.page_texts(win), ["Visible page text"])
        self.assertEqual(self.fa.page_texts_calls, [win])
        element = Element(0, "button", "OK", native_ref=BUTTON)
        self.fa.fresh_result = (False, "object no longer exists")
        self.assertEqual(self.driver.verify_element_fresh(element), (False, "object no longer exists"))
        self.assertEqual(self.fa.fresh_calls, [element])
        self.fa.fresh_result = (True, "")
        self.assertEqual(self.driver.verify_element_fresh(element), (True, ""))

    def test_dialog_and_focus_helpers_forward_to_atspi(self):
        self.rig()
        win = self.engine.list_windows()[0]
        with mock.patch.object(gnome_driver, "select_all_keys", return_value=("ctrl+e", "")) as sel, \
                mock.patch.object(gnome_driver, "non_text_focus", return_value=("button", "OK")) as non_text, \
                mock.patch.object(gnome_driver, "read_dialog", return_value=(["OK"], True, ["¿Seguro?"])) as dialog:
            self.assertEqual(self.engine.select_all_keys(win), ("ctrl+e", ""))
            self.assertEqual(self.driver.non_text_focus(win), ("button", "OK"))
            self.assertEqual(self.engine.dialog_texts(win), ["¿Seguro?"])
        sel.assert_called_once_with(self.fa, win)
        non_text.assert_called_once_with(self.fa, win)
        dialog.assert_called_once_with(self.fa, win)

    def test_inspect_and_press(self):
        engine = self.rig()
        snap = engine.inspect("Doc")
        self.assertEqual(len(snap.elements), 2)
        self.assertTrue(all(e.attributes["window_id"] == ATSPI_WIN_ID for e in snap.elements))
        self.assertTrue(engine.press(0).ok)

    def test_inspect_without_focus(self):
        self.rig(atspi_windows=[])
        self.assertEqual(self.driver.inspect().note, "no focused window")

    def test_fill_flows(self):
        engine = self.rig()
        engine.inspect("Doc")
        res = engine.fill(1,"¡Hola!")
        self.assertEqual((res.ok, res.path), (True, "atspi_editable_text"))
        self.assertEqual(self.kb.events, [])

        engine = self.rig(editable=False)
        engine.inspect("Doc")
        self.assertEqual(engine.fill(1,"hola").code, "foreground_required")
        res = engine.fill(1,"hola ñ", delivery_mode="foreground")
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.path, "wl_paste")
        self.assertEqual(self.clip.content, "PREV")

        engine = self.rig(editable=False, focused=False)
        engine.inspect("Doc")
        self.assertEqual(engine.fill(1,"hola", delivery_mode="foreground").code, "focus_failed")
        self.assertEqual(self.kb.events, [])

    def test_fill_lost_clear_on_paste_is_not_reported_as_written(self):
        engine = self.rig(editable=False)
        engine.inspect("Doc")
        self.fa.text = "viejo "
        send = self.kb.send_combo

        def combo(c):
            if c == "backspace":
                return  # clear lost
            if c == "ctrl+v":
                self.kb.events.append(("combo", c))
                self.fa.text += self.clip.content
                return
            send(c)

        self.kb.send_combo = combo
        with mock.patch.object(wl, "PASTE_POLL", 0.02):
            res = engine.fill(1, "¡Hola ñandú!", delivery_mode="foreground")
        self.assertFalse(res.ok)
        self.assertEqual((res.code, res.readback), ("not_verified", "viejo ¡Hola ñandú!"))
        self.assertEqual(self.clip.content, "PREV")

    def test_fill_lost_keys_with_old_text_containing_target_is_not_written(self):
        engine = self.rig(editable=False)
        engine.inspect("Doc")
        self.fa.text = "hola mundo"
        self.kb.send_combo = lambda combo: self.kb.events.append(("combo", combo))
        self.kb.type_ascii = lambda text: self.kb.events.append(("type", text))
        with mock.patch.object(wl, "PASTE_POLL", 0.02):
            res = engine.fill(1, "hola", delivery_mode="foreground")
        self.assertFalse(res.ok)
        self.assertEqual((res.code, res.readback), ("not_verified", "hola mundo"))

    def test_fill_invisible_editor_marker_does_not_count_as_text(self):
        engine = self.rig(editable=False)
        engine.inspect("Doc")
        self.fa.text = "\ufeff"
        self.kb.send_combo = lambda combo: self.kb.events.append(("combo", combo))
        with mock.patch.object(wl, "PASTE_POLL", 0.02):
            res = engine.fill(1, "", delivery_mode="foreground")
        self.assertTrue(res.ok, res.message)
        self.assertEqual((res.verified, res.readback), (True, "\ufeff"))

    def test_fill_checks_active_window_only_with_window_calls(self):
        # zero-setup: AT-SPI FOCUSED is the only evidence available
        engine = self.rig(editable=False, atspi_pid=999)
        engine.inspect("Doc")
        self.assertTrue(engine.fill(1,"hola", delivery_mode="foreground").ok)
        # full mode: the shell says the focused window is another pid -> no keys
        engine = self.rig(window_calls=True, editable=False, atspi_pid=999,
                          atspi_windows=[Window("1001", 999, "x", "Doc - Text Editor",
                                                rect=Rect(100, 50, 400, 300, "", (100, 50, 400, 300)))])
        engine.inspect("1001")
        res = engine.fill(1,"hola", delivery_mode="foreground")
        self.assertEqual(res.code, "focus_failed")
        self.assertEqual(self.kb.events, [])

    def test_raw_input(self):
        engine = self.rig(box_state=current_state())
        for call in (lambda: engine.click_xy(1, 1), lambda: engine.scroll("up"), lambda: engine.keys("ctrl+s"),
                     lambda: engine.type_text("x")):
            self.assertEqual(call().code, "foreground_required")
        self.assertEqual((self.ptr.opened, self.kb.opened), (0, 0))
        self.assertTrue(engine.click_xy(3000.5, 40, delivery_mode="foreground").ok)
        self.assertTrue(engine.scroll("down", 2, x=10, y=20, delivery_mode="foreground").ok)
        self.assertEqual(self.ptr.events, [("move_abs", 3000.5, 40, 3840.0, 1080.0, 0.0, 0.0), ("click", "left", 1),
                                           ("move_abs", 10, 20, 3840.0, 1080.0, 0.0, 0.0), ("scroll", "down", 2)])
        self.assertTrue(engine.keys("ctrl+l", delivery_mode="foreground").ok)
        self.assertTrue(engine.type_text("ñ ok", delivery_mode="foreground").ok)
        self.assertEqual(self.kb.events[0], ("combo", "ctrl+l"))
        self.assertEqual(self.kb.events[-1], ("combo", "ctrl+v"))
        self.assertEqual(self.clip.content, "PREV")

    def test_capture_crops_window(self):
        box_state = [1, current_state()[1][:1], current_state()[2][:1], {}]  # one 1920x1080 monitor
        crops = []
        engine = self.rig(box_state=box_state, capture=lambda: solid_png(1920, 1080))
        with mock.patch.object(wl, "crop_png", lambda png, l, t, r, b: crops.append((l, t, r, b)) or solid_png(r - l, b - t)):
            snap = engine.capture_visual("Doc")
        self.assertEqual(crops, [(100, 50, 500, 350)])
        self.assertIn("origin=100,50; size=400x300", snap.note)
        self.assertEqual(snap.mode, "som")

    def test_capture_refuses_hidden_window_and_reports_tool_failure(self):
        engine = self.rig(window_calls=True)
        snap = engine.capture_visual("Web")  # other workspace
        self.assertIsNone(snap.image_b64)
        self.assertEqual(self.shots, [])
        engine = self.rig(capture=lambda: (_ for _ in ()).throw(wl.CaptureError("gnome-screenshot is not installed")))
        self.assertIn("gnome-screenshot is not installed", engine.capture_visual("Doc").note)

    def test_gnome_screenshot_temp_file_is_deleted(self):
        paths = []

        def fake_run(args, **kw):
            paths.append(args[-1])
            with open(args[-1], "wb") as f:
                f.write(solid_png(2, 2))
            return 0, ""

        with mock.patch.object(wl, "run", fake_run):
            self.assertEqual(png_size(gnome_driver.gnome_screenshot_capture()), (2, 2))
        self.assertEqual(paths[0][-4:], ".png")
        self.assertFalse(os.path.exists(paths[0]))
        with mock.patch.object(wl, "run", lambda args, **kw: paths.append(args[-1]) or (1, "")):
            with self.assertRaises(wl.CaptureError):
                gnome_driver.gnome_screenshot_capture()
        self.assertFalse(os.path.exists(paths[-1]))

    def test_media(self):
        self.rig()
        self.assertEqual(self.driver.media_status(), [])
        self.assertEqual(self.driver.media_control("pause").message, "pause")


class GnomeDoctorTests(TestGnomeRig):
    ENV = {"XDG_SESSION_TYPE": "wayland", "WAYLAND_DISPLAY": "wayland-0"}

    def checks(self, **rig):
        self.rig(**rig)
        with mock.patch.dict(os.environ, self.ENV), \
                mock.patch.object(gnome_driver.shutil, "which", return_value="/usr/bin/gnome-screenshot"):
            return self.driver.doctor()

    def test_zero_setup_is_green_with_a_warning(self):
        checks = self.checks()
        self.assertEqual([c.name for c in checks], ["wayland_session", "atspi_bus", "gnome_window_calls",
                                                    "uinput_access", "gnome_screenshot", "pillow"])
        self.assertEqual([c.required for c in checks], [True, True, False, False, False, False])
        by = {c.name: c for c in checks}
        self.assertTrue(by["wayland_session"].ok and by["atspi_bus"].ok)
        self.assertFalse(by["gnome_window_calls"].ok)
        self.assertIn("zero-setup", by["gnome_window_calls"].detail)
        text = format_doctor(checks)
        self.assertIn("[warn] gnome_window_calls", text)
        self.assertNotIn("FAIL", text)
        self.assertIn("All required checks passed", text)

    def test_full_mode(self):
        checks = self.checks(window_calls=True)
        by = {c.name: c for c in checks}
        self.assertTrue(by["gnome_window_calls"].ok)
        self.assertIn("full mode", by["gnome_window_calls"].detail)
        self.assertIn("[ok  ] gnome_window_calls", format_doctor(checks))

    def test_required_failures(self):
        self.rig()
        self.fa.available = False
        with mock.patch.dict(os.environ, {"XDG_SESSION_TYPE": "x11"}, clear=False), \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WAYLAND_DISPLAY", None)
            checks = {c.name: c for c in self.driver.doctor()}
        self.assertFalse(checks["wayland_session"].ok)
        self.assertFalse(checks["atspi_bus"].ok)
        self.assertIn("2 required check(s) failed", format_doctor(list(checks.values())))


class SharedHelperTests(unittest.TestCase):
    def test_needs_paste(self):
        self.assertFalse(wl.needs_paste("plain ASCII text with\ttab and symbols !@#"))
        self.assertTrue(wl.needs_paste("ñ"))
        self.assertTrue(wl.needs_paste("two\nlines"))

    def test_active_window_matches(self):
        fa = FakeAtspi()
        self.assertIsNone(wl.active_window_matches(fa, FIELD, None))
        self.assertTrue(wl.active_window_matches(fa, FIELD, kate()))
        self.assertFalse(wl.active_window_matches(fa, FIELD, kate(pid=1)))
        self.assertFalse(wl.active_window_matches(fa, FIELD, kate(title="Other thing")))

    def test_run_never_raises(self):
        self.assertEqual(wl.run(["/nonexistent/tool-xyz"]), (None, ""))
        self.assertIsNone(wl.run_binary(["/nonexistent/tool-xyz"]))


if __name__ == "__main__":
    unittest.main()
