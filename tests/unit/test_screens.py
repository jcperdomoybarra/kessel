"""``KESSEL_DISPLAY_TARGET=bot``: the Bot Screen or nothing, whatever starts, stops or restarts first."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from kessel.adapters.mcp import TOOL_DEFINITIONS, launch, screens
from kessel.adapters.mcp import server as mcp_server
from kessel.core import cdp
from kessel.core.types import Window

REPO = Path(__file__).resolve().parents[2]
BOT = {"DISPLAY": ":21", "XAUTHORITY": "/h/Xauthority", "DBUS_SESSION_BUS_ADDRESS": "unix:path=/tmp/dbus-a",
       "XDG_CONFIG_HOME": "/h/xdg"}
# A stand-in for the pinned serve-mcp: answers with the screen variables it was given, dies on kessel_media.
CHILD = r"""
import json, os, sys
for line in sys.stdin:
    req = json.loads(line)
    if req["params"]["name"] == "kessel_media":
        sys.exit(1)
    if req["params"]["arguments"].get("bad"):
        print(json.dumps({"id": req["id"], "error": {"code": -32602, "message": "bad argument"}}), flush=True)
        continue
    seen = {k: os.getenv(k) for k in ("DISPLAY", "XAUTHORITY", "DBUS_SESSION_BUS_ADDRESS", "WAYLAND_DISPLAY",
            "KESSEL_DISPLAY_TARGET", "KESSEL_PINNED_DISPLAY", "KESSEL_APP_XDG_CONFIG_HOME", "XDG_CONFIG_HOME")}
    seen.update(pid=os.getpid(), args=req["params"]["arguments"])
    print(json.dumps({"id": req["id"], "result": {"content": [{"type": "text", "text": json.dumps(seen)}],
                                                  "isError": False}}), flush=True)
