"""``kessel serve-mcp``: JSON-RPC 2.0 / MCP protocol, multimodal inspect, one coordinate space, safety.

Stdlib + ``tests.unit.stdio_mock`` only (no ``gi``/``PIL``/``mcp``), so it runs under every interpreter.
"""

from __future__ import annotations

import ast
import contextlib
import io
import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

from kessel.adapters.mcp import SUPPORTED_PROTOCOL_VERSIONS, TOOL_DEFINITIONS, McpServer, serve
from kessel.adapters.mcp import server as mcp_server
from kessel.adapters.mcp.compact import abbreviate_role, display_token
from kessel.cli.main import build_parser
from kessel.core.engine import KesselEngine
from kessel.core.safety import RiskGuard
from kessel.core.types import Snapshot
from tests.unit.stdio_mock import (
    HYBRID_ORIGIN,
    PRUSA_ORIGIN,
    WINDOW_ID,
    StdioMockDriver,
    make_driver,
    make_hybrid_driver,
    make_prusa_driver,
)

REPO = Path(__file__).resolve().parents[2]
MCP_DIR = REPO / "kessel" / "adapters" / "mcp"
# Isolate these tests from a live Talaria pizarra overlay: point the optional annotate socket at a
# path that cannot exist so tools/list is deterministic regardless of the running desktop.
MISSING_ANNOTATE_SOCKET = os.path.join(os.path.dirname(__file__), "no-such-pizarra.sock")
SERVER = [sys.executable, "-m", "kessel.cli.main", "serve-mcp", "--driver", "tests.unit.stdio_mock:make_driver"]
TOOL_NAMES = {
    "kessel_doctor", "kessel_windows", "kessel_run", "kessel_launch", "kessel_focus", "kessel_move",
    "kessel_inspect", "kessel_capture", "kessel_press", "kessel_fill", "kessel_keys", "kessel_type",
    "kessel_click_xy", "kessel_scroll", "kessel_media",
}


class OccludedMockDriver(StdioMockDriver):
    """A window hidden behind another one: the grab is refused, nothing is seen."""

    def __init__(self, *args, note="window_occluded: another window covers it", **kwargs):
        super().__init__(*args, **kwargs)
        self.note = note

    def capture_visual(self, window=None, *, annotate_som=True):
        self.calls.append(("capture_visual", annotate_som))
        return Snapshot("", window, [], mode="vision", note=self.note)


class NoisyMockDriver(StdioMockDriver):
    """A driver (or GTK) that prints to stdout: it must land on stderr, never in the protocol."""

    def doctor(self):
        print("debug noise from doctor")
        return super().doctor()

    def inspect(self, window=None, *, seen_only=True, max_elements=200):
        print("debug noise from inspect")
        return super().inspect(window, seen_only=seen_only, max_elements=max_elements)


def make_noisy_driver() -> NoisyMockDriver:
    base = make_driver()
    return NoisyMockDriver(base.elements, base.windows)


def _opaque_driver(cls=StdioMockDriver, **kwargs):
    return cls([], make_driver().windows, **kwargs)


def _child_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(REPO), env.get("PYTHONPATH"))))
    env["KESSEL_ANNOTATE_SOCKET"] = MISSING_ANNOTATE_SOCKET
    return env


class McpTestCase(unittest.TestCase):
    def setUp(self) -> None:
        patcher = mock.patch.dict(os.environ, {"KESSEL_ANNOTATE_SOCKET": MISSING_ANNOTATE_SOCKET})
        patcher.start()
        self.addCleanup(patcher.stop)

    def make(self, driver=None, risk_mode: str = "enforce") -> McpServer:
        self.driver = driver if driver is not None else make_driver()
        self.server = McpServer(KesselEngine(self.driver, risk_guard=RiskGuard(risk_mode)))
        self._ids = 0
        return self.server

    def rpc(self, method, params=None, *, raw: str | None = None):
        self._ids += 1
        msg = {"jsonrpc": "2.0", "id": self._ids, "method": method}
        if params is not None:
            msg["params"] = params
        return self.server.handle_line(raw if raw is not None else json.dumps(msg))

    def call(self, name, **arguments):
        response = self.rpc("tools/call", {"name": name, "arguments": arguments})
        self.assertNotIn("error", response, response)
        return response["result"]

    def call_json(self, name, **arguments):
        result = self.call(name, **arguments)
        self.assertEqual(result["content"][0]["type"], "text")
        return result, json.loads(result["content"][0]["text"])

    def error_code(self, name, **arguments):
        response = self.rpc("tools/call", {"name": name, "arguments": arguments})
        self.assertNotIn("result", response, response)
        return response["error"]["code"]

    def inspect(self, **arguments):
        result = self.call("kessel_inspect", **arguments)
        self.assertFalse(result["isError"], result)
        return result, result["content"][0]["text"]


# ---------------------------------------------------------------------------
# JSON-RPC 2.0 / MCP
# ---------------------------------------------------------------------------


