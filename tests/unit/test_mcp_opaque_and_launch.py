"""Unit tests for universal opaque-app fixes, compound MCP actions, kessel_launch and env hydration."""

from __future__ import annotations

import json
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

from kessel.adapters.mcp import McpServer
from kessel.adapters.mcp.launch import resolve_launch_command
from kessel.adapters.mcp.server import hydrate_linux_session_env
from kessel.core.engine import KesselEngine
from kessel.core.types import ActionResult, Rect, Snapshot, Window
from tests.unit.stdio_mock import StdioMockDriver, WINDOW_ID


class OpaqueMockDriver(StdioMockDriver):
    """App with 0 AT-SPI controls (e.g. Electron without a11y): falls back to visual PNG."""

    def __init__(self, *, occluded: bool = False, fail_type: bool = False) -> None:
        win = Window(WINDOW_ID, 7171, "com.t3tools.T3Code", "T3 Code (Beta)", workspace="7", focused=True,
                     rect=Rect(2410, 969, 720, 786, global_rect=(2410.0, 969.0, 720.0, 786.0)))
        super().__init__([], [win])
        self.occluded = occluded
        self.fail_type = fail_type
        self.capture_count = 0

    def capture_visual(self, window=None, *, annotate_som=True):
        self.capture_count += 1
        self.calls.append(("capture_visual", annotate_som))
        if self.occluded:
            return Snapshot("", window, [], width=0, height=0, mode="vision", image_b64=None, image_mime=None,
                            note="window_occluded: covered by floating overlay")
        return Snapshot("", window, [], width=720, height=786, mode="vision",
                        image_b64=f"PNG{self.capture_count}", image_mime="image/png",
                        note="origin=2410,969; size=720x786; 1 PNG px = 1 logical px; global = origin + pixel")

    def type_text(self, text, *, delivery_mode="background"):
        if self.fail_type and delivery_mode == "foreground":
            return ActionResult(False, "type_text", code="input_failed", message="wtype failed",
                                delivery_mode=delivery_mode)
        res = super().type_text(text, delivery_mode=delivery_mode)
        self.calls.append(("type_text", text, delivery_mode))
        return res

    def keys(self, combo, *, delivery_mode="background"):
        res = super().keys(combo, delivery_mode=delivery_mode)
        self.calls.append(("keys", combo, delivery_mode))
        return res


def _call_tool(server: McpServer, name: str, arguments: dict[str, Any] | None = None, rid: int = 1) -> dict[str, Any]:
    out = server.handle_line(json.dumps({
        "jsonrpc": "2.0", "id": rid, "method": "tools/call",
        "params": {"name": name, "arguments": arguments or {}},
    }))
    assert out is not None and "result" in out, f"Expected result, got {out}"
    return out["result"]