"""


@unittest.skipUnless(sys.platform == "linux", "Linux only")
class ScreenRouterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.bot: dict[str, str] = {}
        self.touched = 0
        env = mock.patch.dict(os.environ, {"DISPLAY": ":0", "WAYLAND_DISPLAY": "wayland-1", "XDG_CONFIG_HOME": "/u/cfg",
                                           "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1/bus",
                                           "KESSEL_DISPLAY_TARGET": "bot"})
        env.start()
        self.addCleanup(env.stop)
        self.router = self.make()

    def make(self, **kw) -> screens.ScreenRouter:
        def touch() -> None:
            self.touched += 1

        router = screens.ScreenRouter(child_cmd=[sys.executable, "-c", CHILD], read_bot=lambda: dict(self.bot),
                                      touch_bot=touch, **kw)
        self.addCleanup(router.close)
        return router

    def call(self, tool: str = "kessel_windows", router=None, **arguments):
        response = (router or self.router).handle_line(json.dumps(
            {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}))
        self.assertEqual(response["id"], 7)
        if "error" in response:
            return response["error"]
        return json.loads(response["result"]["content"][0]["text"])

    def test_bot_screen_off_refuses_and_starts_nothing(self):
        with mock.patch.object(screens.subprocess, "Popen") as popen:
            for tool in ("kessel_windows", "kessel_run", "kessel_press", "kessel_media", "kessel_doctor"):
                self.assertEqual(self.call(tool)["code"], "bot_screen_off", tool)
        popen.assert_not_called()

    def test_finds_a_bot_screen_started_later(self):
        self.assertEqual(self.call()["code"], "bot_screen_off")
        self.bot = dict(BOT)
        seen = self.call()
        self.assertEqual((seen["DISPLAY"], seen["XAUTHORITY"], seen["DBUS_SESSION_BUS_ADDRESS"]),
                         (":21", "/h/Xauthority", "unix:path=/tmp/dbus-a"))
        self.assertEqual((seen["KESSEL_PINNED_DISPLAY"], seen["WAYLAND_DISPLAY"]), (":21", None))
        self.assertEqual(self.touched, 1)  # keeps Hermes from stopping the screen as idle

    def test_one_child_is_reused_and_replaced_when_the_screen_restarts(self):
        self.bot = dict(BOT)
        first = self.call()["pid"]
        self.assertEqual(self.call()["pid"], first)
        self.bot = {**BOT, "DBUS_SESSION_BUS_ADDRESS": "unix:path=/tmp/dbus-b"}  # same :21, new session
        seen = self.call()
        self.assertNotEqual(seen["pid"], first)
        self.assertEqual(seen["DBUS_SESSION_BUS_ADDRESS"], "unix:path=/tmp/dbus-b")
        self.bot = {}
        self.assertEqual(self.call()["code"], "bot_screen_off")
        self.assertEqual(self.router._children, {})  # nothing left holding the old screen

    def test_screen_without_its_own_bus_never_uses_the_login_bus(self):
        self.bot = {k: v for k, v in BOT.items() if k != "DBUS_SESSION_BUS_ADDRESS"}
        self.assertEqual(self.call()["DBUS_SESSION_BUS_ADDRESS"], screens.NO_BUS)

    def test_child_that_dies_reports_unknown_outcome_without_retrying(self):
        self.bot = dict(BOT)
        before = self.call()["pid"]
        self.assertEqual(self.call("kessel_media")["code"], "screen_lost")
        self.assertNotEqual(self.call()["pid"], before)  # and the next call works

    def test_user_desktop_only_when_asked_and_only_for_that_call(self):
        self.bot = dict(BOT)
        seen = self.call(screen="user")
        self.assertEqual((seen["DISPLAY"], seen["KESSEL_DISPLAY_TARGET"]), (":0", "host"))
        self.assertEqual((seen["DBUS_SESSION_BUS_ADDRESS"], seen["KESSEL_PINNED_DISPLAY"]),
                         ("unix:path=/run/user/1/bus", None))
        self.assertNotIn("screen", seen["args"])
        self.assertEqual(self.call()["DISPLAY"], ":21")
        self.bot = {}
        self.assertEqual(self.call()["code"], "bot_screen_off")  # the open user child is not a fallback
        self.assertEqual(self.call(screen="user")["DISPLAY"], ":0")
        self.assertEqual(self.call(screen="host")["code"], mcp_server.INVALID_PARAMS)

    def test_user_child_forgets_a_bot_screen_environment(self):
        seen = self.call(router=self.make(own_display=":21"), screen="user")
        self.assertEqual((seen["DISPLAY"], seen["DBUS_SESSION_BUS_ADDRESS"]), (None, None))  # host mode finds the seat

    def test_child_errors_and_app_dirs_pass_through(self):
        self.bot = dict(BOT)
        self.assertEqual(self.call(bad=True), {"code": -32602, "message": "bad argument"})
        seen = self.call()
        self.assertEqual((seen["KESSEL_APP_XDG_CONFIG_HOME"], seen["XDG_CONFIG_HOME"]), ("/h/xdg", "/u/cfg"))

    def test_screen_argument_is_advertised_only_here(self):
        router = self.make(allowed_tools=["kessel_run", "kessel_windows"])
        tools = router.handle_line('{"jsonrpc":"2.0","id":1,"method":"tools/list"}')["result"]["tools"]
        self.assertEqual({t["name"] for t in tools}, {"kessel_run", "kessel_windows"})
        for tool in tools:
            self.assertEqual(tool["inputSchema"]["properties"]["screen"]["default"], "bot")
        self.assertFalse(any("screen" in t["inputSchema"]["properties"] for t in TOOL_DEFINITIONS))
        self.assertEqual(self.call("kessel_press", router=router)["code"], mcp_server.INVALID_PARAMS)


@unittest.skipUnless(sys.platform == "linux", "Linux only")
class ServeRoutingTests(unittest.TestCase):
    def test_real_server_with_the_bot_screen_off_sees_no_window_at_all(self):
        req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "kessel_windows", "arguments": {}}}
        with tempfile.TemporaryDirectory() as home, \
                mock.patch.dict(os.environ, {"HERMES_HOME": home, "KESSEL_DISPLAY_TARGET": "bot"}):
            for name in ("DISPLAY", "DBUS_SESSION_BUS_ADDRESS", cdp.ENV_PINNED):
                os.environ.pop(name, None)
            out = subprocess.run([sys.executable, "-m", "kessel.cli.main", "serve-mcp"], input=json.dumps(req) + "\n",
                                 capture_output=True, text=True, timeout=20, cwd=REPO).stdout
        self.assertIn("bot_screen_off", out)

    def serve(self, **env):
        drop = {k: "" for k in ("KESSEL_DISPLAY_TARGET", cdp.ENV_PINNED)}
        with mock.patch.dict(os.environ, {**drop, **env}), \
                mock.patch.object(mcp_server, "_serve_bot_only", return_value=42) as routed, \
                mock.patch.object(mcp_server, "hydrate_linux_session_env") as hydrate, \
                mock.patch.object(mcp_server, "load_driver", return_value=mock.Mock()), \
                mock.patch.object(mcp_server, "_load_perception", return_value=None), \
                mock.patch.object(mcp_server, "EngramStore"):
            mcp_server.serve(stdin=io.StringIO(""), stdout=io.StringIO())
        return routed.called, hydrate.called

    def test_only_bot_mode_is_routed_and_a_pinned_child_keeps_its_screen(self):
        self.assertEqual(self.serve(), (False, True))  # auto: Omarchy and every other desktop, as always
        self.assertEqual(self.serve(KESSEL_DISPLAY_TARGET="host"), (False, True))
        self.assertEqual(self.serve(KESSEL_DISPLAY_TARGET="bot"), (True, False))
        self.assertEqual(self.serve(KESSEL_DISPLAY_TARGET="bot", KESSEL_PINNED_DISPLAY=":21"), (False, False))


class LaunchedAppEnvTests(unittest.TestCase):
    def test_apps_get_the_screen_profile_and_kessel_keeps_the_users(self):
        popen = mock.Mock(return_value=mock.Mock(pid=5))
        launch.spawn_detached(["x"], base_env={"XDG_CONFIG_HOME": "/u", "KESSEL_APP_XDG_CONFIG_HOME": "/h"},
                              popen_fn=popen)
        self.assertEqual(popen.call_args.kwargs["env"], {"XDG_CONFIG_HOME": "/h"})
        launch.spawn_detached(["x"], base_env={"XDG_CONFIG_HOME": "/u"}, popen_fn=popen)
        self.assertEqual(popen.call_args.kwargs["env"], {"XDG_CONFIG_HOME": "/u"})

    def test_chrome_in_the_screen_profile_skips_its_welcome_and_only_there(self):
        popen = mock.Mock(return_value=mock.Mock(pid=5))
        argv = ["/usr/bin/google-chrome", "https://a/"]
        launch.spawn_detached(argv, base_env={"KESSEL_APP_XDG_CONFIG_HOME": "/h"}, popen_fn=popen)
        self.assertEqual(popen.call_args.args[0], [argv[0], *launch.FRESH_PROFILE_FLAGS, argv[1]])
        launch.spawn_detached(argv, base_env={}, popen_fn=popen)
        self.assertEqual(popen.call_args.args[0], argv)


class CdpScreenTests(unittest.TestCase):
    """A debugging port is shared by every screen: only a browser with a window on ours may be driven."""

    def setUp(self) -> None:
        from tests.unit.test_cdp import MockCdpServer
        self.srv = MockCdpServer().start()
        self.addCleanup(self.srv.stop)
        self.srv.browser_ws = f"ws://127.0.0.1:{self.srv.port}/devtools/browser/B1"
        self.srv.targets = [{"id": "T1", "type": "page", "title": "A", "url": "https://a/",
                             "webSocketDebuggerUrl": self.srv.ws_url("T1")}]
        self.srv.on_command = lambda m, p, s: (
            {"processInfo": [{"type": "renderer", "id": 12}, {"type": "browser", "id": 11}]}
            if m == "SystemInfo.getProcessInfo" else {})
        self.client = cdp.CdpClient(config=cdp.CdpConfig(enabled=True, port=self.srv.port))

    def test_browser_on_another_screen_is_never_read_or_driven(self):
        self.client.screen_pids = lambda: {12, 99}
        self.assertTrue(self.client.is_foreign())
        self.assertEqual(self.client.list_targets(), [])
        self.assertIsNone(self.client.inspect_window(Window(id="0x1", pid=99, app="chrome", title="A")))
        with self.assertRaises(cdp.CdpError):
            self.client.navigate("https://example.com")
        self.assertNotIn("Page.navigate", [m for m, _ in self.srv.commands])

    def test_browser_on_this_screen_works_and_is_checked_once(self):
        self.client.screen_pids = lambda: {11}
        self.assertFalse(self.client.is_foreign())
        self.assertEqual(len(self.client.list_targets()), 1)
        self.assertEqual([m for m, _ in self.srv.commands], ["SystemInfo.getProcessInfo"])

    def test_unpinned_kessel_asks_nothing_extra(self):
        self.assertFalse(self.client.is_foreign())
        self.assertEqual(len(self.client.list_targets()), 1)
        self.assertEqual((self.srv.commands, self.srv.http_paths), ([], ["/json/list"]))


if __name__ == "__main__":
    unittest.main()