class ProtocolTests(McpTestCase):
    def setUp(self):
        super().setUp()
        self.make()

    def test_initialize_negotiates_supported_versions(self):
        self.assertEqual(SUPPORTED_PROTOCOL_VERSIONS, ("2025-06-18", "2025-03-26", "2024-11-05"))
        for version in SUPPORTED_PROTOCOL_VERSIONS:
            result = self.rpc("initialize", {"protocolVersion": version, "capabilities": {},
                                             "clientInfo": {"name": "test", "version": "1"}})["result"]
            self.assertEqual(result["protocolVersion"], version)
        for wanted in ("1999-01-01", None, 42):
            params = {} if wanted is None else {"protocolVersion": wanted}
            self.assertEqual(self.rpc("initialize", params)["result"]["protocolVersion"], "2025-03-26")

    def test_initialize_advertises_tools_server_info_and_instructions(self):
        from kessel import __version__

        response = self.rpc("initialize", {"protocolVersion": "2025-06-18"})
        self.assertEqual(response["jsonrpc"], "2.0")
        self.assertEqual(response["id"], self._ids)
        result = response["result"]
        self.assertEqual(result["capabilities"], {"tools": {"listChanged": False}})
        self.assertEqual(result["serverInfo"], {"name": "kessel", "version": __version__})
        self.assertIn("kessel_inspect", result["instructions"])
        self.assertIn("capture-relative logical pixels", result["instructions"])

    def test_notifications_get_no_response(self):
        lines = [
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1}},
            {"jsonrpc": "2.0", "method": "notifications/whatever"},
            {"jsonrpc": "2.0", "method": "tools/call", "params": {"name": "kessel_press", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 7, "method": "ping"},
        ]
        stdin = io.StringIO("".join(json.dumps(m) + "\n" for m in lines) + "\n   \n")
        out = io.StringIO()
        self.assertEqual(serve(engine=KesselEngine(make_driver()), stdin=stdin, stdout=out), 0)
        self.assertEqual(out.getvalue().splitlines(), ['{"jsonrpc":"2.0","id":7,"result":{}}'])
        for message in lines[:4]:
            self.assertIsNone(self.server.handle_line(json.dumps(message)))

    def test_ping_returns_empty_object(self):
        self.assertEqual(self.rpc("ping"), {"jsonrpc": "2.0", "id": self._ids, "result": {}})
        self.assertEqual(self.server.handle_line('{"jsonrpc":"2.0","id":"abc","method":"ping"}')["id"], "abc")

    def test_tools_list_is_complete_and_valid(self):
        tools = self.rpc("tools/list")["result"]["tools"]
        self.assertIs(tools, TOOL_DEFINITIONS)
        self.assertEqual({t["name"] for t in tools}, TOOL_NAMES)
        self.assertEqual(len(tools), len(TOOL_NAMES))
        json.dumps(tools)  # serializable
        for tool in tools:
            self.assertTrue(tool["name"].startswith("kessel_"))
            self.assertTrue(tool["description"].strip())
            schema = tool["inputSchema"]
            self.assertEqual(schema["type"], "object")
            self.assertEqual(schema["$schema"], "http://json-schema.org/draft-07/schema#")
            self.assertIsInstance(schema["properties"], dict)
            self.assertTrue(set(schema.get("required", ())) <= set(schema["properties"]), tool["name"])
            for prop in schema["properties"].values():
                self.assertIn("type", prop)
                if "enum" in prop and "default" in prop:
                    self.assertIn(prop["default"], prop["enum"])
        by_name = {t["name"]: t["inputSchema"] for t in tools}
        self.assertEqual(by_name["kessel_press"]["required"], ["index"])
        self.assertEqual(by_name["kessel_fill"]["required"], ["index", "text"])
        self.assertEqual(by_name["kessel_move"]["required"], ["window", "workspace"])
        self.assertEqual(by_name["kessel_focus"]["properties"]["window"]["type"], "string")
        for schema in by_name.values():
            for prop in schema["properties"].values():
                self.assertIsInstance(prop["type"], str)  # scalar types for Gemini/OpenAI/Claude compatibility
        self.assertEqual(by_name["kessel_press"]["properties"]["delivery_mode"]["enum"], ["background", "foreground"])
        self.assertNotIn("required", by_name["kessel_doctor"])

    def test_parse_error(self):
        response = self.rpc(None, raw="{nope\n")
        self.assertEqual(response["error"]["code"], -32700)
        self.assertIsNone(response["id"])

    def test_invalid_requests(self):
        for raw in ('[]', '"ping"', '42', 'null',
                    '{"jsonrpc": "1.0", "id": 1, "method": "ping"}',
                    '{"jsonrpc": "2.0", "id": 1}',
                    '{"jsonrpc": "2.0", "id": 1, "method": 5}',
                    '{"jsonrpc": "2.0", "id": 1, "method": "ping", "params": [1, 2]}',
                    '{"jsonrpc": "2.0", "id": {"a": 1}, "method": "ping"}',
                    '{"jsonrpc": "2.0", "id": true, "method": "ping"}'):
            response = self.server.handle_line(raw)
            self.assertEqual(response["error"]["code"], -32600, raw)
            self.assertEqual(response["jsonrpc"], "2.0")
        self.assertEqual(self.server.handle_line('{"jsonrpc": "1.0", "id": 3, "method": "ping"}')["id"], 3)
        self.assertEqual(self.server.handle_line('{"id": 4, "method": "ping"}')["result"], {})  # jsonrpc optional

    def test_method_not_found(self):
        for method in ("explode", "resources/list", "notifications/initialized"):  # with an id it is a request
            self.assertEqual(self.rpc(method)["error"]["code"], -32601, method)

    def test_invalid_params(self):
        self.assertEqual(self.error_code("kessel_nope"), -32602)
        self.assertEqual(self.rpc("tools/call", {"arguments": {}})["error"]["code"], -32602)
        self.assertEqual(self.rpc("tools/call", {"name": "kessel_windows", "arguments": [1]})["error"]["code"],
                         -32602)
        cases = [
            ("kessel_press", {}),                                        # missing index
            ("kessel_press", {"index": "0"}),                            # wrong type
            ("kessel_press", {"index": True}),                           # bool is not an integer
            ("kessel_press", {"index": 1.5}),
            ("kessel_press", {"index": -1}),                             # below minimum
            ("kessel_press", {"index": 0, "delivery_mode": "sideways"}),  # bad enum
            ("kessel_press", {"index": 0, "confirmed": "yes"}),
            ("kessel_press", {"index": 0, "bogus": 1}),                  # unknown argument
            ("kessel_fill", {"index": 0}),
            ("kessel_focus", {}),
            ("kessel_focus", {"window": ["a"]}),
            ("kessel_move", {"window": "kitty"}),
            ("kessel_keys", {"combo": 5}),
            ("kessel_click_xy", {"x": 1}),
            ("kessel_click_xy", {"x": "1", "y": 2}),
            ("kessel_click_xy", {"x": 1, "y": 2, "button": "thumb"}),
            ("kessel_click_xy", {"x": 1, "y": 2, "coord_space": "screen"}),
            ("kessel_scroll", {}),
            ("kessel_scroll", {"direction": "sideways"}),
            ("kessel_scroll", {"direction": "up", "x": 5}),               # x without y
            ("kessel_scroll", {"direction": "up", "y": 5}),
            ("kessel_inspect", {"max_elements": 0}),
            ("kessel_media", {"action": "rewind"}),
        ]
        for name, arguments in cases:
            self.assertEqual(self.error_code(name, **arguments), -32602, (name, arguments))
        self.assertEqual(self.driver.calls_named("press"), [])
        self.assertEqual(self.driver.calls_named("scroll"), [])

    def test_missing_or_null_arguments_mean_empty(self):
        for params in ({"name": "kessel_windows"}, {"name": "kessel_windows", "arguments": None}):
            self.assertFalse(self.rpc("tools/call", params)["result"]["isError"])
        result, body = self.call_json("kessel_scroll", direction="up", x=None, y=None, window=None)
        self.assertEqual(body["code"], "foreground_required")  # nulls dropped, x/y both absent
        self.assertEqual(self.call("kessel_press", index=0.0)["isError"], True)  # 0.0 is an integer; no inspect yet

    def test_internal_error_never_kills_the_session(self):
        def boom():
            raise RuntimeError("driver exploded")
        self.driver.list_windows = boom
        response = self.rpc("tools/call", {"name": "kessel_windows"})
        self.assertEqual(response["error"]["code"], -32603)
        self.assertIn("driver exploded", response["error"]["message"])
        self.assertEqual(self.rpc("ping")["result"], {})

    def test_doctor_windows_focus_move_media(self):
        result, body = self.call_json("kessel_doctor")
        self.assertFalse(result["isError"])
        self.assertEqual((body["ok"], body["driver"], body["risk_mode"]), (True, "mock", "enforce"))
        self.assertEqual(body["checks"][0]["name"], "mock")

        self.driver.windows[0].focused, self.driver.windows[1].focused = False, True
        result, windows = self.call_json("kessel_windows")
        self.assertFalse(result["isError"])
        self.assertEqual([w["id"] for w in windows], ["0x2", WINDOW_ID])  # focused first

        result, body = self.call_json("kessel_focus", window="brave-browser")
        self.assertFalse(result["isError"])
        self.assertTrue(body["ok"])
        self.assertEqual(self.driver.calls_named("focus_window"), [("focus_window", WINDOW_ID)])
        result, body = self.call_json("kessel_focus", window=4343)  # pid as an integer
        self.assertEqual(self.driver.calls_named("focus_window")[-1], ("focus_window", "0x2"))
        result, body = self.call_json("kessel_focus", window="no-such-app")
        self.assertTrue(result["isError"])
        self.assertEqual(body["code"], "window_not_found")

        result, body = self.call_json("kessel_move", window="kitty", workspace="3", follow=True)
        self.assertFalse(result["isError"])
        self.assertEqual(self.driver.calls_named("move_window"), [("move_window", "0x2", "3", True)])

        result, players = self.call_json("kessel_media")
        self.assertEqual(players[0]["player"], "spotify")
        self.assertEqual(self.call_json("kessel_media", player="SPOT")[1][0]["player"], "spotify")
        self.assertEqual(self.call_json("kessel_media", player="vlc")[1], [])
        result, body = self.call_json("kessel_media", action="next", player="spotify")
        self.assertFalse(result["isError"])
        self.assertEqual(self.driver.calls_named("media_control"), [("media_control", "next", "spotify")])

    def test_failed_doctor_is_an_error_result(self):
        from kessel.core.types import DoctorCheck

        self.driver.doctor = lambda: [DoctorCheck("atspi", False, "bus down")]
        result, body = self.call_json("kessel_doctor")
        self.assertTrue(result["isError"])
        self.assertFalse(body["ok"])

    def test_adapter_imports_only_stdlib_and_kessel_core(self):
        allowed_kessel = ("kessel", "kessel.core", "kessel.cli.stdio_server", "kessel.adapters.mcp")
        forbidden = {"gi", "PIL", "mcp", "pydantic", "anyio"}
        for path in MCP_DIR.glob("*.py"):
            for node in ast.walk(ast.parse(path.read_text())):
                names = [a.name for a in node.names] if isinstance(node, ast.Import) else \
                    [node.module] if isinstance(node, ast.ImportFrom) and node.module else []
                for name in names:
                    self.assertNotIn(name.split(".")[0], forbidden, path)
                    self.assertNotIn("hermes", name, path)
                    if name.split(".")[0] == "kessel":
                        self.assertTrue(any(name == a or name.startswith(a + ".") for a in allowed_kessel[1:])
                                        or name == "kessel", (path, name))

    def test_cli_parser_has_serve_mcp(self):
        args = build_parser().parse_args(["serve-mcp", "--risk-mode", "off", "--idle-timeout", "1.5",
                                          "--driver", "x:y"])
        self.assertEqual((args.command, args.risk_mode, args.idle_timeout, args.driver),
                         ("serve-mcp", "off", 1.5, "x:y"))
        defaults = build_parser().parse_args(["serve-mcp"])
        self.assertEqual((defaults.risk_mode, defaults.idle_timeout), ("enforce", 0.0))

    def test_cli_main_dispatches_to_serve_mcp(self):
        from kessel.cli import main as cli

        engine = KesselEngine(make_driver())
        with mock.patch.object(mcp_server, "serve", return_value=0) as fake:
            self.assertEqual(cli.main(["serve-mcp", "--risk-mode", "delegated", "--idle-timeout", "2"],
                                      engine=engine), 0)
        fake.assert_called_once_with(engine=engine, risk_mode="delegated", driver_spec=None, idle_timeout=2.0)

    def test_broken_stdout_exits_cleanly(self):
        class Broken(io.StringIO):
            def write(self, s):
                raise BrokenPipeError

        stdin = io.StringIO('{"jsonrpc":"2.0","id":1,"method":"ping"}\n{"jsonrpc":"2.0","id":2,"method":"ping"}\n')
        self.assertEqual(serve(engine=KesselEngine(make_driver()), stdin=stdin, stdout=Broken()), 0)

    def test_keyboard_interrupt_exits_cleanly(self):
        class Interrupting(io.StringIO):
            def __iter__(self):
                raise KeyboardInterrupt

        self.assertEqual(serve(engine=KesselEngine(make_driver()), stdin=Interrupting(), stdout=io.StringIO()), 0)

    def test_serve_sets_risk_mode(self):
        engine = KesselEngine(make_driver())
        serve(engine=engine, risk_mode="off", stdin=io.StringIO(""), stdout=io.StringIO())
        self.assertEqual(engine.risk_guard.mode, "off")

    def test_stray_prints_go_to_stderr(self):
        out, err = io.StringIO(), io.StringIO()
        stdin = io.StringIO('{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"kessel_doctor"}}\n'
                            '{"jsonrpc":"2.0","id":2,"method":"ping"}\n')
        with mock.patch.object(sys, "stdout", new=out), mock.patch.object(sys, "stderr", new=err):
            self.assertEqual(serve(engine=KesselEngine(make_noisy_driver()), stdin=stdin), 0)
            self.assertIs(sys.stdout, out)  # restored
        self.assertEqual([json.loads(line)["id"] for line in out.getvalue().splitlines()], [1, 2])
        self.assertEqual(err.getvalue(), "debug noise from doctor\n")


