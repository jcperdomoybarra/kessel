"""Unit tests for the optional kessel_annotate MCP tool and pizarra UNIX socket bridge."""

from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import threading
import unittest
from typing import Any
from unittest import mock

from kessel.adapters.mcp import McpServer, TOOL_DEFINITIONS
from kessel.adapters.mcp.annotate import (
    ANNOTATE_TOOL_DEF,
    is_annotate_available,
    resolve_annotate_socket,
    send_annotate,
)
from kessel.core.engine import KesselEngine
from tests.unit.stdio_mock import make_driver

ACTIVE_MESSAGE = "pizarra overlay socket is not active"


class _FakePizarra:
    """Minimal real AF_UNIX server that records each NDJSON request and replies once."""

    def __init__(self, path: str, response: bytes | None = b'{"ok": true}\n') -> None:
        self.path = path
        self.response = response
        self.received: list[dict[str, Any]] = []
        self._srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._srv.bind(path)
        self._srv.listen(8)
        self._srv.settimeout(0.2)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                chunks: list[bytes] = []
                while True:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    chunks.append(chunk)
                raw = b"".join(chunks).decode("utf-8").strip()
                if raw:
                    self.received.append(json.loads(raw))
                if self.response is not None:
                    conn.sendall(self.response)

    def close(self) -> None:
        self._stop.set()
        try:
            self._srv.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)

    def __enter__(self) -> "_FakePizarra":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class AnnotateHelpersTests(unittest.TestCase):
    def test_resolve_socket_env_override_and_runtime_fallback(self) -> None:
        self.assertEqual(
            resolve_annotate_socket({"KESSEL_ANNOTATE_SOCKET": "/custom/pizarra.sock",
                                     "XDG_RUNTIME_DIR": "/run/other"}),
            "/custom/pizarra.sock",
        )
        self.assertEqual(
            resolve_annotate_socket({"KESSEL_ANNOTATE_SOCKET": "", "XDG_RUNTIME_DIR": "/tmp/runtime"}),
            "/tmp/runtime/talaria/pizarra.sock",
        )
        if hasattr(os, "getuid"):
            expected = f"/run/user/{os.getuid()}/talaria/pizarra.sock"
        else:
            expected = f"{tempfile.gettempdir()}/talaria/pizarra.sock"
        self.assertEqual(resolve_annotate_socket({}), expected)

    @unittest.skipIf(sys.platform == "win32", "Linux-only: Unix domain socket pizarra bridge")
    def test_availability_requires_a_unix_socket(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = os.path.join(tmp, "missing.sock")
            regular = os.path.join(tmp, "regular.file")
            with open(regular, "w", encoding="utf-8") as fh:
                fh.write("not a socket")
            self.assertFalse(is_annotate_available(missing))
            self.assertFalse(is_annotate_available(regular))
            with _FakePizarra(os.path.join(tmp, "pizarra.sock")):
                self.assertTrue(is_annotate_available(os.path.join(tmp, "pizarra.sock")))

    def test_tool_definition_defaults_and_ranges(self) -> None:
        self.assertEqual(ANNOTATE_TOOL_DEF["name"], "kessel_annotate")
        schema = ANNOTATE_TOOL_DEF["inputSchema"]
        self.assertEqual(schema["type"], "object")
        props = schema["properties"]
        self.assertEqual(props["action"]["default"], "draw")
        self.assertEqual(props["action"]["enum"], ["draw", "clear"])
        self.assertEqual(props["kind"]["enum"], ["box", "circle", "arrow", "label", "spotlight"])
        self.assertEqual(props["ttl"]["default"], 4.0)
        self.assertEqual(props["ttl"]["minimum"], 0.5)
        self.assertEqual(props["ttl"]["maximum"], 30.0)
        for key in ("x", "y", "w", "h", "ttl"):
            self.assertEqual(props[key]["type"], "number")


class AnnotateMcpTests(unittest.TestCase):
    def setUp(self) -> None:
        self.server = McpServer(KesselEngine(make_driver()))
        self._id = 0

    def rpc(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._id += 1
        message = {"jsonrpc": "2.0", "id": self._id, "method": method}
        if params is not None:
            message["params"] = params
        response = self.server.handle_line(json.dumps(message))
        assert response is not None
        return response

    def call(self, arguments: dict[str, Any], *, rid: int | None = None) -> dict[str, Any]:
        if rid is not None:
            self._id = rid - 1
        response = self.rpc("tools/call", {"name": "kessel_annotate", "arguments": arguments})
        self.assertNotIn("error", response, response)
        return response["result"]

    def test_missing_socket_hides_tool_and_call_returns_clean_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = os.path.join(tmp, "pizarra.sock")
            with mock.patch.dict(os.environ, {"KESSEL_ANNOTATE_SOCKET": missing}, clear=False):
                self.assertFalse(is_annotate_available())
                tools = self.rpc("tools/list")["result"]["tools"]
                self.assertIs(tools, TOOL_DEFINITIONS)
                self.assertNotIn("kessel_annotate", {t["name"] for t in tools})
                result = self.call({"action": "draw", "x": 10, "y": 20})
                self.assertTrue(result["isError"])
                self.assertIn(ACTIVE_MESSAGE, result["content"][0]["text"])
                body = json.loads(result["content"][0]["text"])
                self.assertFalse(body["ok"])
                self.assertEqual(body["error"], ACTIVE_MESSAGE)

    @unittest.skipIf(sys.platform == "win32", "Linux-only: Unix domain socket pizarra bridge")
    def test_active_socket_advertises_tool_and_forwards_draw_and_clear(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sock_path = os.path.join(tmp, "pizarra.sock")
            with _FakePizarra(sock_path) as fake:
                with mock.patch.dict(os.environ, {"KESSEL_ANNOTATE_SOCKET": sock_path}, clear=False):
                    self.assertTrue(is_annotate_available())
                    tools = self.rpc("tools/list")["result"]["tools"]
                    names = [t["name"] for t in tools]
                    self.assertIn("kessel_annotate", names)
                    self.assertEqual(len(tools), len(TOOL_DEFINITIONS) + 1)

                    result = self.call({
                        "action": "draw", "kind": "box", "x": 100, "y": 200,
                        "w": 300, "h": 150, "text": "hola", "color": "#ff5555", "ttl": 2.5,
                    }, rid=2)
                    self.assertFalse(result["isError"])
                    self.assertEqual(json.loads(result["content"][0]["text"]), {"ok": True})
                    self.assertEqual(fake.received[0], {
                        "op": "draw", "kind": "box", "x": 100, "y": 200,
                        "w": 300, "h": 150, "text": "hola", "color": "#ff5555", "ttl": 2.5,
                    })

                    result = self.call({"action": "clear"}, rid=3)
                    self.assertFalse(result["isError"])
                    self.assertEqual(fake.received[1], {"op": "clear"})

                    result = self.call({"action": "draw", "x": 12, "y": 34}, rid=4)
                    self.assertFalse(result["isError"])
                    self.assertEqual(fake.received[2], {
                        "op": "draw", "kind": "box", "x": 12, "y": 34,
                        "w": 120, "h": 40, "ttl": 4.0,
                    })

    @unittest.skipIf(sys.platform == "win32", "Linux-only: Unix domain socket pizarra bridge")
    def test_draw_requires_x_and_y(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sock_path = os.path.join(tmp, "pizarra.sock")
            with _FakePizarra(sock_path):
                with mock.patch.dict(os.environ, {"KESSEL_ANNOTATE_SOCKET": sock_path}, clear=False):
                    response = self.rpc("tools/call", {
                        "name": "kessel_annotate", "arguments": {"action": "draw"},
                    })
                    self.assertEqual(response["error"]["code"], -32602)
                    self.assertIn("x and y are required", response["error"]["message"])

    @unittest.skipIf(sys.platform == "win32", "Linux-only: Unix domain socket pizarra bridge")
    def test_socket_transport_failure_returns_is_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sock_path = os.path.join(tmp, "stale.sock")
            stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            stale.bind(sock_path)
            stale.close()  # leaves a socket inode with no listener
            with mock.patch.dict(os.environ, {"KESSEL_ANNOTATE_SOCKET": sock_path}, clear=False):
                self.assertTrue(is_annotate_available())
                result = self.call({"action": "clear"})
                self.assertTrue(result["isError"])
                self.assertIn("pizarra overlay socket error", result["content"][0]["text"])

    @unittest.skipIf(sys.platform == "win32", "Linux-only: Unix domain socket pizarra bridge")
    def test_send_annotate_empty_response_is_ok(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sock_path = os.path.join(tmp, "pizarra.sock")
            with _FakePizarra(sock_path, response=None) as fake:
                self.assertEqual(send_annotate({"action": "clear"}, sock_path=sock_path, timeout=1.0),
                                 {"ok": True})
                self.assertEqual(fake.received, [{"op": "clear"}])


if __name__ == "__main__":
    unittest.main()