class TestMcpOpaqueAndCompound(unittest.TestCase):
    def test_opaque_app_hides_origin_adds_foreground_hint_and_blocks_oob_clicks(self):
        driver = OpaqueMockDriver()
        server = McpServer(KesselEngine(driver), sleep_fn=lambda _: None)

        vis = _call_tool(server, "kessel_inspect", {})
        self.assertFalse(vis["isError"])
        self.assertEqual(len(vis["content"]), 2)
        text = vis["content"][0]["text"]
        self.assertIn("(0..720, 0..786)", text)
        self.assertIn("opaque_ui:", text)
        self.assertIn("delivery_mode='foreground'", text)
        self.assertNotIn("origin=2410", text)
        self.assertNotIn("global = origin", text)

        # Out-of-bounds relative click (double-offset 2850,1339) refused BEFORE clicking
        oob = _call_tool(server, "kessel_click_xy", {"x": 2850, "y": 1339, "delivery_mode": "foreground"})
        self.assertTrue(oob["isError"])
        body = json.loads(oob["content"][0]["text"])
        self.assertEqual(body["code"], "out_of_bounds")
        self.assertIn("0..720, 0..786", body["message"])
        self.assertEqual([c for c in driver.calls if c[0] == "click_xy"], [])

        # Out-of-bounds relative scroll refused
        oob_scroll = _call_tool(server, "kessel_scroll", {
            "direction": "down", "x": 900, "y": 100, "delivery_mode": "foreground"})
        self.assertTrue(oob_scroll["isError"])
        self.assertEqual(json.loads(oob_scroll["content"][0]["text"])["code"], "out_of_bounds")

        # Global coord_space still sends literal global coordinates
        g_click = _call_tool(server, "kessel_click_xy", {
            "x": 2850, "y": 1339, "coord_space": "global", "delivery_mode": "foreground"})
        self.assertFalse(g_click["isError"])
        self.assertEqual(json.loads(g_click["content"][0]["text"])["data"], {"x": 2850.0, "y": 1339.0})

        # Valid relative click translates to global = origin + pixel
        rel_click = _call_tool(server, "kessel_click_xy", {"x": 440, "y": 370, "delivery_mode": "foreground"})
        self.assertFalse(rel_click["isError"])
        self.assertEqual(json.loads(rel_click["content"][0]["text"])["data"], {"x": 2850.0, "y": 1339.0})

    def test_compound_click_type_submit_and_capture_after_in_one_turn(self):
        driver = OpaqueMockDriver()
        sleeps: list[float] = []
        server = McpServer(KesselEngine(driver), sleep_fn=sleeps.append)
        _call_tool(server, "kessel_inspect", {})
        driver.calls.clear()

        res = _call_tool(server, "kessel_click_xy", {
            "x": 440, "y": 370, "text": "¿Qué hora es?", "submit": True,
            "delivery_mode": "foreground", "capture_after": True, "wait_ms": 300,
        })
        self.assertFalse(res["isError"])
        self.assertEqual(len(res["content"]), 3)
        self.assertEqual(res["content"][2]["type"], "image")
        self.assertEqual(res["content"][2]["data"], "PNG2")
        action_body = json.loads(res["content"][0]["text"])
        self.assertTrue(action_body["ok"])
        self.assertEqual(action_body["data"], {"x": 2850.0, "y": 1339.0})
        self.assertIn("Return", action_body["message"])
        self.assertEqual([c[0] for c in driver.calls], ["click_xy", "type_text", "keys", "capture_visual"])
        self.assertEqual(driver.calls[1], ("type_text", "¿Qué hora es?", "foreground"))
        self.assertEqual(driver.calls[2], ("keys", "Return", "foreground"))
        self.assertEqual(sleeps, [0.08, 0.3])

    def test_compound_click_short_circuits_if_type_fails(self):
        driver = OpaqueMockDriver(fail_type=True)
        server = McpServer(KesselEngine(driver), sleep_fn=lambda _: None)
        _call_tool(server, "kessel_inspect", {})
        driver.calls.clear()

        res = _call_tool(server, "kessel_click_xy", {
            "x": 100, "y": 100, "text": "hello", "submit": True,
            "delivery_mode": "foreground", "capture_after": True,
        })
        self.assertTrue(res["isError"])
        self.assertEqual(json.loads(res["content"][0]["text"])["code"], "input_failed")
        self.assertEqual([c[0] for c in driver.calls], ["click_xy"])

    def test_type_submit_and_capture_after(self):
        driver = OpaqueMockDriver()
        sleeps: list[float] = []
        server = McpServer(KesselEngine(driver), sleep_fn=sleeps.append)
        _call_tool(server, "kessel_inspect", {})
        driver.calls.clear()

        res = _call_tool(server, "kessel_type", {
            "text": "hola", "submit": True, "delivery_mode": "foreground",
            "capture_after": True, "wait_ms": 150,
        })
        self.assertFalse(res["isError"])
        self.assertEqual(len(res["content"]), 3)
        self.assertEqual([c[0] for c in driver.calls], ["type_text", "keys", "capture_visual"])
        self.assertEqual(sleeps, [0.15])