# ---------------------------------------------------------------------------
# Multimodal output and the single capture-relative coordinate space
# ---------------------------------------------------------------------------


class MultimodalTests(McpTestCase):
    def test_structured_app_returns_text_only_with_relative_rects(self):
        self.make()
        result, text = self.inspect()
        self.assertEqual(len(result["content"]), 1)
        self.assertEqual([b["type"] for b in result["content"]], ["text"])
        snap = self.server.engine.snapshots.get(self.server.engine.snapshots.latest_snapshot_id)
        self.assertIn(f"snapshot_id: {snap.snapshot_id}", text)
        self.assertIn("driver: mock", text)
        self.assertIn(f"window: brave-browser — X - Brave ({WINDOW_ID})", text)
        self.assertIn("size: 640x480", text)
        self.assertIn("coords: image/window-relative logical pixels (0..640, 0..480);", text)
        self.assertNotIn("origin=100,200", text)
        self.assertIn("truncated: false", text)
        self.assertIn(f"[0] btn|OK||10.4,20 80x30|{display_token(snap.elements[0].token)}", text)
        self.assertIn(f"[1] btn|Post||-|{display_token(snap.elements[1].token)}", text)
        self.assertIn(f"[2] ent|What's happening?||-|{display_token(snap.elements[2].token)}|ed", text)
        self.assertNotIn("capture_visual", [c[0] for c in self.driver.calls])
        self.assertEqual(self.server._last_capture_origin, (100.0, 200.0))
        self.assertEqual(self.server._last_capture_size, (640, 480))

    def test_include_image_on_a_structured_app(self):
        self.make()
        result, text = self.inspect(include_image=True)
        self.assertEqual([b["type"] for b in result["content"]], ["text", "image"])
        self.assertNotIn("hybrid_ui", text)
        self.assertEqual(result["content"][1]["mimeType"], "image/png")

    def _hybrid_roundtrip(self, driver, origin, first_rect):
        self.make(driver)
        result, text = self.inspect()
        self.assertEqual([b["type"] for b in result["content"]], ["text", "image"])
        image = result["content"][1]
        self.assertEqual(image["mimeType"], "image/png")
        self.assertTrue(image["data"])
        self.assertIn("hybrid_ui", text)
        self.assertEqual(self.server._last_capture_origin, tuple(float(v) for v in origin))
        self.assertNotIn(f"origin={origin[0]},{origin[1]}", text)
        self.assertIn("image/window-relative logical pixels", text)
        store = self.server.engine.snapshots
        sid = text.split("snapshot_id: ", 1)[1].split()[0]
        snap = store.get(sid)
        self.assertTrue(snap.elements)  # the structured snapshot, not the visual one
        self.assertEqual(store.latest_snapshot_id, sid)
        first = snap.elements[0]
        self.assertIn(f"[0] {abbreviate_role(first.role)}|{first.label}||{first_rect}|{display_token(first.token)}", text)
        result, body = self.call_json("kessel_press", index=0, token=first.token, snapshot_id=sid)
        self.assertFalse(result["isError"], body)
        self.assertTrue(body["ok"])
        result, body = self.call_json("kessel_press", index=0, token=first.token)  # latest == structured
        self.assertFalse(result["isError"], body)
        return text

    def test_hybrid_orcaslicer_returns_text_and_png_and_press_works(self):
        text = self._hybrid_roundtrip(make_hybrid_driver(), HYBRID_ORIGIN, "10,0 60x20")
        self.assertIn(("capture_visual", False), self.driver.calls)  # plain PNG: no SoM renumbering
        self.assertIn("size: 420x300", text)
        self.assertIn("[1] spin|||10,22 60x20|", text)

    def test_hybrid_prusaslicer_returns_text_and_png_and_press_works(self):
        text = self._hybrid_roundtrip(make_prusa_driver(), PRUSA_ORIGIN, "20,40 80x24")
        self.assertIn("[0] pbtn|Plater|", text)
        self.assertIn("size: 1920x1056", text)

    def test_hybrid_with_failed_screenshot_keeps_structured_controls(self):
        base = make_hybrid_driver()
        self.make(OccludedMockDriver(base.elements, base.windows))
        result, text = self.inspect()
        self.assertEqual([b["type"] for b in result["content"]], ["text"])
        self.assertIn("window_occluded", text)
        self.assertIn("[36] lbl|Layer height|", text)
        self.assertEqual(self.server._last_capture_origin, tuple(float(v) for v in HYBRID_ORIGIN))

    def test_hybrid_screenshot_exception_keeps_structured_controls(self):
        self.make(make_hybrid_driver())

        def boom(window=None, *, annotate_som=True):
            raise RuntimeError("grim crashed")
        self.driver.capture_visual = boom
        result, text = self.inspect()
        self.assertEqual(len(result["content"]), 1)
        self.assertIn("screenshot failed: RuntimeError: grim crashed", text)

    def test_hybrid_detection_is_skipped_without_fallback_visual(self):
        self.make(make_hybrid_driver())
        result, _ = self.inspect(fallback_visual=False)
        self.assertEqual(len(result["content"]), 1)
        self.assertEqual(self.driver.calls_named("capture_visual"), [])

    def test_opaque_app_falls_back_to_visual(self):
        self.make(_opaque_driver())
        result, text = self.inspect()
        self.assertEqual([b["type"] for b in result["content"]], ["text", "image"])
        self.assertEqual(result["content"][1], {"type": "image", "data": "AAAA", "mimeType": "image/png"})
        self.assertIn("did not expose accessible controls", text)
        self.assertEqual(self.server._last_capture_origin, (100.0, 200.0))

    def test_opaque_app_without_fallback_returns_text_only(self):
        self.make(_opaque_driver())
        result, text = self.inspect(fallback_visual=False)
        self.assertEqual([b["type"] for b in result["content"]], ["text"])
        self.assertEqual(self.driver.calls_named("capture_visual"), [])
        self.assertIsNone(self.server._last_capture_origin)  # nothing seen: no origin

    def test_occluded_window_is_an_error_without_phantom_origin(self):
        self.make(_opaque_driver(OccludedMockDriver))
        self.server._last_capture_origin, self.server._last_capture_size = (5.0, 5.0), (10, 10)
        result, body = self.call_json("kessel_inspect")
        self.assertTrue(result["isError"])
        self.assertEqual(body["code"], "window_occluded")
        self.assertIn("another window covers it", body["message"])
        self.assertEqual(len(result["content"]), 1)
        self.assertIsNone(self.server._last_capture_origin)
        self.assertIsNone(self.server._last_capture_size)

    def test_failed_capture_without_occlusion_is_capture_failed(self):
        self.make(_opaque_driver(OccludedMockDriver, note="grim: no output"))
        result, body = self.call_json("kessel_inspect")
        self.assertTrue(result["isError"])
        self.assertEqual(body["code"], "capture_failed")

    def test_explicit_unknown_window_never_falls_back_to_focused(self):
        self.make()
        for tool in ("kessel_inspect", "kessel_capture"):
            result, body = self.call_json(tool, window="no-such-app")
            self.assertTrue(result["isError"])
            self.assertEqual(body["code"], "window_not_found")
        self.assertEqual(self.driver.calls_named("inspect"), [])
        self.assertEqual(self.driver.calls_named("capture_visual"), [])

    def test_inspect_targets_an_explicit_window(self):
        self.make()
        self.inspect(window="kitty", seen_only=False, max_elements=5)
        self.assertEqual(len(self.driver.calls_named("inspect")), 1)

    def test_capture_returns_text_and_png(self):
        self.make(make_hybrid_driver())
        result = self.call("kessel_capture")
        self.assertFalse(result["isError"])
        self.assertEqual([b["type"] for b in result["content"]], ["text", "image"])
        self.assertEqual(result["content"][1]["mimeType"], "image/png")
        self.assertEqual(result["content"][1]["data"], "BBBB")
        self.assertNotIn("origin=1690,969", result["content"][0]["text"])
        self.assertIn("(0..420, 0..300)", result["content"][0]["text"])
        self.assertEqual(self.driver.calls[-1], ("capture_visual", False))  # annotate_som default false
        self.call("kessel_capture", window=WINDOW_ID, annotate_som=True)
        self.assertEqual(self.driver.calls[-1], ("capture_visual", True))
        self.assertEqual(self.server._last_capture_size, (420, 300))

    def test_capture_failures(self):
        for note, code in (("window_occluded: covered", "window_occluded"), ("", "capture_failed")):
            self.make(_opaque_driver(OccludedMockDriver, note=note))
            self.server._last_capture_origin, self.server._last_capture_size = (1.0, 1.0), (2, 2)
            result, body = self.call_json("kessel_capture")
            self.assertTrue(result["isError"])
            self.assertEqual(body["code"], code)
            self.assertIsNone(self.server._last_capture_origin)
            self.assertIsNone(self.server._last_capture_size)

    def test_click_and_scroll_translate_relative_coordinates(self):
        self.make()
        self.inspect()  # origin 100,200
        result, body = self.call_json("kessel_click_xy", x=10, y=20, delivery_mode="foreground")
        self.assertFalse(result["isError"])
        self.assertEqual(body["data"], {"x": 110, "y": 220})  # global = origin + pixel
        self.assertEqual(self.driver.calls_named("click_xy")[-1], ("click_xy", 110, 220))
        result, body = self.call_json("kessel_click_xy", x=10, y=20, coord_space="global",
                                      delivery_mode="foreground", button="right", click_count=2)
        self.assertEqual(body["data"], {"x": 10, "y": 20})

        self.make(make_hybrid_driver())
        self.call("kessel_capture")  # origin 1690,969
        result, body = self.call_json("kessel_scroll", direction="down", amount=5, x=10, y=20,
                                      delivery_mode="foreground")
        self.assertFalse(result["isError"])
        self.assertEqual(body["data"], {"x": 1700.0, "y": 989.0})
        result, body = self.call_json("kessel_scroll", direction="up", x=10, y=20, coord_space="global",
                                      delivery_mode="foreground")
        self.assertEqual(body["data"], {"x": 10, "y": 20})
        result, body = self.call_json("kessel_scroll", direction="up", delivery_mode="foreground")
        self.assertEqual(body["data"], {"x": None, "y": None})

    def test_without_a_capture_coordinates_are_literal(self):
        self.make()
        result, body = self.call_json("kessel_click_xy", x=3, y=4, delivery_mode="foreground")
        self.assertEqual(body["data"], {"x": 3, "y": 4})

    def test_failed_inspect_after_capture_drops_the_old_origin(self):
        driver = _opaque_driver(OccludedMockDriver)
        self.make(driver)
        self.server._last_capture_origin, self.server._last_capture_size = (100.0, 200.0), (640, 480)
        self.call("kessel_inspect")
        result, body = self.call_json("kessel_click_xy", x=3, y=4, delivery_mode="foreground")
        self.assertEqual(body["data"], {"x": 3, "y": 4})  # no phantom translation

    def test_needs_visual_supplement(self):
        from kessel.core.types import Element

        f = mcp_server.needs_visual_supplement
        self.assertTrue(f([]))
        self.assertTrue(f([Element(0, "spin button")] * 4 + [Element(0, "label", "x")] * 1, 10, 10))  # 20 %
        self.assertFalse(f([Element(0, "button", "a")] * 3 + [Element(0, "button")], 10, 10))  # 75 %, small
        self.assertTrue(f([Element(0, "button", "a")] * 8, 800, 500))  # few controls, big window
        self.assertFalse(f([Element(0, "button", "a")] * 9, 800, 500))
        self.assertFalse(f([Element(0, "button", "a")] * 8, 100, 100))


