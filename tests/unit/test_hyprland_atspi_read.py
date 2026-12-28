"""Pure unit tests for the Hyprland/AT-SPI2/MPRIS read layer (no desktop, no D-Bus)."""

import unittest

from kessel.core.safety import _ACTIONABLE_ROLES
from kessel.core.types import DoctorCheck
from kessel.drivers.hyprland_atspi.atspi import (
    EDITABLE_ROLES,
    ROLE_NAMES,
    same_title,
    should_walk_carefully,
)
from kessel.drivers.hyprland_atspi.doctor import format_doctor
from kessel.drivers.hyprland_atspi.hyprland import (
    HyprlandClient,
    HyprlandError,
    _lua_workspace,
    global_to_monitor,
    map_atspi_rect,
    monitor_logical_box,
    parse_hypr_windows,
    pick_monitor,
    window_rect,
)
from kessel.drivers.hyprland_atspi.mpris import parse_busctl_players, parse_busctl_property

EDP = {"id": 0, "name": "eDP-1", "x": 0, "y": 0, "width": 1920, "height": 1080,
       "scale": 1.3333334, "transform": 0, "focused": True}
DP = {"id": 1, "name": "DP-1", "x": 1440, "y": 0, "width": 2560, "height": 1440,
      "scale": 1.0, "transform": 0, "focused": False}
MONS = [EDP, DP]


class GeometryTests(unittest.TestCase):
    def test_fractional_scale(self):
        x, y, w, h = monitor_logical_box(EDP)
        self.assertEqual((x, y), (0, 0))
        self.assertAlmostEqual(w, 1440, places=1)
        self.assertAlmostEqual(h, 810, places=1)

    def test_unit_scale(self):
        self.assertEqual(monitor_logical_box(DP), (1440.0, 0.0, 2560.0, 1440.0))

    def test_rotated_transform(self):
        mon = dict(DP, transform=1)
        self.assertEqual(monitor_logical_box(mon), (1440.0, 0.0, 1440.0, 2560.0))
        self.assertEqual(monitor_logical_box(dict(DP, transform=2))[2:], (2560.0, 1440.0))

    def test_pick_monitor(self):
        self.assertEqual(pick_monitor(100, 100, MONS)["name"], "eDP-1")
        self.assertEqual(pick_monitor(2000, 100, MONS)["name"], "DP-1")
        self.assertEqual(pick_monitor(99999, 0, MONS, fallback_id=1)["name"], "DP-1")
        self.assertEqual(pick_monitor(99999, 0, MONS)["name"], "eDP-1")  # focused
        self.assertIsNone(pick_monitor(0, 0, []))

    def test_global_to_monitor_local_coords(self):
        r = global_to_monitor(1540, 50, 100, 20, MONS)
        self.assertEqual((r.monitor, r.x, r.y, r.w, r.h), ("DP-1", 100.0, 50.0, 100.0, 20.0))
        self.assertEqual(r.global_rect, (1540.0, 50.0, 100.0, 20.0))
        self.assertEqual(global_to_monitor(5, 6, 7, 8, []).monitor, "")

    def test_window_rect(self):
        self.assertIsNone(window_rect({"at": [0, 0], "size": [0, 0]}, MONS))
        r = window_rect({"at": [1500, 10], "size": [800, 600], "monitor": 1}, MONS)
        self.assertEqual((r.monitor, r.x, r.y), ("DP-1", 60.0, 10.0))

    def test_map_atspi_rect_brave_fractional_scale_on_edp(self):
        # Brave reports its window as 1920x1080 internally; Hyprland sees 1440x810 logical.
        hypr = {"at": [0, 0], "size": [1440, 810], "monitor": 0}
        r = map_atspi_rect((192, 108, 96, 54), (0, 0, 1920, 1080), hypr, MONS)
        self.assertEqual(r.monitor, "eDP-1")
        self.assertAlmostEqual(r.x, 144.0, places=1)
        self.assertAlmostEqual(r.y, 81.0, places=1)
        self.assertAlmostEqual(r.w, 72.0, places=1)
        self.assertAlmostEqual(r.h, 40.5, places=1)

    def test_map_atspi_rect_on_dp1(self):
        hypr = {"at": [1440, 0], "size": [1280, 720], "monitor": 1}
        r = map_atspi_rect((100, 50, 80, 30), (0, 0, 1280, 720), hypr, MONS)
        self.assertEqual((r.monitor, r.x, r.y, r.w, r.h), ("DP-1", 100.0, 50.0, 80.0, 30.0))
        self.assertEqual(r.global_rect, (1540.0, 50.0, 80.0, 30.0))

    def test_map_atspi_rect_degenerate(self):
        hypr = {"at": [0, 0], "size": [100, 100]}
        self.assertIsNone(map_atspi_rect((0, 0, 0, 0), None, hypr, MONS))
        self.assertIsNone(map_atspi_rect(None, None, hypr, MONS))
        self.assertIsNone(map_atspi_rect((1, 1, 5, 5), None, None, MONS))