class TestMcpLaunchAndEnvHydration(unittest.TestCase):
    def test_launch_reuses_existing_window_and_inspects_in_one_turn(self):
        driver = OpaqueMockDriver()
        spawned: list[Any] = []
        server = McpServer(
            KesselEngine(driver),
            sleep_fn=lambda _: None,
            spawn_fn=lambda argv, extra_env=None: spawned.append(argv) or 9999,
        )
        res = _call_tool(server, "kessel_launch", {"app": "t3code"})
        self.assertFalse(res["isError"])
        self.assertEqual(spawned, [])
        self.assertEqual(len(res["content"]), 2)
        self.assertIn("launch: reused existing window", res["content"][0]["text"])
        self.assertEqual(res["content"][1]["type"], "image")

    def test_launch_spawns_waits_for_window_and_inspects_in_one_turn(self):
        driver = OpaqueMockDriver()
        new_win = driver.windows.pop(0)
        polls = [0]
        orig_list = driver.list_windows

        def list_windows():
            polls[0] += 1
            if polls[0] >= 3 and not driver.windows:
                driver.windows.append(new_win)
            return orig_list()

        driver.list_windows = list_windows
        spawned: list[tuple[list[str], dict[str, str]]] = []
        sleeps: list[float] = []
        t = [0.0]

        def clock():
            t[0] += 0.2
            return t[0]

        server = McpServer(
            KesselEngine(driver),
            sleep_fn=sleeps.append,
            resolve_launch=lambda q: (["/opt/T3-Code.AppImage"], {"DO_NOT_TRACK": "1"}, "desktop:t3code"),
            spawn_fn=lambda argv, extra_env=None: spawned.append((list(argv), dict(extra_env or {}))) or 4242,
            clock_fn=clock,
        )
        res = _call_tool(server, "kessel_launch", {"app": "t3code", "settle_ms": 500})
        self.assertFalse(res["isError"])
        self.assertEqual(spawned, [(["/opt/T3-Code.AppImage"], {"DO_NOT_TRACK": "1"})])
        self.assertEqual(len(res["content"]), 2)
        self.assertIn("launched desktop:t3code (pid=4242", res["content"][0]["text"])
        self.assertEqual(res["content"][1]["type"], "image")
        self.assertEqual(sleeps[-1], 0.5)

    def test_launch_never_mistakes_chat_window_title_for_target_app(self):
        driver = OpaqueMockDriver()
        real_t3 = driver.windows.pop(0)
        chat_win = Window("0xchat", 9772, "antigravity", "Open T3code and Check Time", workspace="15", focused=True)
        driver.windows.append(chat_win)
        polls = [0]
        orig_list = driver.list_windows

        def list_windows():
            polls[0] += 1
            if polls[0] >= 3 and real_t3 not in driver.windows:
                driver.windows.append(real_t3)
            return orig_list()

        driver.list_windows = list_windows
        spawned: list[list[str]] = []
        server = McpServer(
            KesselEngine(driver),
            sleep_fn=lambda _: None,
            resolve_launch=lambda q: (["/opt/T3-Code.AppImage"], {}, "desktop:t3code"),
            spawn_fn=lambda argv, extra_env=None: spawned.append(list(argv)) or 5555,
            clock_fn=lambda: 0.0,
        )
        res = _call_tool(server, "kessel_launch", {"app": "t3code", "settle_ms": 0})
        self.assertFalse(res["isError"])
        self.assertEqual(spawned, [["/opt/T3-Code.AppImage"]])
        self.assertIn(f"window={WINDOW_ID}", res["content"][0]["text"])
        self.assertNotIn("0xchat", res["content"][0]["text"])

    def test_launch_not_found_and_timeout(self):
        driver = OpaqueMockDriver()
        driver.windows.clear()
        server = McpServer(
            KesselEngine(driver),
            sleep_fn=lambda _: None,
            resolve_launch=lambda q: (_ for _ in ()).throw(FileNotFoundError(f"missing {q}")),
        )
        missing = _call_tool(server, "kessel_launch", {"app": "nonexistent"})
        self.assertTrue(missing["isError"])
        self.assertEqual(json.loads(missing["content"][0]["text"])["code"], "app_not_found")

        t = [0.0]
        def clock():
            t[0] += 5.0
            return t[0]

        server2 = McpServer(
            KesselEngine(driver),
            sleep_fn=lambda _: None,
            resolve_launch=lambda q: (["/bin/true"], {}, "bin:true"),
            spawn_fn=lambda argv, extra_env=None: 1234,
            clock_fn=clock,
        )
        timeout = _call_tool(server2, "kessel_launch", {"app": "slowapp", "wait_seconds": 3})
        self.assertTrue(timeout["isError"])
        self.assertEqual(json.loads(timeout["content"][0]["text"])["code"], "launch_timeout")

    def test_xdg_desktop_entry_prefers_main_app_over_url_handler(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "com.t3tools.T3Code.desktop").write_text(
                "[Desktop Entry]\nType=Application\nName=T3 Code (Beta)\n"
                "Exec=/opt/open-url %U\nMimeType=x-scheme-handler/t3;\nNoDisplay=true\n",
                encoding="utf-8",
            )
            (d / "t3code.desktop").write_text(
                "[Desktop Entry]\nType=Application\nName=T3 Code\n"
                'Exec=env DO_NOT_TRACK=1 "/opt/T3-Code.AppImage" %U\n',
                encoding="utf-8",
            )
            argv, extra_env, src = resolve_launch_command("t3code", dirs=[d])
            self.assertEqual(src, "desktop:t3code")
            self.assertEqual(argv, ["/opt/T3-Code.AppImage"])
            self.assertEqual(extra_env, {"DO_NOT_TRACK": "1"})

            (d / "com.orcaslicer.OrcaSlicer.desktop").write_text(
                "[Desktop Entry]\nType=Application\nName=OrcaSlicer\n"
                "Exec=/usr/bin/flatpak run --file-forwarding com.orcaslicer.OrcaSlicer @@u %U @@\n",
                encoding="utf-8",
            )
            argv_with, _, _ = resolve_launch_command("orca-slicer", extra_args=["/tmp/a.stl"], dirs=[d])
            self.assertEqual(argv_with, ["/usr/bin/flatpak", "run", "--file-forwarding",
                                         "com.orcaslicer.OrcaSlicer", "@@u", "/tmp/a.stl", "@@"])
            argv_no, _, _ = resolve_launch_command("orca-slicer", dirs=[d])
            self.assertEqual(argv_no, ["/usr/bin/flatpak", "run", "--file-forwarding",
                                       "com.orcaslicer.OrcaSlicer"])

    def test_hydrate_linux_session_env_recovers_stripped_mcp_env_and_respects_x11(self):
        if sys.platform != "linux":
            self.skipTest("Linux only")
        with tempfile.TemporaryDirectory() as tmp:
            rt = Path(tmp)
            (rt / "hypr" / "sig_live_123").mkdir(parents=True)
            socks = []
            try:
                for sp in (rt / "bus", rt / "wayland-1", rt / "hypr" / "sig_live_123" / ".socket.sock"):
                    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    s.bind(str(sp))
                    socks.append(s)

                env = {"XDG_RUNTIME_DIR": tmp, "XDG_SESSION_TYPE": "wayland"}
                added = hydrate_linux_session_env(env)
                self.assertEqual(env["WAYLAND_DISPLAY"], "wayland-1")
                self.assertEqual(env["HYPRLAND_INSTANCE_SIGNATURE"], "sig_live_123")
                self.assertEqual(env["DBUS_SESSION_BUS_ADDRESS"], f"unix:path={rt / 'bus'}")
                self.assertEqual(set(added), {"WAYLAND_DISPLAY", "HYPRLAND_INSTANCE_SIGNATURE", "DBUS_SESSION_BUS_ADDRESS"})

                x11_env = {"XDG_RUNTIME_DIR": tmp, "XDG_SESSION_TYPE": "x11", "DISPLAY": ":20"}
                hydrate_linux_session_env(x11_env)
                self.assertNotIn("WAYLAND_DISPLAY", x11_env)
                self.assertNotIn("HYPRLAND_INSTANCE_SIGNATURE", x11_env)
            finally:
                for s in socks:
                    s.close()

    def test_mcp_kessel_run_executes_batch_with_ocr_and_engram_zero_images(self):
        from kessel.core.engram import EngramStore
        from kessel.perception import OcrLine, find_text_match

        driver = OpaqueMockDriver()
        ocr_calls = [0]

        def fake_ocr(_png: bytes):
            ocr_calls[0] += 1
            if ocr_calls[0] == 1:
                return ([OcrLine("What should we build?", 300, 260, 200, 24, 0.95),
                         OcrLine("Ask anything", 350, 360, 180, 20, 0.92)], "tesseract")
            return ([OcrLine("Hoy es domingo 27 de diciembre de 2026", 260, 220, 340, 24, 0.96)], "tesseract")

        fake_perc = {
            "ocr_png": fake_ocr,
            "find_text_match": find_text_match,
            "wait_visual_ready": lambda grab, **kw: (grab(), {"ready": True, "elapsed_s": 0.2, "frames": 2}),
            "wait_visual_settled": lambda grab, **kw: (grab(), {"settled": True, "changed": True, "elapsed_s": 1.2, "frames": 5}),
        }
        engram = EngramStore(":memory:")
        server = McpServer(KesselEngine(driver), sleep_fn=lambda _: None, perception=fake_perc, engram=engram)

        res = _call_tool(server, "kessel_run", {
            "steps": [
                {"op": "launch", "app": "t3code", "wait_ready": True},
                {"op": "read_screen"},
                {"op": "click_text", "match": "Ask anything", "remember_as": "chat_input"},
                {"op": "type", "text": "¿Qué hora es?", "submit": True},
                {"op": "wait_settled", "stable_ms": 1000},
                {"op": "read_screen"},
            ],
            "return_image": "on_failure",
        })
        self.assertFalse(res["isError"])
        self.assertEqual(len(res["content"]), 1)  # 0 PNGs attached on OCR success!
        text = res["content"][0]["text"]
        self.assertIn("Hoy es domingo 27 de diciembre de 2026", text)
        self.assertIsNotNone(engram.lookup_anchor("com.t3tools.T3Code", "chat_input"))
        self.assertEqual(server._last_capture_window, WINDOW_ID)

        # Invalid step op returns JSON-RPC -32602
        bad = server.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 9, "method": "tools/call",
            "params": {"name": "kessel_run", "arguments": {"steps": [{"op": "fly_to_mars"}]}},
        }))
        self.assertEqual(bad["error"]["code"], -32602)
        engram.close()

    def test_kessel_run_does_not_advertise_return_image_but_still_accepts_it(self):
        from kessel.adapters.mcp.server import TOOL_DEFINITIONS, _validate
        tool = next(t for t in TOOL_DEFINITIONS if t["name"] == "kessel_run")
        self.assertNotIn("return_image", tool["inputSchema"]["properties"])
        self.assertIn("include_image", tool["description"])
        self.assertEqual(_validate("kessel_run", {"steps": [], "return_image": "always"})["return_image"], "always")
        self.assertEqual(_validate("kessel_run", {"steps": []}).get("return_image", "on_failure"), "on_failure")

    def test_kessel_run_schema_and_forwarding_of_maximize_temporarily(self):
        server = McpServer(KesselEngine(OpaqueMockDriver()), sleep_fn=lambda _: None)
        from kessel.adapters.mcp.server import TOOL_DEFINITIONS
        tool = next(t for t in TOOL_DEFINITIONS if t["name"] == "kessel_run")
        prop = tool["inputSchema"]["properties"]["maximize_temporarily"]
        self.assertEqual(prop["type"], "boolean")
        self.assertIs(prop["default"], False)
        step_props = tool["inputSchema"]["properties"]["steps"]["items"]["properties"]
        self.assertIn("wait_text", step_props["op"]["enum"])
        self.assertIn("wait_window", step_props["op"]["enum"])
        self.assertEqual(step_props["clear"]["type"], "boolean")
        self.assertEqual(step_props["until_gone"]["type"], "string")
        self.assertEqual(step_props["poll_ms"]["type"], "integer")
        self.assertEqual(step_props["title"]["type"], "string")
        seen: list[Any] = []

        def fake_run(steps, **kw):
            seen.append(kw.get("maximize_temporarily"))
            return {"ok": True, "steps": [], "screen_text": "", "image_b64": None, "image_mime": None}

        server._runner.run = fake_run
        for extra, want in (({"maximize_temporarily": True}, True), ({}, False)):
            _call_tool(server, "kessel_run", {"steps": [{"op": "read_screen"}], **extra})
            self.assertIs(seen[-1], want)

    def test_launch_sees_a_window_that_got_the_id_of_one_just_closed(self):
        """X hands a closed client's ids to the next one: closing an app and launching another timed out."""
        driver = OpaqueMockDriver()
        rect = Rect(0, 0, 1000, 700, global_rect=(0.0, 0.0, 1000.0, 700.0))
        closing = Window("0x800004", 51, "gnome-font-viewer", "Fonts", workspace="7", rect=rect)
        opened = Window("0x800004", 178, "baobab", "Devices", workspace="7", focused=True, rect=rect)
        driver.windows[:] = [closing]  # asked to close, still listed when launch looks

        def spawn(argv, extra_env=None):
            driver.windows[:] = [opened]
            return 178

        clock = [0.0]

        def tick():
            clock[0] += 0.2
            return clock[0]

        server = McpServer(KesselEngine(driver), sleep_fn=lambda _: None, clock_fn=tick, spawn_fn=spawn,
                           resolve_launch=lambda q: (["baobab"], {}, "desktop:org.gnome.baobab"))
        res = _call_tool(server, "kessel_launch", {"app": "baobab", "settle_ms": 0})
        self.assertFalse(res["isError"], res["content"][0]["text"])
        self.assertIn("window=0x800004", res["content"][0]["text"])
        driver.windows[:] = [closing]
        res = _call_tool(server, "kessel_run", {"steps": [{"op": "launch", "app": "baobab", "settle_ms": 0}]})
        self.assertFalse(res["isError"], res["content"][0]["text"])
        self.assertIn("window=0x800004", res["content"][0]["text"])

    def test_launch_with_args_and_splash_rebind(self):
        driver = OpaqueMockDriver()
        splash = Window("0xsplash", 9901, "orca-slicer", "", workspace="7", focused=True,
                        rect=Rect(0, 0, 300, 150, global_rect=(0.0, 0.0, 300.0, 150.0)))
        main_win = Window("0xmain", 9901, "orca-slicer", "Untitled - OrcaSlicer", workspace="7", focused=True,
                          rect=Rect(100, 100, 1200, 800, global_rect=(100.0, 100.0, 1200.0, 800.0)))
        spawned: list[list[str]] = []

        def spawn(argv, extra_env=None):
            spawned.append(list(argv))
            driver.windows.append(splash)
            return 9901

        def fake_wait_ready(grab, **kw):
            grab()
            driver.windows.remove(splash)
            driver.windows.append(main_win)
            return grab(), {"ready": True}

        server = McpServer(
            KesselEngine(driver),
            sleep_fn=lambda _: None,
            resolve_launch=lambda q, extra_args=(): (["orca-slicer", *extra_args], {}, "desktop:orca-slicer"),
            spawn_fn=spawn,
            clock_fn=lambda: 0.0,
            perception=type("P", (), {"wait_visual_ready": staticmethod(fake_wait_ready)})(),
        )
        res = _call_tool(server, "kessel_launch", {
            "app": "orca-slicer", "args": ["/home/user/model.stl"], "settle_ms": 200,
        })
        self.assertFalse(res["isError"])
        self.assertEqual(spawned, [["orca-slicer", "/home/user/model.stl"]])
        self.assertIn("window=0xmain", res["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