# ---------------------------------------------------------------------------
# Safety: RiskGuard, SnapshotStore tokens, freshness, delivery_mode
# ---------------------------------------------------------------------------


class SafetyTests(McpTestCase):
    def tokens(self):
        _, text = self.inspect(fallback_visual=False)
        snap = self.server.engine.snapshots.get(self.server.engine.snapshots.latest_snapshot_id)
        return snap.snapshot_id, [e.token for e in snap.elements]

    def test_post_requires_confirmation_in_enforce(self):
        self.make()
        sid, tokens = self.tokens()
        result, body = self.call_json("kessel_press", index=1, token=tokens[1], snapshot_id=sid)
        self.assertTrue(result["isError"])
        self.assertEqual(body["code"], "confirmation_required")
        self.assertIn("confirmed=true", body["hint"])
        self.assertEqual(self.driver.calls_named("press"), [])
        result, body = self.call_json("kessel_press", index=1, token=tokens[1], snapshot_id=sid, confirmed=True)
        self.assertFalse(result["isError"])
        self.assertTrue(body["ok"])
        self.assertEqual((body["verified"], body["effect"], body["path"]), (True, "confirmed", "atspi_action"))
        self.assertNotIn("hint", body)

    def test_delegated_and_off_let_post_through(self):
        for mode in ("delegated", "off"):
            self.make(risk_mode=mode)
            sid, tokens = self.tokens()
            result, body = self.call_json("kessel_press", index=1, token=tokens[1], snapshot_id=sid)
            self.assertFalse(result["isError"], mode)
            self.assertTrue(body["ok"])

    def test_stale_elements(self):
        self.make()
        sid, tokens = self.tokens()
        for arguments in ({"index": 0, "token": "0" * 16}, {"index": 99}, {"index": 0, "snapshot_id": "gone"}):
            result, body = self.call_json("kessel_press", **arguments)
            self.assertTrue(result["isError"], arguments)
            self.assertEqual(body["code"], "stale_element")
            self.assertIn("kessel_inspect", body["hint"])
        self.driver.fresh = (False, "label changed")
        result, body = self.call_json("kessel_press", index=0, token=tokens[0], snapshot_id=sid)
        self.assertTrue(result["isError"])
        self.assertEqual(body["code"], "stale_element")
        self.assertIn("label changed", body["message"])
        self.assertEqual(self.driver.calls_named("press"), [])

    def test_press_before_any_inspect_is_stale(self):
        self.make()
        result, body = self.call_json("kessel_press", index=0)
        self.assertTrue(result["isError"])
        self.assertEqual(body["code"], "stale_element")

    def test_react_fill_escalates_to_foreground(self):
        self.make()
        sid, tokens = self.tokens()
        result, body = self.call_json("kessel_fill", index=2, text="hola", token=tokens[2], snapshot_id=sid)
        self.assertTrue(result["isError"])
        self.assertEqual(body["code"], "foreground_required")
        self.assertIn("delivery_mode='foreground'", body["hint"])
        result, body = self.call_json("kessel_fill", index=2, text="hola", token=tokens[2], snapshot_id=sid,
                                      delivery_mode="foreground")
        self.assertFalse(result["isError"])
        self.assertEqual((body["readback"], body["verified"], body["delivery_mode"]), ("hola", True, "foreground"))

    def test_fill_with_submit_on_risky_field_needs_confirmation(self):
        self.make()
        sid, tokens = self.tokens()
        result, body = self.call_json("kessel_fill", index=1, text="x", token=tokens[1], snapshot_id=sid,
                                      submit=True)
        self.assertEqual(body["code"], "confirmation_required")

    def test_background_raw_input_never_steals_focus(self):
        self.make()
        calls = [("kessel_keys", {"combo": "ctrl+l"}), ("kessel_type", {"text": "hola"}),
                 ("kessel_click_xy", {"x": 1, "y": 2}), ("kessel_scroll", {"direction": "down"})]
        for name, arguments in calls:
            for extra in ({}, {"delivery_mode": "background"}):
                result, body = self.call_json(name, window="kitty", **arguments, **extra)
                self.assertTrue(result["isError"], name)
                self.assertEqual(body["code"], "foreground_required", name)
                self.assertIn("delivery_mode='foreground'", body["hint"])
        self.assertEqual(self.driver.calls_named("focus_window"), [])
        self.assertEqual(self.driver.calls_named("click_xy"), [])
        self.assertEqual(self.driver.calls_named("scroll"), [])

    def test_foreground_keys_and_type_focus_the_window_first(self):
        self.make()
        for name, arguments in (("kessel_keys", {"combo": "ctrl+l"}), ("kessel_type", {"text": "hola"})):
            result, body = self.call_json(name, window="kitty", delivery_mode="foreground", **arguments)
            self.assertFalse(result["isError"], body)
            self.assertTrue(body["ok"])
            self.assertEqual(body["path"], "wtype")
        self.assertEqual(self.driver.calls_named("focus_window"), [("focus_window", "0x2")] * 2)

    def test_foreground_without_window_does_not_focus(self):
        self.make()
        result, body = self.call_json("kessel_keys", combo="Return", delivery_mode="foreground")
        self.assertFalse(result["isError"])
        self.assertEqual(self.driver.calls_named("focus_window"), [])

    def test_foreground_with_unknown_window_aborts(self):
        self.make()
        for name, arguments in (("kessel_keys", {"combo": "ctrl+l"}), ("kessel_type", {"text": "hola"}),
                                ("kessel_click_xy", {"x": 1, "y": 2}), ("kessel_scroll", {"direction": "up"})):
            result, body = self.call_json(name, window="no-such-app", delivery_mode="foreground", **arguments)
            self.assertTrue(result["isError"], name)
            self.assertEqual(body["code"], "window_not_found")
        self.assertEqual(self.driver.calls_named("click_xy"), [])
        self.assertEqual(self.driver.calls_named("scroll"), [])

    def test_foreground_focus_failure_aborts(self):
        from kessel.core.types import ActionResult

        self.make()
        self.driver.focus_window = lambda wid: ActionResult(False, "focus_window", code="focus_failed",
                                                            message="compositor refused")
        result, body = self.call_json("kessel_type", text="x", window="kitty", delivery_mode="foreground")
        self.assertTrue(result["isError"])
        self.assertEqual(body["code"], "focus_failed")

    def test_foreground_click_and_scroll_focus_first(self):
        self.make()
        self.call_json("kessel_click_xy", x=1, y=2, window="kitty", delivery_mode="foreground")
        self.call_json("kessel_scroll", direction="up", window=WINDOW_ID, delivery_mode="foreground")
        self.assertEqual(self.driver.calls_named("focus_window"), [("focus_window", "0x2"), ("focus_window", WINDOW_ID)])


