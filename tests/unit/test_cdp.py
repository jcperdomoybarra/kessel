"""Tests for kessel.core.cdp using a loopback HTTP + RFC 6455 mock server."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import socketserver
import subprocess
import sys
import struct
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from kessel.core import cdp
from kessel.core.cdp import (
    CdpClient,
    CdpConfig,
    CdpError,
    CdpSecurityError,
    CdpWebSocket,
    validate_http_url,
)
from kessel.core.types import Element, Window


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("closed")
        buf += chunk
    return buf


def server_frame(opcode: int, payload: bytes, *, fin: bool = True) -> bytes:
    n = len(payload)
    head = bytes([(0x80 if fin else 0) | opcode])
    if n < 126:
        head += bytes([n])
    elif n <= 0xFFFF:
        head += bytes([126]) + struct.pack(">H", n)
    else:
        head += bytes([127]) + struct.pack(">Q", n)
    return head + payload


def read_client_frame(sock: socket.socket) -> tuple[int, bytes, bool]:
    b0, b1 = _recv_exact(sock, 2)
    length = b1 & 0x7F
    if length == 126:
        (length,) = struct.unpack(">H", _recv_exact(sock, 2))
    elif length == 127:
        (length,) = struct.unpack(">Q", _recv_exact(sock, 8))
    masked = bool(b1 & 0x80)
    key = _recv_exact(sock, 4) if masked else b""
    data = _recv_exact(sock, length)
    if masked:
        data = bytes(b ^ key[i % 4] for i, b in enumerate(data))
    return b0 & 0x0F, data, masked


class MockCdpServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.targets: list[dict] = []
        self.commands: list[tuple[str, dict]] = []
        self.unmasked_seen = False
        self.bad_accept = False
        self.http_paths: list[str] = []
        self.browser_ws = ""
        # handler(method, params, send) -> result dict; may raise ValueError for CDP errors
        self.on_command = lambda method, params, send: {}
        self._thread = threading.Thread(target=self.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)

    @property
    def port(self) -> int:
        return self.server_address[1]

    def start(self) -> "MockCdpServer":
        self._thread.start()
        return self

    def stop(self) -> None:
        self.shutdown()
        self.server_close()

    def ws_url(self, target_id: str = "T1") -> str:
        return f"ws://127.0.0.1:{self.port}/devtools/page/{target_id}"


class _Handler(socketserver.BaseRequestHandler):
    server: MockCdpServer

    def handle(self) -> None:
        sock = self.request
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = sock.recv(4096)
            if not chunk:
                return
            data += chunk
        lines = data.decode("latin-1").split("\r\n")
        path = lines[0].split(" ")[1]
        headers = {}
        for line in lines[1:]:
            k, _, v = line.partition(":")
            headers[k.strip().lower()] = v.strip()
        if headers.get("upgrade", "").lower() == "websocket":
            self._websocket(sock, headers)
        else:
            self._http(sock, path)

    def _http(self, sock: socket.socket, path: str) -> None:
        self.server.http_paths.append(path)
        if path == "/json/list":
            body = json.dumps(self.server.targets).encode()
        elif path == "/json/version":
            body = json.dumps({"Browser": "Mock/1.0", "webSocketDebuggerUrl": self.server.browser_ws}).encode()
        else:
            sock.sendall(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            return
        sock.sendall(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n"
            + f"Content-Length: {len(body)}\r\n\r\n".encode()
            + body
        )

    def _websocket(self, sock: socket.socket, headers: dict) -> None:
        key = headers["sec-websocket-key"]
        accept = base64.b64encode(hashlib.sha1((key + cdp.WS_GUID).encode()).digest()).decode()
        if self.server.bad_accept:
            accept = "AAAAAAAAAAAAAAAAAAAAAAAAAAA="
        sock.sendall(
            ("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
             f"Sec-WebSocket-Accept: {accept}\r\n\r\n").encode()
        )

        def send(obj: dict) -> None:
            sock.sendall(server_frame(0x1, json.dumps(obj).encode()))

        try:
            while True:
                opcode, data, masked = read_client_frame(sock)
                if not masked:
                    self.server.unmasked_seen = True
                if opcode == 0x8:
                    return
                if opcode == 0xA:
                    self.server.commands.append(("<pong>", {"payload": data.decode()}))
                    continue
                if opcode != 0x1:
                    continue
                msg = json.loads(data)
                method, params = msg["method"], msg.get("params", {})
                self.server.commands.append((method, params))
                try:
                    result = self.server.on_command(method, params, send)
                except ValueError as exc:
                    send({"id": msg["id"], "error": {"code": -32000, "message": str(exc)}})
                    continue
                if result is _NO_REPLY:
                    continue
                send({"id": msg["id"], "result": result})
        except (ConnectionError, OSError):
            return


_NO_REPLY = object()


def js_value(value) -> dict:
    return {"result": {"type": "object", "value": value}}


class TempEnvCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.home = self.tmp / "home"
        self.home.mkdir()
        patcher = mock.patch.dict(
            os.environ,
            {"HOME": str(self.home), "USERPROFILE": str(self.home)},
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", cdp.ENV_CONFIG):
            os.environ.pop(name, None)
        self.cfg_path = self.tmp / "cdp.json"


class ConfigTests(TempEnvCase):
    def test_defaults_disabled_when_missing(self) -> None:
        cfg = cdp.load_cdp_config(self.cfg_path)
        self.assertFalse(cfg.enabled)
        expected_browser = "brave" if sys.platform != "win32" else cdp._default_browser()
        self.assertEqual((cfg.host, cfg.port, cfg.browser), ("127.0.0.1", 9222, expected_browser))
        self.assertEqual(Path(cfg.profile_dir).parts[-2:], ("kessel", "brave-cdp-profile"))

    def test_default_paths_respect_xdg_and_env(self) -> None:
        if sys.platform == "win32":
            os.environ["APPDATA"] = str(self.tmp / "ad")
            os.environ["LOCALAPPDATA"] = str(self.tmp / "ld")
            self.assertEqual(cdp.default_config_path(), self.tmp / "ad/kessel/cdp.json")
            self.assertEqual(Path(CdpConfig().profile_dir),
                             self.tmp / "ld/kessel/brave-cdp-profile")
        else:
            os.environ["XDG_CONFIG_HOME"] = str(self.tmp / "xc")
            os.environ["XDG_DATA_HOME"] = str(self.tmp / "xd")
            self.assertEqual(cdp.default_config_path(), self.tmp / "xc/kessel/cdp.json")
            self.assertEqual(CdpConfig().profile_dir, str(self.tmp / "xd/kessel/brave-cdp-profile"))
        os.environ[cdp.ENV_CONFIG] = str(self.tmp / "override.json")
        self.assertEqual(cdp.default_config_path(), self.tmp / "override.json")

    def test_default_config_path_home_fallback(self) -> None:
        if sys.platform == "win32":
            for key in ("APPDATA", "LOCALAPPDATA"):
                os.environ.pop(key, None)
            expected = self.home / "AppData/Roaming/kessel/cdp.json"
        else:
            expected = self.home / ".config/kessel/cdp.json"
        self.assertEqual(cdp.default_config_path(), expected)

    def test_save_load_roundtrip_atomic(self) -> None:
        target = self.tmp / "sub" / "cdp.json"
        cfg = CdpConfig(enabled=True, port=9333)
        self.assertEqual(cdp.save_cdp_config(cfg, target), target)
        self.assertEqual(sorted(p.name for p in target.parent.iterdir()), ["cdp.json"])
        loaded = cdp.load_cdp_config(target)
        self.assertTrue(loaded.enabled)
        self.assertEqual(loaded.port, 9333)

    def test_save_failure_leaves_no_temp_and_keeps_old(self) -> None:
        cdp.save_cdp_config(CdpConfig(port=9300), self.cfg_path)
        with mock.patch("kessel.core.cdp.os.replace", side_effect=OSError("boom")):
            with self.assertRaises(OSError):
                cdp.save_cdp_config(CdpConfig(port=9400), self.cfg_path)
        self.assertEqual(sorted(p.name for p in self.tmp.glob(".cdp-*")), [])
        self.assertEqual(cdp.load_cdp_config(self.cfg_path).port, 9300)

    def test_toggle_and_set(self) -> None:
        self.assertTrue(cdp.toggle_cdp(self.cfg_path).enabled)
        self.assertTrue(cdp.load_cdp_config(self.cfg_path).enabled)
        self.assertFalse(cdp.toggle_cdp(self.cfg_path).enabled)
        self.assertTrue(cdp.set_cdp_enabled(True, self.cfg_path).enabled)
        self.assertFalse(cdp.set_cdp_enabled(False, self.cfg_path).enabled)

    def test_corrupt_json_falls_back_to_disabled(self) -> None:
        for text in ("{not json", "[1, 2]", ""):
            self.cfg_path.write_text(text)
            self.assertFalse(cdp.load_cdp_config(self.cfg_path).enabled)

    def test_enabled_must_be_literal_true(self) -> None:
        self.cfg_path.write_text(json.dumps({"enabled": "yes"}))
        self.assertFalse(cdp.load_cdp_config(self.cfg_path).enabled)

    def test_non_loopback_host_in_file_rejected(self) -> None:
        self.cfg_path.write_text(json.dumps({"enabled": True, "host": "0.0.0.0"}))
        with self.assertRaises(CdpSecurityError):
            cdp.load_cdp_config(self.cfg_path)
        self.assertFalse(CdpClient(config_path=self.cfg_path).is_enabled())

    def test_port_range_validated(self) -> None:
        for port in (80, 1023, 65536, "9222", True):
            self.cfg_path.write_text(json.dumps({"port": port}))
            with self.assertRaises(CdpError):
                cdp.load_cdp_config(self.cfg_path)
        with self.assertRaises(CdpError):
            cdp.save_cdp_config(CdpConfig(port=22), self.cfg_path)

    def test_toggle_recovers_from_bad_file(self) -> None:
        self.cfg_path.write_text(json.dumps({"host": "10.0.0.1"}))
        cfg = cdp.toggle_cdp(self.cfg_path)
        self.assertTrue(cfg.enabled)
        self.assertEqual(cfg.host, "127.0.0.1")


class SecurityTests(TempEnvCase):
    def test_loopback_hosts(self) -> None:
        for host in ("127.0.0.1", "localhost", "::1"):
            self.assertEqual(cdp.validate_loopback_host(host), host)
        for host in ("0.0.0.0", "192.168.1.5", "example.com", "", "127.0.0.1.evil.com"):
            with self.assertRaises(CdpSecurityError):
                cdp.validate_loopback_host(host)

    def test_personal_profiles_rejected(self) -> None:
        cfg = self.home / ".config"
        (cfg / "google-chrome-beta").mkdir(parents=True)
        bad = [
            self.home,
            Path("/"),
            cfg / "BraveSoftware/Brave-Browser",
            cfg / "BraveSoftware/Brave-Browser/Default",
            cfg / "chromium",
            cfg / "google-chrome",
            cfg / "google-chrome-beta",
            cfg / "google-chrome-beta/Default",
            cfg / "vivaldi",
            cfg / "microsoft-edge",
            self.home / "Library/Application Support/BraveSoftware/Brave-Browser",
            self.home / "AppData/Local/BraveSoftware/Brave-Browser/User Data",
            cfg / "BraveSoftware",
        ]
        for path in bad:
            with self.subTest(path=str(path)), self.assertRaises(CdpSecurityError):
                cdp.validate_profile_dir(path)

    def test_symlink_into_personal_profile_rejected(self) -> None:
        real = self.home / ".config/chromium"
        real.mkdir(parents=True)
        link = self.tmp / "innocent"
        link.symlink_to(real)
        with self.assertRaises(CdpSecurityError):
            cdp.validate_profile_dir(link)

    def test_dedicated_profile_allowed(self) -> None:
        path = self.home / ".local/share/kessel/brave-cdp-profile"
        self.assertEqual(cdp.validate_profile_dir(path), path.resolve())
        self.assertEqual(cdp.validate_profile_dir(CdpConfig().profile_dir).name, "brave-cdp-profile")

    def test_websocket_refuses_non_loopback(self) -> None:
        with self.assertRaises(CdpSecurityError):
            CdpWebSocket("ws://10.1.2.3:9222/devtools/page/x").connect()
        with self.assertRaises(CdpError):
            CdpWebSocket("wss://127.0.0.1:9222/devtools/page/x").connect()


class LaunchTests(TempEnvCase):
    def _cfg(self, port: int = 45999) -> CdpConfig:
        return CdpConfig(enabled=True, port=port, profile_dir=str(self.home / ".local/share/kessel/p"),
                         browser="brave")

    def test_argv_construction(self) -> None:
        cfg = self._cfg()
        with mock.patch("kessel.core.cdp.shutil.which", side_effect=lambda n: "/usr/bin/brave-origin" if n == "brave-origin" else None), \
                mock.patch.object(cdp, "needs_basic_password_store", return_value=False):
            res = cdp.launch_cdp_browser(cfg, url="https://example.com", spawn=False)
        self.assertTrue(res["ok"])
        self.assertFalse(res["already_running"])
        self.assertFalse(res["spawned"])
        self.assertEqual(
            res["argv"],
            [
                "/usr/bin/brave-origin",
                "--remote-debugging-address=127.0.0.1",
                "--remote-debugging-port=45999",
                f"--user-data-dir={Path(cfg.profile_dir).resolve()}",
                "--no-first-run",
                "--no-default-browser-check",
                "https://example.com",
            ],
        )
        self.assertFalse(Path(cfg.profile_dir).exists())  # spawn=False has no side effects

    def test_private_dbus_session_adds_basic_password_store(self) -> None:
        with mock.patch("kessel.core.cdp.shutil.which", return_value="/usr/bin/google-chrome"), \
                mock.patch.object(cdp, "needs_basic_password_store", return_value=True):
            res = cdp.launch_cdp_browser(self._cfg(), url="https://example.com", spawn=False)
        self.assertEqual(res["argv"][-2:], ["--password-store=basic", "https://example.com"])

    @unittest.skipIf(sys.platform == "win32", "Linux-only: D-Bus session bus / Secret Service")
    def test_needs_basic_password_store_only_off_the_login_bus(self) -> None:
        uid = os.getuid()
        self.assertFalse(cdp.needs_basic_password_store({"DBUS_SESSION_BUS_ADDRESS": f"unix:path=/run/user/{uid}/bus"}))
        self.assertTrue(cdp.needs_basic_password_store(  # Hermes Bot Screen: dbus-run-session private bus
            {"DBUS_SESSION_BUS_ADDRESS": "unix:path=/tmp/dbus-AbC123,guid=0123456789abcdef"}))
        self.assertFalse(cdp.needs_basic_password_store({}))  # no bus: Chromium already falls back to basic

    def test_browser_not_found(self) -> None:
        with mock.patch("kessel.core.cdp.shutil.which", return_value=None), \
                mock.patch("kessel.core.cdp.os.path.isfile", return_value=False):
            res = cdp.launch_cdp_browser(self._cfg(), spawn=False)
        self.assertFalse(res["ok"])
        self.assertEqual(res["code"], "browser_not_found")

    def test_spawn_creates_profile_and_detaches(self) -> None:
        cfg = self._cfg()
        fake = mock.Mock(pid=4242)
        with mock.patch("kessel.core.cdp.shutil.which", return_value="/usr/bin/brave"), \
                mock.patch("kessel.core.cdp.subprocess.Popen", return_value=fake) as popen:
            res = cdp.launch_cdp_browser(cfg)
        self.assertTrue(res["spawned"])
        self.assertEqual(res["pid"], 4242)
        self.assertTrue(Path(cfg.profile_dir).is_dir())
        kwargs = popen.call_args.kwargs
        if os.name == "nt":
            self.assertTrue(kwargs.get("creationflags", 0) & getattr(subprocess, "DETACHED_PROCESS", 0))
        else:
            self.assertTrue(kwargs.get("start_new_session"))

    def test_guards_run_before_anything(self) -> None:
        with self.assertRaises(CdpSecurityError):
            cdp.launch_cdp_browser(CdpConfig(host="0.0.0.0"), spawn=False)
        with self.assertRaises(CdpSecurityError):
            cdp.launch_cdp_browser(CdpConfig(profile_dir=str(self.home / ".config/chromium")), spawn=False)
        with mock.patch("kessel.core.cdp.shutil.which", return_value="/usr/bin/brave"):
            with self.assertRaises(CdpError):
                cdp.launch_cdp_browser(self._cfg(), url="--evil", spawn=False)

    def test_url_with_leading_whitespace_option_is_rejected(self) -> None:
        for bad in (" --evil", "\t--user-data-dir=x", "  --gpu-launcher=1"):
            with self.subTest(url=bad), \
                    mock.patch("kessel.core.cdp.shutil.which", return_value="/usr/bin/brave"):
                with self.assertRaises(CdpError):
                    cdp.launch_cdp_browser(self._cfg(), url=bad, spawn=False)

    def test_url_is_stripped_before_passing_to_argv(self) -> None:
        with mock.patch("kessel.core.cdp.shutil.which", return_value="/usr/bin/brave"), \
                mock.patch.object(cdp, "needs_basic_password_store", return_value=False):
            res = cdp.launch_cdp_browser(
                self._cfg(), url="  https://example.com/x  ", spawn=False)
        self.assertTrue(res["ok"])
        self.assertEqual(res["argv"][-1], "https://example.com/x")

    def test_leading_slash_url_is_allowed_on_linux_and_stripped(self) -> None:
        with mock.patch("kessel.core.cdp.shutil.which", return_value="/usr/bin/brave"), \
                mock.patch.object(cdp, "needs_basic_password_store", return_value=False):
            res = cdp.launch_cdp_browser(
                self._cfg(), url="  /gpu-launcher=1  ", spawn=False, platform="linux")
        self.assertTrue(res["ok"])
        self.assertEqual(res["argv"][-1], "/gpu-launcher=1")

    def test_already_running_short_circuit(self) -> None:
        srv = MockCdpServer().start()
        self.addCleanup(srv.stop)
        cfg = self._cfg(srv.port)
        with mock.patch("kessel.core.cdp.subprocess.Popen") as popen, \
                mock.patch("kessel.core.cdp.shutil.which", return_value="/usr/bin/brave"):
            res = cdp.launch_cdp_browser(cfg)
        self.assertTrue(res["ok"])
        self.assertTrue(res["already_running"])
        popen.assert_not_called()

    def test_resolve_browser_binary_fallbacks(self) -> None:
        with mock.patch("kessel.core.cdp.shutil.which", side_effect=lambda n: f"/x/{n}" if n == "brave-browser" else None), \
                mock.patch("kessel.core.cdp.os.path.isfile", return_value=False):
            self.assertEqual(cdp.resolve_browser_binary("brave"), "/x/brave-browser")
            self.assertIsNone(cdp.resolve_browser_binary("chromium"))
            self.assertEqual(cdp.resolve_browser_binary("brave-browser"), "/x/brave-browser")
        with mock.patch("kessel.core.cdp.shutil.which", return_value=None), \
                mock.patch("kessel.core.cdp.os.path.isfile", return_value=False):
            self.assertIsNone(cdp.resolve_browser_binary("brave"))


class WebSocketTests(unittest.TestCase):
    def setUp(self) -> None:
        self.srv = MockCdpServer().start()
        self.addCleanup(self.srv.stop)

    def test_handshake_and_masked_command(self) -> None:
        self.srv.on_command = lambda m, p, send: {"echo": p}
        with CdpWebSocket(self.srv.ws_url()) as ws:
            res = ws.send_command("Test.echo", {"a": 1})
        self.assertEqual(res, {"echo": {"a": 1}})
        self.assertFalse(self.srv.unmasked_seen)

    def test_bad_accept_rejected(self) -> None:
        self.srv.bad_accept = True
        with self.assertRaisesRegex(CdpError, "Accept"):
            CdpWebSocket(self.srv.ws_url()).connect()

    def test_extended_16bit_payload_both_directions(self) -> None:
        big = "x" * 3000
        self.srv.on_command = lambda m, p, send: {"len": len(p["blob"]), "blob": p["blob"]}
        with CdpWebSocket(self.srv.ws_url()) as ws:
            res = ws.send_command("Test.big", {"blob": big})
        self.assertEqual(res["len"], 3000)
        self.assertEqual(res["blob"], big)

    def test_64bit_length_header_decoded(self) -> None:
        payload = b'{"id": 1, "result": {"ok": true}}'

        def handler(m, p, send):
            raise AssertionError("unused")

        # Frame by hand: 127 length marker, then the reply, from a raw socket server.
        lsock = socket.socket()
        lsock.bind(("127.0.0.1", 0))
        lsock.listen(1)
        port = lsock.getsockname()[1]
        self.addCleanup(lsock.close)

        def serve() -> None:
            conn, _ = lsock.accept()
            with conn:
                data = b""
                while b"\r\n\r\n" not in data:
                    data += conn.recv(4096)
                key = [l for l in data.decode().split("\r\n") if l.lower().startswith("sec-websocket-key")][0].split(":")[1].strip()
                acc = base64.b64encode(hashlib.sha1((key + cdp.WS_GUID).encode()).digest()).decode()
                conn.sendall(f"HTTP/1.1 101 x\r\nSec-WebSocket-Accept: {acc}\r\n\r\n".encode())
                read_client_frame(conn)
                conn.sendall(bytes([0x81, 127]) + struct.pack(">Q", len(payload)) + payload)

        t = threading.Thread(target=serve, daemon=True)
        t.start()
        with CdpWebSocket(f"ws://127.0.0.1:{port}/x") as ws:
            self.assertEqual(ws.send_command("A.b"), {"ok": True})
        t.join(2)

    def test_events_skipped_until_matching_id(self) -> None:
        def handler(m, p, send):
            send({"method": "Page.loadEventFired", "params": {}})
            send({"id": 999, "result": {"wrong": True}})
            return {"right": True}

        self.srv.on_command = handler
        with CdpWebSocket(self.srv.ws_url()) as ws:
            self.assertEqual(ws.send_command("X.y"), {"right": True})

    def test_ping_gets_pong_and_fragmented_reply(self) -> None:
        sent: dict = {}

        def handler(m, p, send):
            return _NO_REPLY

        lsock = socket.socket()
        lsock.bind(("127.0.0.1", 0))
        lsock.listen(1)
        self.addCleanup(lsock.close)
        port = lsock.getsockname()[1]

        def serve() -> None:
            conn, _ = lsock.accept()
            with conn:
                data = b""
                while b"\r\n\r\n" not in data:
                    data += conn.recv(4096)
                key = [l for l in data.decode().split("\r\n") if l.lower().startswith("sec-websocket-key")][0].split(":")[1].strip()
                acc = base64.b64encode(hashlib.sha1((key + cdp.WS_GUID).encode()).digest()).decode()
                conn.sendall(f"HTTP/1.1 101 x\r\nSec-WebSocket-Accept: {acc}\r\n\r\n".encode())
                read_client_frame(conn)
                conn.sendall(server_frame(0x9, b"hi"))
                op, body, _ = read_client_frame(conn)
                sent["pong"] = (op, body)
                msg = json.dumps({"id": 1, "result": {"frag": True}}).encode()
                conn.sendall(server_frame(0x1, msg[:7], fin=False))
                conn.sendall(server_frame(0x9, b"mid"))  # control frame between fragments
                conn.sendall(server_frame(0x0, msg[7:20], fin=False))
                conn.sendall(server_frame(0x0, msg[20:], fin=True))
                op, body, _ = read_client_frame(conn)
                sent["pong2"] = (op, body)

        t = threading.Thread(target=serve, daemon=True)
        t.start()
        with CdpWebSocket(f"ws://127.0.0.1:{port}/x") as ws:
            self.assertEqual(ws.send_command("A.b"), {"frag": True})
        t.join(2)
        self.assertEqual(sent["pong"], (0xA, b"hi"))
        self.assertEqual(sent["pong2"], (0xA, b"mid"))

    def test_close_frame_raises(self) -> None:
        lsock = socket.socket()
        lsock.bind(("127.0.0.1", 0))
        lsock.listen(1)
        self.addCleanup(lsock.close)
        port = lsock.getsockname()[1]

        def serve() -> None:
            conn, _ = lsock.accept()
            with conn:
                data = b""
                while b"\r\n\r\n" not in data:
                    data += conn.recv(4096)
                key = [l for l in data.decode().split("\r\n") if l.lower().startswith("sec-websocket-key")][0].split(":")[1].strip()
                acc = base64.b64encode(hashlib.sha1((key + cdp.WS_GUID).encode()).digest()).decode()
                conn.sendall(f"HTTP/1.1 101 x\r\nSec-WebSocket-Accept: {acc}\r\n\r\n".encode())
                read_client_frame(conn)
                conn.sendall(server_frame(0x8, struct.pack(">H", 1001)))

        t = threading.Thread(target=serve, daemon=True)
        t.start()
        with CdpWebSocket(f"ws://127.0.0.1:{port}/x") as ws:
            with self.assertRaisesRegex(CdpError, "closed"):
                ws.send_command("A.b")
        t.join(2)

    def test_error_response_raises(self) -> None:
        def handler(m, p, send):
            raise ValueError("No such node")

        self.srv.on_command = handler
        with CdpWebSocket(self.srv.ws_url()) as ws:
            with self.assertRaisesRegex(CdpError, "No such node"):
                ws.send_command("DOM.nope")

    def test_timeout(self) -> None:
        self.srv.on_command = lambda m, p, send: _NO_REPLY
        with CdpWebSocket(self.srv.ws_url()) as ws:
            with self.assertRaisesRegex(CdpError, "Timed out"):
                ws.send_command("X.y", timeout=0.2)


class ClientTests(TempEnvCase):
    def setUp(self) -> None:
        super().setUp()
        self.srv = MockCdpServer().start()
        self.addCleanup(self.srv.stop)
        self.srv.targets = [
            {"id": "T1", "type": "page", "title": "Inbox - Mail", "url": "https://mail.example/",
             "webSocketDebuggerUrl": self.srv.ws_url("T1")},
            {"id": "T2", "type": "page", "title": "Docs", "url": "https://docs.example/",
             "webSocketDebuggerUrl": self.srv.ws_url("T2")},
            {"id": "SW", "type": "service_worker", "title": "sw", "url": "https://x/sw.js"},
            {"id": "DT", "type": "page", "title": "DevTools", "url": "devtools://devtools/bundled/x.html"},
            {"id": "EX", "type": "page", "title": "Ext", "url": "chrome-extension://abc/popup.html"},
        ]
        self.cfg = CdpConfig(enabled=True, port=self.srv.port)
        self.client = CdpClient(config=self.cfg)
        self.win = Window(id="w1", pid=1, app="brave-browser", title="Inbox - Mail - Brave")

    def _element(self, kid: str = "k1", label: str = "Send", target: str = "T1") -> Element:
        return Element(
            index=0, role="button", label=label,
            attributes={"backend": "cdp", "cdp_ws_url": self.srv.ws_url(target),
                        "cdp_target_id": target, "cdp_kessel_id": kid},
        )

    def test_list_targets_filters(self) -> None:
        ids = [t["id"] for t in self.client.list_targets()]
        self.assertEqual(ids, ["T1", "T2"])

    def test_targets_use_realistic_http_timeout(self) -> None:
        self.assertEqual(self.client.probe_timeout, 0.15)
        with mock.patch.object(cdp, "_http_get_json", return_value=[]) as get:
            self.client.list_targets()
        self.assertGreaterEqual(get.call_args.args[3], 1.0)
        fast = CdpClient(config=self.cfg, command_timeout=0.4)
        with mock.patch.object(cdp, "_http_get_json", return_value=[]) as get:
            fast.list_targets()
        self.assertEqual(get.call_args.args[3], 0.4)

    def test_list_targets_unreachable_returns_empty(self) -> None:
        self.assertEqual(CdpClient(config=CdpConfig(enabled=True, port=1)).list_targets(), [])

    def test_is_browser_window(self) -> None:
        for app in ("Brave-browser", "chromium", "google-chrome", "vivaldi-stable", "microsoft-edge", "Electron", "Slack-electron"):
            self.assertTrue(self.client.is_browser_window(Window("1", 1, app, "t")), app)
        for app in ("kitty", "firefox", "nautilus"):
            self.assertFalse(self.client.is_browser_window(Window("1", 1, app, "t")), app)

    def test_match_target_suffix_stripping(self) -> None:
        targets = self.client.list_targets()
        self.assertEqual(self.client.match_target(self.win, targets)["id"], "T1")
        for title, want in (("Docs - Chromium", "T2"), ("Docs - Google Chrome", "T2"),
                            ("docs - Brave", "T2"), ("Inbox - Mail", "T1")):
            win = Window("1", 1, "chromium", title)
            self.assertEqual(self.client.match_target(win, targets)["id"], want, title)

    def test_match_target_truncated_and_none(self) -> None:
        targets = self.client.list_targets()
        self.assertEqual(self.client.match_target(Window("1", 1, "brave", "Inbox - Brave"), targets)["id"], "T1")
        self.assertIsNone(self.client.match_target(Window("1", 1, "brave", "Totally Different - Brave"), targets))
        self.assertIsNone(self.client.match_target(Window("1", 1, "brave", ""), targets))
        self.assertIsNone(self.client.match_target(self.win, []))

    def test_status_disabled_makes_no_network_calls(self) -> None:
        client = CdpClient(config=CdpConfig(enabled=False, port=self.srv.port))
        with mock.patch("kessel.core.cdp.http.client.HTTPConnection") as conn, \
                mock.patch("kessel.core.cdp.socket.create_connection") as sock:
            self.assertFalse(client.is_enabled())
            st = client.status()
            self.assertIsNone(client.inspect_window(self.win))
            self.assertEqual(client.list_targets().__class__, list)
        self.assertFalse(st["enabled"])
        self.assertFalse(st["reachable"])
        self.assertEqual(st["tabs"], 0)
        sock.assert_not_called()
        self.assertEqual(self.srv.http_paths, [])
        conn.assert_called_once()  # only the explicit list_targets() call above

    def test_status_probe_when_disabled_and_enabled(self) -> None:
        off = CdpClient(config=CdpConfig(enabled=False, port=self.srv.port))
        st = off.status(probe_when_disabled=True)
        self.assertTrue(st["reachable"])
        self.assertEqual(st["tabs"], 2)
        st = self.client.status()
        expected_browser = "brave" if sys.platform != "win32" else cdp._default_browser()
        self.assertEqual(
            (st["enabled"], st["reachable"], st["tabs"], st["host"], st["port"], st["browser"]),
            (True, True, 2, "127.0.0.1", self.srv.port, expected_browser),
        )
        self.assertIn("profile_dir", st)

    def test_status_enabled_unreachable(self) -> None:
        st = CdpClient(config=CdpConfig(enabled=True, port=1)).status()
        self.assertTrue(st["enabled"])
        self.assertFalse(st["reachable"])

    def test_client_reads_config_file(self) -> None:
        cdp.save_cdp_config(CdpConfig(enabled=False, port=self.srv.port), self.cfg_path)
        client = CdpClient(config_path=self.cfg_path)
        self.assertFalse(client.is_enabled())
        cdp.toggle_cdp(self.cfg_path)
        self.assertTrue(client.is_enabled())

    # -- inspect ----------------------------------------------------------

    def test_inspect_window_populated(self) -> None:
        payload = {
            "w": 1280, "h": 720, "truncated": False,
            "elements": [
                {"id": "k1", "role": "button", "label": "Send", "value": "", "tag": "button",
                 "disabled": False, "x": 10, "y": 20, "w": 80, "h": 30},
                {"id": "k2", "role": "textbox", "label": "Search", "value": "hi", "tag": "input",
                 "disabled": False, "x": 100, "y": 20, "w": 200, "h": 30},
            ],
        }

        def handler(m, p, send):
            self.assertEqual(m, "Runtime.evaluate")
            self.assertIn("kessel:collect", p["expression"])
            self.assertTrue(p["expression"].rstrip().endswith("(true,200)"))
            self.assertTrue(p["returnByValue"])
            return js_value(payload)

        self.srv.on_command = handler
        snap = self.client.inspect_window(self.win)
        assert snap is not None
        self.assertEqual(snap.mode, "cdp")
        self.assertEqual((snap.width, snap.height), (1280, 720))
        self.assertEqual([e.label for e in snap.elements], ["Send", "Search"])
        el = snap.elements[1]
        self.assertEqual(el.index, 1)
        self.assertEqual(el.value, "hi")
        self.assertEqual((el.rect.x, el.rect.w), (100, 200))
        self.assertEqual(el.attributes["backend"], "cdp")
        self.assertEqual(el.attributes["cdp_target_id"], "T1")
        self.assertEqual(el.attributes["cdp_kessel_id"], "k2")
        self.assertEqual(el.attributes["cdp_ws_url"], self.srv.ws_url("T1"))

    def test_inspect_window_options_in_expression(self) -> None:
        seen = []
        self.srv.on_command = lambda m, p, s: (seen.append(p["expression"]), js_value({"elements": []}))[1]
        self.client.inspect_window(self.win, seen_only=False, max_elements=5)
        self.assertTrue(seen[0].rstrip().endswith("(false,5)"))

    def test_inspect_window_empty_canvas_returns_none(self) -> None:
        self.srv.on_command = lambda m, p, s: js_value({"w": 800, "h": 600, "truncated": False, "elements": []})
        self.assertIsNone(self.client.inspect_window(self.win))

    def test_inspect_window_non_browser_unmatched_or_failing(self) -> None:
        self.srv.on_command = lambda m, p, s: js_value({"elements": [{"id": "k1"}]})
        self.assertIsNone(self.client.inspect_window(Window("1", 1, "kitty", "Inbox - Mail")))
        self.assertIsNone(self.client.inspect_window(Window("1", 1, "brave", "Nope - Brave")))

        def boom(m, p, s):
            raise ValueError("Target closed")

        self.srv.on_command = boom
        self.assertIsNone(self.client.inspect_window(self.win))

    # -- verify -----------------------------------------------------------

    def test_verify_fresh_and_stale(self) -> None:
        state = {"found": True, "label": "Send", "visible": True}
        self.srv.on_command = lambda m, p, s: js_value(state)
        self.assertEqual(self.client.verify_element_fresh(self._element()), (True, ""))
        state.update(label="Send message")
        self.assertTrue(self.client.verify_element_fresh(self._element())[0])
        state.update(label="Delete everything")
        ok, why = self.client.verify_element_fresh(self._element())
        self.assertFalse(ok)
        self.assertIn("label changed", why)
        state.update(visible=False)
        self.assertFalse(self.client.verify_element_fresh(self._element())[0])
        state.clear()
        state["found"] = False
        ok, why = self.client.verify_element_fresh(self._element())
        self.assertFalse(ok)
        self.assertIn("no longer present", why)

    def test_verify_requires_cdp_handle_and_safe_id(self) -> None:
        self.assertFalse(self.client.verify_element_fresh(Element(index=0, role="button"))[0])
        bad = self._element(kid='x"]);alert(1);//')
        self.assertFalse(self.client.verify_element_fresh(bad)[0])
        self.assertEqual(self.srv.commands, [])

    # -- press ------------------------------------------------------------

    def test_press_uses_user_gesture_dom_click(self) -> None:
        def handler(m, p, s):
            if m == "Runtime.evaluate":
                self.assertIn("kessel:press", p["expression"])
                self.assertIn('("k1")', p["expression"])
                self.assertTrue(p.get("userGesture"))
                return js_value({"found": True, "clicked": True, "x": 50.0, "y": 35.0, "w": 80, "h": 30, "disabled": False})
            return {}

        self.srv.on_command = handler
        res = self.client.press(self._element())
        self.assertTrue(res.ok, res.message)
        self.assertEqual((res.path, res.delivery_mode, res.action), ("cdp", "background", "press"))
        self.assertEqual(res.data, {"x": 50.0, "y": 35.0})
        self.assertEqual([m for m, _ in self.srv.commands], ["Runtime.evaluate"])

    def test_press_stale_disabled_and_cdp_error(self) -> None:
        self.srv.on_command = lambda m, p, s: js_value({"found": False})
        res = self.client.press(self._element())
        self.assertEqual((res.ok, res.code), (False, "stale_element"))
        self.srv.on_command = lambda m, p, s: js_value({"found": True, "x": 1, "y": 1, "w": 5, "h": 5, "disabled": True})
        self.assertEqual(self.client.press(self._element()).code, "disabled")

        def boom(m, p, s):
            raise ValueError("Input blocked")

        self.srv.on_command = boom
        res = self.client.press(self._element())
        self.assertEqual((res.ok, res.code), (False, "cdp_error"))
        self.assertIn("Input blocked", res.message)
        res = self.client.press(Element(index=0, role="button"))
        self.assertEqual((res.ok, res.code), (False, "cdp_error"))

    # -- fill -------------------------------------------------------------

    def _fill_handler(self, readback):
        def handler(m, p, s):
            if m == "Runtime.evaluate":
                expr = p["expression"]
                if "kessel:fill-prepare" in expr:
                    return js_value({"found": True, "editable": True, "focused": True})
                if "kessel:readback" in expr:
                    return js_value(readback)
            return {}

        return handler

    def test_fill_with_readback(self) -> None:
        self.srv.on_command = self._fill_handler("hello world")
        res = self.client.fill(self._element("k2", "Search"), "hello world")
        self.assertTrue(res.ok, res.message)
        self.assertEqual((res.path, res.delivery_mode, res.action), ("cdp", "background", "fill"))
        self.assertEqual(res.readback, "hello world")
        self.assertTrue(res.verified)
        self.assertEqual([m for m, _ in self.srv.commands],
                         ["Runtime.evaluate", "Input.insertText", "Runtime.evaluate"])
        self.assertEqual(self.srv.commands[1][1], {"text": "hello world"})

    def test_fill_readback_mismatch_unverified(self) -> None:
        self.srv.on_command = self._fill_handler("hell")
        res = self.client.fill(self._element(), "hello")
        self.assertTrue(res.ok)
        self.assertFalse(res.verified)
        self.assertEqual(res.readback, "hell")

    def test_fill_submit_sends_enter_after_readback(self) -> None:
        self.srv.on_command = self._fill_handler("query")
        res = self.client.fill(self._element(), "query", submit=True)
        self.assertTrue(res.ok)
        self.assertTrue(res.data["submitted"])
        cmds = [(m, p.get("type")) for m, p in self.srv.commands]
        self.assertEqual(cmds[-2:], [("Input.dispatchKeyEvent", "keyDown"), ("Input.dispatchKeyEvent", "keyUp")])
        self.assertLess([m for m, _ in self.srv.commands].index("Input.insertText"), len(cmds) - 2)
        down = self.srv.commands[-2][1]
        self.assertEqual((down["key"], down["windowsVirtualKeyCode"]), ("Enter", 13))

    def test_fill_failures(self) -> None:
        self.srv.on_command = lambda m, p, s: js_value({"found": False})
        self.assertEqual(self.client.fill(self._element(), "x").code, "stale_element")
        self.srv.on_command = lambda m, p, s: js_value({"found": True, "editable": False})
        self.assertEqual(self.client.fill(self._element(), "x").code, "not_editable")
        self.assertNotIn("Input.insertText", [m for m, _ in self.srv.commands])


class HttpUrlTests(unittest.TestCase):
    def test_accepts_http_and_https(self) -> None:
        self.assertEqual(validate_http_url("https://example.com/a?b=1"), "https://example.com/a?b=1")
        self.assertEqual(validate_http_url("http://localhost:8080"), "http://localhost:8080")

    def test_rejects_dangerous_urls(self) -> None:
        for bad in ("file:///etc/passwd", "javascript:alert(1)", "data:text/html,x", "-flag", "--app=x",
                    "", "example.com", "https://"):
            with self.assertRaises(CdpSecurityError, msg=bad):
                validate_http_url(bad)


class NavigateSettleTests(TempEnvCase):
    def setUp(self) -> None:
        super().setUp()
        self.srv = MockCdpServer().start()
        self.addCleanup(self.srv.stop)
        self.srv.targets = [
            {"id": "T1", "type": "page", "title": "A", "url": "https://a/",
             "webSocketDebuggerUrl": self.srv.ws_url("T1")},
            {"id": "T2", "type": "page", "title": "B", "url": "https://b/",
             "webSocketDebuggerUrl": self.srv.ws_url("T2")},
        ]
        self.client = CdpClient(config=CdpConfig(enabled=True, port=self.srv.port))

    def test_navigate_first_target_waits_for_complete(self) -> None:
        states = iter(["loading", "interactive", "complete"])

        def handler(method, params, send):
            if method == "Runtime.evaluate":
                return js_value(next(states))
            return {}

        self.srv.on_command = handler
        res = self.client.navigate("https://example.com")
        self.assertEqual(res, {"ok": True, "url": "https://example.com", "target_id": "T1", "ready": True})
        self.assertEqual(self.srv.commands[0], ("Page.navigate", {"url": "https://example.com"}))

    def test_navigate_target_id_and_no_wait(self) -> None:
        res = self.client.navigate("https://example.com", target_id="T2", wait_ready=False)
        self.assertEqual(res["target_id"], "T2")
        self.assertFalse(res["ready"])
        self.assertEqual([m for m, _ in self.srv.commands], ["Page.navigate"])

    def test_navigate_timeout_not_ready(self) -> None:
        self.srv.on_command = lambda m, p, s: js_value("loading")
        res = self.client.navigate("https://example.com", timeout=0.3)
        self.assertTrue(res["ok"])
        self.assertFalse(res["ready"])

    def test_navigate_rejects_bad_url_and_missing_target(self) -> None:
        with self.assertRaises(CdpSecurityError):
            self.client.navigate("file:///etc/passwd")
        self.assertEqual(self.srv.commands, [])
        with self.assertRaises(CdpError):
            self.client.navigate("https://example.com", target_id="nope")
        self.srv.targets = []
        with self.assertRaises(CdpError):
            self.client.navigate("https://example.com")

    def test_wait_dom_settled_stable(self) -> None:
        self.srv.on_command = lambda m, p, s: js_value("complete|3|Title")
        res = self.client.wait_dom_settled(stable_ms=100, timeout_s=3)
        self.assertEqual(res, {"settled": True, "ready_state": "complete"})
        self.assertGreaterEqual(len([1 for m, _ in self.srv.commands if m == "Runtime.evaluate"]), 2)

    def test_wait_dom_settled_waits_for_change_to_stop(self) -> None:
        n = {"i": 0}

        def handler(method, params, send):
            n["i"] += 1
            return js_value(f"complete|{min(n['i'], 4)}|T")

        self.srv.on_command = handler
        self.assertTrue(self.client.wait_dom_settled(stable_ms=150, timeout_s=3)["settled"])
        self.assertGreaterEqual(n["i"], 5)

    def test_wait_dom_settled_timeout_and_errors(self) -> None:
        self.srv.on_command = lambda m, p, s: js_value("loading|0|")
        self.assertEqual(self.client.wait_dom_settled(stable_ms=50, timeout_s=0.3), {"settled": False})
        self.assertEqual(self.client.wait_dom_settled("nope", timeout_s=0.3), {"settled": False})
        self.assertEqual(CdpClient(config=CdpConfig(enabled=True, port=1)).wait_dom_settled(timeout_s=0.2),
                         {"settled": False})


class ScriptTests(unittest.TestCase):
    def test_scripts_are_marked_and_balanced(self) -> None:
        for name, marker in (("_COLLECT_JS", "collect"), ("_VERIFY_JS", "verify"), ("_PRESS_JS", "press"),
                             ("_FILL_JS", "fill-prepare"), ("_READBACK_JS", "readback")):
            js = getattr(cdp, name)
            self.assertTrue(js.startswith(f"/*kessel:{marker}*/"), name)
            for a, b in ("()", "{}", "[]"):
                self.assertEqual(js.count(a), js.count(b), f"{name} {a}{b}")

    def test_collect_keeps_opacity_zero_toggle_with_visible_label(self) -> None:
        js = cdp._COLLECT_JS
        self.assertIn("parseFloat(cs.opacity)===0&&!visibleLabelToggle(el,r)", js)
        fn = js[js.index("function visibleLabelToggle"):js.index("var nodes=")]
        for needle in ("'checkbox'", "'radio'", "r.width<12", "r.height<12", "el.labels",
                       "ls.display!=='none'", "ls.visibility!=='hidden'", "parseFloat(ls.opacity)>0",
                       "lr.width>0", "lr.height>0"):
            self.assertIn(needle, fn)


if __name__ == "__main__":
    unittest.main()