class WindowParsingTests(unittest.TestCase):
    CLIENTS = [
        {"address": "0xaaa", "pid": 10, "class": "brave-browser", "title": "Inbox",
         "workspace": {"id": 1, "name": "1"}, "mapped": True, "hidden": False,
         "at": [0, 0], "size": [1440, 810], "monitor": 0},
        {"address": "0xbbb", "pid": 11, "class": "Alacritty", "title": "term",
         "workspace": {"id": -98, "name": "special:scratchpad"}, "mapped": True, "hidden": True,
         "at": [10, 10], "size": [400, 300], "monitor": 0},
        {"address": "0xccc", "pid": 12, "class": "soffice", "title": "Calc",
         "workspace": {"id": 8, "name": "8"}, "mapped": False, "hidden": False,
         "at": [0, 0], "size": [0, 0], "monitor": 1},
    ]

    def test_all_workspaces_and_focus(self):
        wins = parse_hypr_windows(self.CLIENTS, MONS, active_addr="0xaaa")
        self.assertEqual([w.id for w in wins], ["0xaaa", "0xbbb", "0xccc"])
        self.assertEqual([w.focused for w in wins], [True, False, False])
        self.assertEqual(wins[1].workspace, "special:scratchpad")
        self.assertEqual([w.on_screen for w in wins], [True, False, False])
        self.assertEqual((wins[0].app, wins[0].pid, wins[0].title), ("brave-browser", 10, "Inbox"))
        self.assertEqual(wins[0].rect.monitor, "eDP-1")
        self.assertIsNone(wins[2].rect)

    def test_no_active_marks_nothing_focused(self):
        self.assertFalse(any(w.focused for w in parse_hypr_windows(self.CLIENTS, MONS)))


class LuaDispatchTests(unittest.TestCase):
    def test_workspace_literals(self):
        self.assertEqual(_lua_workspace(8), "8")
        self.assertEqual(_lua_workspace("8"), "8")
        self.assertEqual(_lua_workspace("special:scratchpad"), '"special:scratchpad"')
        self.assertEqual(_lua_workspace('a"b'), '"a\\"b"')

    def test_move_and_focus_expressions(self):
        sent = []
        c = HyprlandClient(signature="x")
        c._dispatch = lambda expr: sent.append(expr) or "ok"
        self.assertTrue(c.move_window("0xaaa", "8").ok)
        self.assertTrue(c.move_window("0xaaa", "special:scratchpad", follow=True).ok)
        self.assertTrue(c.focus_window("0xaaa").ok)
        self.assertTrue(c.move_cursor(10.4, 20.6))
        self.assertEqual(sent, [
            'hl.dsp.window.move({workspace=8, window="address:0xaaa", follow=false})',
            'hl.dsp.window.move({workspace="special:scratchpad", window="address:0xaaa", follow=true})',
            'hl.dsp.focus({window="address:0xaaa"})',
            "hl.dsp.cursor.move({x=10, y=21})",
        ])

    def test_toggle_maximize_dispatch_and_fallback(self):
        sent = []
        c = HyprlandClient(signature="x")
        c._dispatch = lambda expr: sent.append(expr) or "ok"
        res = c.toggle_maximize("0xaaa")
        self.assertTrue(res.ok)
        self.assertEqual(res.data, {"window": "0xaaa"})
        self.assertEqual(sent, ['hl.dsp.focus({window="address:0xaaa"})', "hl.dsp.window.fullscreen({mode=1})"])

        sent.clear()

        def legacy(expr):
            sent.append(expr)
            if expr.startswith("hl.dsp.window.fullscreen"):
                raise HyprlandError("unknown dispatcher")
            return "ok"

        c._dispatch = legacy
        self.assertTrue(c.toggle_maximize("0xaaa").ok)
        self.assertEqual(sent[-2:], ["hl.dsp.window.fullscreen({mode=1})", "fullscreen 1"])

    def test_toggle_maximize_focus_failure_stops(self):
        sent = []
        c = HyprlandClient(signature="x")

        def broken(expr):
            sent.append(expr)
            raise HyprlandError("no such window")

        c._dispatch = broken
        res = c.toggle_maximize("0xaaa")
        self.assertFalse(res.ok)
        self.assertEqual(len(sent), 1)

    def test_unavailable_without_signature(self):
        c = HyprlandClient(signature="")
        self.assertRaises(Exception, c._socket_request, "j/version")