# ---------------------------------------------------------------------------
# Real subprocess: `kessel serve-mcp`
# ---------------------------------------------------------------------------


class SubprocessTests(unittest.TestCase):
    def spawn(self, *extra: str, cmd=None, stderr=subprocess.DEVNULL) -> subprocess.Popen:
        proc = subprocess.Popen(
            [*(cmd or SERVER), *extra], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr,
            text=True, encoding="utf-8", env=_child_env(), cwd=REPO,
        )

        def cleanup():
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    with contextlib.suppress(OSError):
                        stream.close()

        self.addCleanup(cleanup)
        self._ids = 0
        return proc

    def send(self, proc, message: dict) -> None:
        proc.stdin.write(json.dumps(message) + "\n")
        proc.stdin.flush()

    def rpc(self, proc, method, params=None):
        self._ids += 1
        self.send(proc, {"jsonrpc": "2.0", "id": self._ids, "method": method, "params": params or {}})
        response = json.loads(proc.stdout.readline())
        self.assertEqual(response["id"], self._ids)  # nothing else (no notification reply) came first
        return response

    def tool(self, proc, name, **arguments):
        result = self.rpc(proc, "tools/call", {"name": name, "arguments": arguments})["result"]
        return result, json.loads(result["content"][0]["text"]) if result["content"][0]["text"][:1] in "[{" else None

    def test_end_to_end_session(self):
        proc = self.spawn()
        init = self.rpc(proc, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                             "clientInfo": {"name": "e2e", "version": "0"}})["result"]
        self.assertEqual(init["protocolVersion"], "2025-06-18")
        self.assertEqual(init["serverInfo"]["name"], "kessel")
        self.send(proc, {"jsonrpc": "2.0", "method": "notifications/initialized"})

        tools = self.rpc(proc, "tools/list")["result"]["tools"]
        self.assertEqual({t["name"] for t in tools}, TOOL_NAMES)

        result, windows = self.tool(proc, "kessel_windows")
        self.assertEqual([w["id"] for w in windows], [WINDOW_ID, "0x2"])

        result, _ = self.tool(proc, "kessel_inspect", window=WINDOW_ID)
        self.assertFalse(result["isError"])
        self.assertEqual([b["type"] for b in result["content"]], ["text"])
        text = result["content"][0]["text"]
        self.assertIn("10.4,20 80x30", text)
        sid = text.split("snapshot_id: ", 1)[1].split()[0]
        post_token = next(line for line in text.splitlines() if line.startswith("[1] ")).split("|")[4]

        result, body = self.tool(proc, "kessel_press", index=1, token=post_token, snapshot_id=sid)
        self.assertTrue(result["isError"])
        self.assertEqual(body["code"], "confirmation_required")
        result, body = self.tool(proc, "kessel_press", index=1, token=post_token, snapshot_id=sid, confirmed=True)
        self.assertFalse(result["isError"])
        self.assertTrue(body["ok"])

        self.assertEqual(self.rpc(proc, "explode")["error"]["code"], -32601)  # session survives errors
        proc.stdin.write("{nope\n")
        proc.stdin.flush()
        self.assertEqual(json.loads(proc.stdout.readline())["error"]["code"], -32700)

        proc.stdin.close()
        self.assertEqual(proc.wait(timeout=5), 0)
        self.assertEqual(proc.stdout.read(), "")  # nothing after the last response

    def test_idle_timeout_exits_by_itself(self):
        start = time.monotonic()
        proc = self.spawn("--idle-timeout", "0.25")
        self.assertEqual(proc.wait(timeout=5), 0)
        self.assertLess(time.monotonic() - start, 2.0)  # 0.25 s idle + interpreter start-up
        self.assertEqual(proc.stdout.read(), "")

    def test_idle_timeout_still_answers_pipelined_requests(self):
        proc = self.spawn("--idle-timeout", "0.25")
        proc.stdin.write('{"jsonrpc":"2.0","id":1,"method":"ping"}\n'
                         '{"jsonrpc":"2.0","method":"notifications/initialized"}\n'
                         '{"jsonrpc":"2.0","id":2,"method":"tools/list"}\n')
        proc.stdin.flush()
        self.assertEqual([json.loads(proc.stdout.readline())["id"] for _ in range(2)], [1, 2])
        self.assertEqual(proc.wait(timeout=5), 0)

    def test_stray_prints_go_to_stderr_not_the_protocol(self):
        cmd = [sys.executable, "-m", "kessel.cli.main", "serve-mcp", "--driver",
               "tests.unit.test_mcp_server:make_noisy_driver"]
        proc = self.spawn(cmd=cmd, stderr=subprocess.PIPE)
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "kessel_doctor"}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "kessel_inspect"}},
        ]
        out, err = proc.communicate("".join(json.dumps(r) + "\n" for r in requests), timeout=10)
        self.assertEqual(proc.returncode, 0)
        responses = [json.loads(line) for line in out.splitlines()]  # every stdout line is JSON-RPC
        self.assertEqual([r["id"] for r in responses], [1, 2, 3])
        self.assertTrue(all(r["jsonrpc"] == "2.0" for r in responses))
        self.assertIn("debug noise from doctor", err)
        self.assertIn("debug noise from inspect", err)
        self.assertNotIn("debug noise", out)

    def test_utf8_stdio_roundtrip_with_cp1252_locale(self):
        env = _child_env()
        env["PYTHONUTF8"] = "0"
        env["PYTHONIOENCODING"] = "cp1252"
        cmd = [sys.executable, "-m", "kessel.cli.main", "serve-mcp", "--driver",
               "tests.unit.stdio_mock:make_unicode_driver"]
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                env=env, cwd=REPO)

        def cleanup():
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                with contextlib.suppress(OSError):
                    stream.close()

        self.addCleanup(cleanup)
        text = "Kessel ñ € →"
        raw = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": "kessel_type", "arguments": {"text": text, "delivery_mode": "foreground"}}}
        escaped = {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                   "params": {"name": "kessel_type", "arguments": {"text": text, "delivery_mode": "foreground"}}}
        requests = [raw, escaped, {"jsonrpc": "2.0", "id": 3, "method": "ping"}]
        proc.stdin.write((
            json.dumps(raw, ensure_ascii=False) + "\n"
            + json.dumps(escaped, ensure_ascii=True) + "\n"
            + json.dumps(requests[2]) + "\n"
        ).encode("utf-8"))
        proc.stdin.close()
        out = proc.stdout.read().decode("utf-8")
        err = proc.stderr.read().decode("utf-8", "replace")
        proc.wait(timeout=10)
        self.assertEqual(proc.returncode, 0, err)
        lines = out.splitlines()
        self.assertEqual([json.loads(line)["id"] for line in lines], [1, 2, 3], out)
        for line in lines[:2]:
            result = json.loads(line)["result"]
            body = json.loads(result["content"][0]["text"])
            self.assertTrue(body["ok"], body)
            self.assertEqual(body["readback"], text)
            self.assertEqual(body["data"]["codepoints"], [ord(c) for c in text])
            self.assertIn(text, body["message"])

    def test_tools_allowlist_flag_trims_exposed_tools(self):
        proc = self.spawn("--tools", "kessel_run,kessel_windows,kessel_media,kessel_doctor")
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "kessel_doctor"}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "kessel_click_xy", "arguments": {"x": 1, "y": 1}}},
        ]
        out, _ = proc.communicate("".join(json.dumps(r) + "\n" for r in requests), timeout=10)
        self.assertEqual(proc.returncode, 0)
        responses = [json.loads(line) for line in out.splitlines()]
        names = [t["name"] for t in responses[0]["result"]["tools"]]
        self.assertEqual(names, ["kessel_doctor", "kessel_windows", "kessel_run", "kessel_media"])
        self.assertFalse(responses[1]["result"]["isError"])
        self.assertIn("error", responses[2])


@unittest.skipUnless(sys.platform == "linux", "Linux only")
class HydrateDisplayTargetTests(unittest.TestCase):
    """serve-mcp under hermes-gateway gets a stripped env: Bot Screen / X11 seat auto-hydration."""

    BOT = {"DISPLAY": ":21", "XAUTHORITY": "/h/bot-desktop/Xauthority",
           "DBUS_SESSION_BUS_ADDRESS": "unix:path=/tmp/dbus-bot"}

    def setUp(self) -> None:
        import socket
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.runtime = self.root / "run"
        self.x11 = self.root / "x11"
        self.runtime.mkdir()
        self.x11.mkdir()
        self._socks: list = []
        self._socket = socket

    def tearDown(self) -> None:
        for s in self._socks:
            s.close()
        self._tmp.cleanup()

    def sock(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        s = self._socket.socket(self._socket.AF_UNIX, self._socket.SOCK_STREAM)
        s.bind(str(path))
        self._socks.append(s)

    def env(self, **extra: str) -> dict[str, str]:
        return {"XDG_RUNTIME_DIR": str(self.runtime), **extra}

    def hydrate(self, env: dict[str, str], bot: dict[str, str] | None = None) -> dict[str, str]:
        return mcp_server.hydrate_linux_session_env(env, x11_dir=self.x11, bot_env=lambda: dict(bot or {}))

    def test_auto_gateway_x11_without_display_targets_running_bot_screen(self):
        self.sock(self.runtime / "bus")
        env = self.env(XDG_SESSION_TYPE="x11", HYPRLAND_INSTANCE_SIGNATURE="")
        added = self.hydrate(env, self.BOT)
        self.assertEqual(env["DISPLAY"], ":21")
        self.assertEqual(env["XAUTHORITY"], self.BOT["XAUTHORITY"])
        self.assertEqual(env["DBUS_SESSION_BUS_ADDRESS"], self.BOT["DBUS_SESSION_BUS_ADDRESS"])  # bot's bus, not /run/user
        self.assertEqual(env["XDG_SESSION_TYPE"], "x11")
        self.assertNotIn("WAYLAND_DISPLAY", env)
        self.assertNotIn("HYPRLAND_INSTANCE_SIGNATURE", env)
        self.assertEqual(set(added), {"DISPLAY", "XAUTHORITY", "DBUS_SESSION_BUS_ADDRESS"})
        self.assertEqual(mcp_server_driver(env), "x11_atspi")

    def test_auto_without_bot_falls_back_to_host_x11_seat_below_bot_band(self):
        for n in (0, 20, 21):
            self.sock(self.x11 / f"X{n}")
        env = self.env(XDG_SESSION_TYPE="x11")
        added = self.hydrate(env, {})
        self.assertEqual(env["DISPLAY"], ":0")  # never :20/:21 (Bot Desktop band) as the host seat
        self.assertIn("DISPLAY", added)

    def test_auto_keeps_explicit_display(self):
        env = self.env(XDG_SESSION_TYPE="x11", DISPLAY=":0")
        self.hydrate(env, self.BOT)
        self.assertEqual(env["DISPLAY"], ":0")

    def test_auto_never_hijacks_hyprland_session_with_bot_screen(self):
        self.sock(self.runtime / "wayland-1")
        self.sock(self.runtime / "hypr" / "sig_live" / ".socket.sock")
        self.sock(self.x11 / "X0")  # Xwayland
        env = self.env()  # no XDG_SESSION_TYPE: detected from the live sockets
        self.hydrate(env, self.BOT)
        self.assertEqual(env["WAYLAND_DISPLAY"], "wayland-1")
        self.assertEqual(env["HYPRLAND_INSTANCE_SIGNATURE"], "sig_live")
        self.assertNotIn("DISPLAY", env)
        self.assertEqual(mcp_server_driver(env), "hyprland_atspi")

    def test_auto_wayland_session_type_is_kept(self):
        env = self.env(XDG_SESSION_TYPE="wayland")
        self.hydrate(env, self.BOT)
        self.assertNotIn("DISPLAY", env)
        self.assertEqual(env["XDG_SESSION_TYPE"], "wayland")

    def test_bot_mode_overrides_display_and_wayland(self):
        env = self.env(KESSEL_DISPLAY_TARGET="bot", DISPLAY=":0", WAYLAND_DISPLAY="wayland-1",
                       HYPRLAND_INSTANCE_SIGNATURE="sig", XDG_SESSION_TYPE="wayland")
        self.hydrate(env, self.BOT)
        self.assertEqual(env["DISPLAY"], ":21")
        self.assertEqual(env["XDG_SESSION_TYPE"], "x11")
        self.assertNotIn("WAYLAND_DISPLAY", env)
        self.assertNotIn("HYPRLAND_INSTANCE_SIGNATURE", env)

    def test_bot_mode_fails_closed_when_screen_is_down(self):
        self.sock(self.x11 / "X0")
        self.sock(self.runtime / "bus")
        env = self.env(KESSEL_DISPLAY_TARGET="bot", XDG_SESSION_TYPE="x11")
        self.hydrate(env, {})
        self.assertNotIn("DISPLAY", env)  # never the human's :0
        self.assertNotIn("DBUS_SESSION_BUS_ADDRESS", env)

    def test_host_mode_ignores_running_bot_screen(self):
        self.sock(self.x11 / "X0")
        env = self.env(KESSEL_DISPLAY_TARGET="host", XDG_SESSION_TYPE="x11")
        self.hydrate(env, self.BOT)
        self.assertEqual(env["DISPLAY"], ":0")

    def test_unknown_mode_behaves_as_auto(self):
        env = self.env(KESSEL_DISPLAY_TARGET="bogus", XDG_SESSION_TYPE="x11")
        self.hydrate(env, self.BOT)
        self.assertEqual(env["DISPLAY"], ":21")


@unittest.skipUnless(sys.platform == "linux", "Linux only")
class BotDesktopEnvTests(unittest.TestCase):
    def setUp(self) -> None:
        import socket
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / "hermes"
        self.sd = self.home / "bot-desktop"
        self.x11 = Path(self._tmp.name) / "x11"
        self.sd.mkdir(parents=True)
        self.x11.mkdir()
        self.xsock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.xsock.bind(str(self.x11 / "X21"))
        (self.sd / "launcher.pid").write_text("4242 1000.50\n")
        (self.sd / "env").write_text("DISPLAY=:21\nXAUTHORITY=/x/Xauthority\n"
                                     "DBUS_SESSION_BUS_ADDRESS=unix:path=/tmp/b\nXDG_CONFIG_HOME=/x/cfg\n")

    def tearDown(self) -> None:
        self.xsock.close()
        self._tmp.cleanup()

    def read(self, born: float | None = 1000.5) -> dict[str, str]:
        return mcp_server.bot_desktop_env(self.home, x11_dir=self.x11, create_time=lambda pid: born)

    def test_running_screen_publishes_only_connection_keys(self):
        self.assertEqual(self.read(), {"DISPLAY": ":21", "XAUTHORITY": "/x/Xauthority",
                                       "DBUS_SESSION_BUS_ADDRESS": "unix:path=/tmp/b"})

    def test_dead_or_recycled_launcher_pid_is_not_running(self):
        self.assertEqual(self.read(born=None), {})
        self.assertEqual(self.read(born=5000.0), {})

    def test_legacy_single_number_pid_file_is_not_running(self):
        (self.sd / "launcher.pid").write_text("4242\n")
        self.assertEqual(self.read(), {})

    def test_missing_x_socket_is_not_running(self):
        (self.sd / "env").write_text("DISPLAY=:22\nXAUTHORITY=/x/Xauthority\n")
        self.assertEqual(self.read(), {})

    def test_sandbox_hosted_screen_is_never_used_from_host(self):
        (self.sd / "sandbox.json").write_text("{}")
        self.assertEqual(self.read(), {})

    def test_real_proc_create_time_matches_own_process(self):
        born = mcp_server._proc_create_time(os.getpid())
        self.assertIsNotNone(born)
        self.assertLess(abs(time.time() - born), 24 * 3600 * 365)
        self.assertIsNone(mcp_server._proc_create_time(2 ** 22 + 12345))


def mcp_server_driver(env: dict[str, str]) -> str:
    from kessel.drivers import detect_driver_name
    return detect_driver_name(env)


if __name__ == "__main__":
    unittest.main()