class AtspiHelperTests(unittest.TestCase):
    def test_same_title(self):
        self.assertTrue(same_title("Inbox - Brave", "inbox - brave"))
        self.assertTrue(same_title("Inbox", "Inbox - Brave"))
        self.assertTrue(same_title("  A  long   title ", "a long title"))
        self.assertFalse(same_title("Inbox", "Calendar"))
        self.assertFalse(same_title("ab", "abc"))  # too short for substring matching

    def test_should_walk_carefully(self):
        self.assertTrue(should_walk_carefully("soffice.bin", set()))
        self.assertTrue(should_walk_carefully("slowapp", {"slowapp"}))
        self.assertFalse(should_walk_carefully("brave", set()))

    def test_roles_canonical_english_and_riskguard_compatible(self):
        self.assertEqual(ROLE_NAMES[43], "button")
        self.assertEqual(ROLE_NAMES[7], "checkbox")
        self.assertEqual(ROLE_NAMES[79], "entry")
        self.assertEqual(ROLE_NAMES[40], "password text")
        self.assertEqual(EDITABLE_ROLES, {79, 60, 61, 40, 17, 52})  # 52: spin button
        self.assertEqual(len(ROLE_NAMES), 28)
        for rid in (43, 88, 7, 37, 11, 44, 62, 35, 8, 45, 129, 32):
            self.assertIn(ROLE_NAMES[rid], _ACTIONABLE_ROLES)
        for rid in EDITABLE_ROLES:
            self.assertNotIn(ROLE_NAMES[rid], _ACTIONABLE_ROLES)


class MprisParserTests(unittest.TestCase):
    def test_players(self):
        out = (
            "org.freedesktop.DBus            1 dbus-daemon  -  :1.0 -  -  -\n"
            "org.mpris.MediaPlayer2.spotify  4242 spotify   me :1.55 -  -  -\n"
            "org.mpris.MediaPlayer2.mpv      99 mpv         me :1.60 -  -  -\n"
            ":1.55                           4242 spotify   me :1.55 -  -  -\n"
        )
        self.assertEqual(
            parse_busctl_players(out),
            ["org.mpris.MediaPlayer2.spotify", "org.mpris.MediaPlayer2.mpv"],
        )
        self.assertEqual(parse_busctl_players(""), [])

    def test_property_scalars(self):
        self.assertEqual(parse_busctl_property('s "Playing"\n'), "Playing")
        self.assertEqual(parse_busctl_property("x 123456\n"), 123456)
        self.assertIs(parse_busctl_property("b true\n"), True)
        self.assertEqual(parse_busctl_property("d 0.5"), 0.5)
        self.assertIsNone(parse_busctl_property(""))
        self.assertIsNone(parse_busctl_property("zz 1"))

    def test_property_metadata(self):
        out = (
            'a{sv} 4 "mpris:trackid" o "/com/spotify/track/1" "mpris:length" x 200000000 '
            '"xesam:title" s "Say \\"Hi\\" now" "xesam:artist" as 2 "A" "B"\n'
        )
        meta = parse_busctl_property(out)
        self.assertEqual(meta["xesam:title"], 'Say "Hi" now')
        self.assertEqual(meta["mpris:length"], 200000000)
        self.assertEqual(meta["xesam:artist"], ["A", "B"])
        self.assertEqual(parse_busctl_property("a{sv} 0"), {})


class FormatDoctorTests(unittest.TestCase):
    def test_mixed(self):
        text = format_doctor([
            DoctorCheck("hyprland_socket", True, "connected"),
            DoctorCheck("pillow", False, "PIL not installed", required=False),
            DoctorCheck("atspi_bus", False, "bus unreachable"),
        ])
        lines = text.splitlines()
        self.assertTrue(lines[0].startswith("[ok  ] hyprland_socket"))
        self.assertTrue(lines[1].startswith("[warn] pillow"))
        self.assertTrue(lines[2].startswith("[FAIL] atspi_bus"))
        self.assertIn("1 required check(s) failed", text)
        self.assertIn("1 warning(s)", text)

    def test_all_ok(self):
        text = format_doctor([DoctorCheck("a", True, "x")])
        self.assertIn("All required checks passed.", text)


if __name__ == "__main__":
    unittest.main()
