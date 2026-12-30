"""``kessel serve-stdio`` and the Hermes adapter, end to end over a real child on a MockDriver.

Runs on system python and on Hermes' venv. The adapter tests use Hermes' real
``tools.computer_use.backend`` (from the venv, PYTHONPATH or ``~/.hermes/hermes-agent``) and are
skipped where Hermes is absent. Nothing here touches the desktop or writes under ``~/.hermes``.
"""

from __future__ import annotations

import ast
import contextlib
import inspect
import io
import json
import os
import subprocess
import sys
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from tests.unit.stdio_mock import WINDOW_ID

REPO = Path(__file__).resolve().parents[2]
ADAPTER_DIR = REPO / "kessel" / "adapters" / "hermes"
HERMES_AGENT = Path(os.environ.get("HERMES_AGENT_DIR", Path.home() / ".hermes" / "hermes-agent"))
SERVER = [sys.executable, "-m", "kessel.cli.main", "serve-stdio", "--driver", "tests.unit.stdio_mock:make_driver"]
WID = int(WINDOW_ID, 16)


def _load_hermes() -> bool:
    prev, sys.dont_write_bytecode = sys.dont_write_bytecode, True  # no .pyc files inside ~/.hermes
    try:
        with contextlib.suppress(ImportError):
            import tools.computer_use.backend  # noqa: F401
            return True
        if (HERMES_AGENT / "tools" / "computer_use" / "backend.py").is_file():
            sys.path.append(str(HERMES_AGENT))
            with contextlib.suppress(ImportError):
                import tools.computer_use.backend  # noqa: F401
                return True
            sys.path.remove(str(HERMES_AGENT))
        return False
    finally:
        sys.dont_write_bytecode = prev


HAVE_HERMES = _load_hermes()
if HAVE_HERMES:
    from tools.computer_use import backend as hermes
    from kessel.adapters import hermes as adapter


def _child_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(REPO), env.get("PYTHONPATH"))))
    return env


class StdioServerTests(unittest.TestCase):
    def spawn(self, risk_mode: str = "enforce", *extra: str) -> subprocess.Popen:
        proc = subprocess.Popen(
            [*SERVER, "--risk-mode", risk_mode, *extra], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, env=_child_env(), cwd=REPO,
        )

        def cleanup():
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            for stream in (proc.stdin, proc.stdout):
                with contextlib.suppress(OSError):
                    stream.close()

        self.addCleanup(cleanup)
        self._ids = 0
        return proc

    def rpc(self, proc, method, raw: str | None = None, **params):
        self._ids += 1
        proc.stdin.write(raw if raw is not None else
                         json.dumps({"id": self._ids, "method": method, "params": params}) + "\n")
        proc.stdin.flush()
        return json.loads(proc.stdout.readline())

    def test_session_ping_windows_inspect_press_and_shutdown(self):
        proc = self.spawn()
        ping = self.rpc(proc, "ping")
        self.assertTrue(ping["ok"])
        self.assertEqual(ping["result"]["driver"], "mock")
        self.assertEqual(ping["result"]["risk_mode"], "enforce")
        self.assertIn("version", ping["result"])

        windows = self.rpc(proc, "list_windows")["result"]
        self.assertEqual([w["id"] for w in windows], [WINDOW_ID, "0x2"])

        snap = self.rpc(proc, "inspect", window=WINDOW_ID, fallback_visual=False)["result"]
        self.assertEqual([e["label"] for e in snap["elements"]], ["OK", "Post", "What's happening?"])
        ok = snap["elements"][0]

        pressed = self.rpc(proc, "press", index=0, token=ok["token"], snapshot_id=snap["snapshot_id"])
        self.assertTrue(pressed["ok"])
        self.assertTrue(pressed["result"]["ok"])

        stale = self.rpc(proc, "press", index=0, token="0" * 16)
        self.assertTrue(stale["ok"])  # transport fine, action refused
        self.assertEqual(stale["result"]["code"], "stale_element")

        post = snap["elements"][1]
        blocked = self.rpc(proc, "press", index=1, token=post["token"])["result"]
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["code"], "confirmation_required")

        self.assertEqual(self.rpc(proc, "shutdown"), {"id": self._ids, "ok": True, "result": {"stopping": True}})
        self.assertEqual(proc.wait(timeout=5), 0)

    def test_protocol_errors_keep_the_session_alive(self):
        proc = self.spawn()
        self.assertEqual(self.rpc(proc, None, raw="{nope\n")["error"]["code"], "invalid_json")
        self.assertEqual(self.rpc(proc, "explode")["error"]["code"], "unknown_method")
        self.assertEqual(self.rpc(proc, "press")["error"]["code"], "invalid_params")
        self.assertEqual(self.rpc(proc, "keys", combo="a", delivery_mode="sideways")["error"]["code"],
                         "invalid_params")
        self.assertEqual(self.rpc(proc, "inspect", window="no-such-app")["error"]["code"], "window_not_found")
        self.assertTrue(self.rpc(proc, "ping")["ok"])

    def test_foreground_required_and_media(self):
        proc = self.spawn()
        click = self.rpc(proc, "click_xy", x=10, y=20)["result"]
        self.assertEqual(click["code"], "foreground_required")
        self.assertTrue(self.rpc(proc, "click_xy", x=10, y=20, delivery_mode="foreground")["result"]["ok"])
        self.assertEqual(self.rpc(proc, "media_status")["result"][0]["player"], "spotify")

    def test_delegated_risk_mode_lets_post_through(self):
        proc = self.spawn("delegated")
        snap = self.rpc(proc, "inspect")["result"]
        self.assertTrue(self.rpc(proc, "press", index=1, token=snap["elements"][1]["token"])["result"]["ok"])

    def test_closing_stdin_exits_cleanly(self):
        proc = self.spawn()
        self.assertTrue(self.rpc(proc, "ping")["ok"])
        proc.stdin.close()
        self.assertEqual(proc.wait(timeout=5), 0)

    def test_idle_timeout_exits_cleanly(self):
        proc = self.spawn("enforce", "--idle-timeout", "0.25")
        self.assertTrue(self.rpc(proc, "ping")["ok"])
        self.assertEqual(proc.wait(timeout=5), 0)  # nobody asked anything: the process freed itself

    def test_idle_timeout_still_serves_pipelined_requests(self):
        proc = self.spawn("enforce", "--idle-timeout", "0.25")
        proc.stdin.write('{"id": 1, "method": "ping"}\n{"id": 2, "method": "list_windows"}\n')
        proc.stdin.flush()
        self.assertEqual([json.loads(proc.stdout.readline())["id"] for _ in range(2)], [1, 2])
        self.assertEqual(proc.wait(timeout=5), 0)

    def test_idle_timeout_is_ignored_without_a_real_fd(self):
        from kessel.cli.stdio_server import serve
        from kessel.core.engine import KesselEngine
        from tests.unit.stdio_mock import make_driver

        out = io.StringIO()
        stdin = io.StringIO('{"id": 1, "method": "ping"}\n')
        self.assertEqual(serve(engine=KesselEngine(make_driver()), stdin=stdin, stdout=out, idle_timeout=0.01), 0)
        self.assertTrue(json.loads(out.getvalue())["ok"])

    def test_utf8_stdio_roundtrip_with_cp1252_locale(self):
        env = _child_env()
        env["PYTHONUTF8"] = "0"
        env["PYTHONIOENCODING"] = "cp1252"
        cmd = [sys.executable, "-m", "kessel.cli.main", "serve-stdio", "--driver",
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
        raw = {"id": 1, "method": "type_text", "params": {"text": text, "delivery_mode": "foreground"}}
        escaped = {"id": 2, "method": "type_text", "params": {"text": text, "delivery_mode": "foreground"}}
        proc.stdin.write((
            json.dumps(raw, ensure_ascii=False) + "\n"
            + json.dumps(escaped, ensure_ascii=True) + "\n"
            + json.dumps({"id": 3, "method": "ping"}) + "\n"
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
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["readback"], text)
            self.assertEqual(result["data"]["codepoints"], [ord(c) for c in text])
            self.assertIn(text, result["message"])

    def test_stray_prints_never_reach_the_protocol(self):
        from kessel.cli.stdio_server import serve
        from kessel.core.engine import KesselEngine
        from tests.unit.stdio_mock import make_driver

        driver = make_driver()
        driver.doctor = lambda: print("debug noise") or []
        out, err = io.StringIO(), io.StringIO()
        stdin = io.StringIO('{"id": 1, "method": "doctor"}\n{"id": 2, "method": "shutdown"}\n')
        with mock.patch.object(sys, "stdout", new=out), mock.patch.object(sys, "stderr", new=err):
            self.assertEqual(serve(engine=KesselEngine(driver), stdin=stdin), 0)
            self.assertIs(sys.stdout, out)  # restored
        lines = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual([r["id"] for r in lines], [1, 2])
        self.assertEqual(err.getvalue(), "debug noise\n")


@unittest.skipUnless(HAVE_HERMES, "Hermes tools.computer_use.backend not importable")
class HermesAdapterTests(unittest.TestCase):
    def setUp(self):
        # Hermetic: the real bots.desktop.runtime (importable with PYTHONPATH=hermes-agent) reads and
        # stamps ~/.hermes state; tests opt into a fake Bot Desktop with bot_desktop().
        self.real_bot_desktop = adapter._bot_desktop
        patcher = mock.patch.object(adapter, "_bot_desktop", return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)
        config = mock.patch.object(adapter.screen, "hermes_config", return_value={})
        self.hermes_config = config.start()
        self.addCleanup(config.stop)

    def bot_desktop(self, *, running: bool, installed: bool = True):
        published = {"DISPLAY": ":20", "XAUTHORITY": "/hermes/bot-desktop/Xauthority",
                     "DBUS_SESSION_BUS_ADDRESS": "unix:path=/tmp/dbus-bot"}

        def desktop_env(base_env=None):  # mirrors bots.desktop.runtime.desktop_env
            env = dict(os.environ if base_env is None else base_env)
            if running:
                env.update(published)
                env["XDG_SESSION_TYPE"] = "x11"
                env.pop("WAYLAND_DISPLAY", None)
            return env

        runtime = types.SimpleNamespace(desktop_env=desktop_env, is_running=lambda: running,
                                        missing_binaries=lambda: [] if installed else ["Xvnc"])
        adapter._bot_desktop.return_value = runtime
        return runtime

    def backend(self, permission_mode: str = "standard", command=None) -> "adapter.KesselBackend":
        backend = adapter.KesselBackend(permission_mode=permission_mode, command=command or SERVER)
        self.addCleanup(backend.stop)
        return backend

    def started(self, **kwargs) -> "adapter.KesselBackend":
        backend = self.backend(**kwargs)
        backend.start()
        return backend

    # -- contract -----------------------------------------------------------

    def test_register_discovers_the_provider(self):
        collected = []
        ctx = type("Ctx", (), {"register_computer_use_provider": lambda self, p: collected.append(p)})()
        adapter.register(ctx)
        (provider,) = collected
        self.assertIsInstance(provider, hermes.ComputerUseProvider)
        self.assertEqual(provider.name, "kessel")
        self.assertEqual(provider.display_name, "Kessel (structured Linux: Wayland/X11 + AT-SPI2)")
        backend = provider.create_backend(permission_mode="standard")
        self.assertIsInstance(backend, hermes.ComputerUseBackend)
        self.assertIsNone(backend.proc)  # unstarted: Hermes calls start()
        # Hermes' cheap discovery heuristic (_is_computer_use_dir) reads the first 8 KiB of __init__.py
        head = (ADAPTER_DIR / "__init__.py").read_text(encoding="utf-8-sig")[:8192]
        self.assertTrue("register_computer_use_provider" in head or "ComputerUseProvider" in head)
        self.assertIn("name: kessel", (ADAPTER_DIR / "plugin.yaml").read_text())

    def test_signatures_match_hermes_backend(self):
        self.assertFalse(getattr(adapter.KesselBackend, "__abstractmethods__", None))
        self.assertFalse(getattr(adapter.KesselProvider, "__abstractmethods__", None))
        for name in ("capture", "click", "drag", "scroll", "type_text", "key", "list_apps", "list_windows",
                     "focus_app", "set_value", "start", "stop", "is_available"):
            ours = inspect.signature(getattr(adapter.KesselBackend, name)).parameters
            theirs = inspect.signature(getattr(hermes.ComputerUseBackend, name)).parameters
            self.assertEqual(list(ours), list(theirs), name)
            self.assertEqual([p.kind for p in ours.values()], [p.kind for p in theirs.values()], name)

    def test_adapter_imports_only_stdlib_and_hermes_types(self):
        tree = ast.parse((ADAPTER_DIR / "__init__.py").read_text())
        modules = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        modules |= {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module and not n.level}
        foreign = {m for m in modules if m.split(".")[0] not in sys.stdlib_module_names}
        self.assertEqual(foreign, {"tools.computer_use.backend"})
        self.assertLess(len((ADAPTER_DIR / "__init__.py").read_text().splitlines()), 600)  # stays a translator

    # -- session ------------------------------------------------------------

    def test_session_roundtrip_and_no_orphan(self):
        backend = self.started()
        proc = backend.proc
        self.assertEqual(backend.server_info["risk_mode"], "enforce")

        windows = backend.list_windows()
        self.assertEqual(windows[0], {"app_name": "brave-browser", "pid": 4242, "window_id": WID,
                                      "title": "X - Brave", "off_screen": False, "z_index": 1,
                                      "workspace": "2", "focused": True})
        self.assertTrue(windows[1]["off_screen"])
        self.assertEqual(backend._wid_str(WID), WINDOW_ID)
        self.assertEqual(backend._wid_str(windows[1]["window_id"]), "0x2")
        self.assertEqual(backend.list_apps()[0], {"name": "brave-browser", "pid": 4242, "window_count": 1})

        cap = backend.capture(mode="ax")
        self.assertIsInstance(cap, hermes.CaptureResult)
        self.assertEqual((cap.mode, cap.app, cap.window_title, cap.png_b64), ("ax", "brave-browser", "X - Brave", None))
        self.assertEqual((cap.width, cap.height), (640, 480))
        ok, post, field = cap.elements
        self.assertIsInstance(ok, hermes.UIElement)
        # window-relative: global (110.4, 220) minus the window origin (100, 200)
        self.assertEqual((ok.index, ok.role, ok.label, ok.bounds), (0, "button", "OK", (10, 20, 80, 30)))
        self.assertIn("window-relative logical pixels (0..640, 0..480)", cap.note)
        self.assertEqual(post.bounds, (0, 0, 0, 0))
        self.assertEqual(len(ok.element_token), 16)
        self.assertEqual((ok.pid, ok.window_id, ok.app), (4242, WID, "brave-browser"))
        self.assertTrue(field.attributes["editable"])
        self.assertEqual(backend.input_target(), {"app": "brave-browser", "pid": 4242, "window_id": WID})

        res = backend.click(element=0)
        self.assertIsInstance(res, hermes.ActionResult)
        self.assertTrue(res.ok)
        self.assertEqual((res.effect, res.path, res.delivery_mode), ("confirmed", "atspi_action", "background"))
        self.assertEqual(backend.click(element=1).code, "confirmation_required")  # "Post", no geometry needed

        backend.stop()
        self.assertIsNotNone(proc.poll())
        self.assertIsNone(backend.proc)
        backend.stop()  # idempotent
        self.assertEqual(backend.click(element=0).code, "backend_unavailable")

    def test_capture_targets_and_modes(self):
        backend = self.started()
        backend.capture(mode="ax", window_id=backend.list_windows()[1]["window_id"])
        self.assertEqual(backend.input_target()["app"], "kitty")
        backend.capture(mode="ax", pid=4242)
        self.assertEqual(backend.input_target()["window_id"], WID)
        backend.capture(mode="ax", app="kitty")
        self.assertEqual(backend.input_target()["pid"], 4343)

        som = backend.capture()  # structured controls: no heavy PNG
        self.assertEqual((som.mode, som.png_b64, len(som.elements)), ("som", None, 3))
        vision = backend.capture(mode="vision")
        self.assertEqual((vision.png_b64, vision.image_mime_type, vision.elements), ("AAAA", "image/png", []))
        self.assertEqual(backend.click(element=0).code, "stale_element")  # a new capture replaces indices

        missing = backend.capture(mode="ax", app="no-such-app")
        self.assertEqual((missing.elements, missing.png_b64), ([], None))
        self.assertIn("No window matches", missing.note)
        self.assertEqual(backend.input_target(), {"app": None, "pid": None, "window_id": None})
        with self.assertRaises(ValueError):
            backend.capture(mode="pixels")

    def test_input_fence_aborts_before_anything_is_sent(self):
        backend = self.started()
        backend.capture(mode="ax")

        class HumanHasControl(Exception):
            pass

        def fence():
            raise HumanHasControl("user took over")

        backend.input_fence = fence
        calls = [
            lambda: backend.click(element=0), lambda: backend.click(x=1, y=2, delivery_mode="foreground"),
            lambda: backend.type_text("hi"), lambda: backend.key("ctrl+s"),
            lambda: backend.set_value("x", element=2), lambda: backend.scroll(direction="down"),
            lambda: backend.drag(from_xy=(0, 0), to_xy=(1, 1)), lambda: backend.focus_app("kitty"),
        ]
        with mock.patch.object(backend, "_call", wraps=backend._call) as spy:
            for call in calls:
                with self.assertRaises(HumanHasControl):  # propagated: tool.py maps it to human_has_control
                    call()
            spy.assert_not_called()

    def test_fence_rechecked_after_focus_change(self):
        backend = self.started()
        backend.capture(mode="ax")
        seen = []

        def fence():
            seen.append(1)
            if len(seen) == 2:
                raise RuntimeError("lease moved during focus")

        backend.input_fence = fence
        with mock.patch.object(backend, "_call", wraps=backend._call) as spy:
            with self.assertRaises(RuntimeError):
                backend.key("ctrl+s", delivery_mode="foreground")
        self.assertEqual([c.args[0] for c in spy.call_args_list], ["focus_window"])  # keys never sent

    def test_background_escalates_to_foreground(self):
        backend = self.started()
        backend.capture(mode="ax")
        res = backend.click(x=10, y=20, delivery_mode="background")
        self.assertFalse(res.ok)
        self.assertEqual(res.code, "background_unavailable")
        self.assertEqual(res.escalation["recommended"], "foreground")
        self.assertTrue(res.escalation["reason"])
        for res in (backend.key("ctrl+s"), backend.type_text("hi"), backend.scroll(direction="down"),
                    backend.click(x=10, y=20)):
            self.assertEqual((res.code, res.escalation["recommended"]), ("background_unavailable", "foreground"))

        self.assertTrue(backend.click(x=10, y=20, delivery_mode="foreground").ok)
        self.assertTrue(backend.key("ctrl+s", delivery_mode="foreground").ok)
        self.assertTrue(backend.click(element=0, button="right", delivery_mode="foreground").ok)  # center px
        self.assertEqual(backend.click(element=1, click_count=2, delivery_mode="foreground").code,
                         "unsupported_action")  # no geometry
        self.assertEqual(backend.drag(from_xy=(0, 0), to_xy=(1, 1)).code, "unsupported_action")
        self.assertEqual(backend.click().code, "invalid_arguments")

    def test_set_value_escalation_and_foreground_typing_route(self):
        backend = self.started()
        backend.capture(mode="ax")
        self.assertTrue(backend.set_value("hola", element=0).ok)  # plain EditableText path
        res = backend.set_value("hola", element=2)  # React field refuses background
        self.assertEqual((res.ok, res.action, res.code), (False, "set_value", "background_unavailable"))
        self.assertEqual(res.escalation["recommended"], "foreground")
        self.assertIn("type(", res.escalation["reason"])

        self.assertEqual(backend.type_text("hola").code, "background_unavailable")  # hand-off survives
        typed = backend.type_text("hola", delivery_mode="foreground")
        self.assertTrue(typed.ok)
        self.assertEqual((typed.path, typed.meta["readback"]), ("paste", "hola"))

    def test_focus_app_targets_and_clears_foreign_indices(self):
        backend = self.started()
        backend.capture(mode="ax")
        res = backend.focus_app("kitty")
        self.assertTrue(res.ok)
        self.assertEqual(backend.input_target()["app"], "kitty")
        self.assertEqual(backend.click(element=0).code, "stale_element")
        self.assertTrue(backend.focus_app("Brave", raise_window=True).ok)
        self.assertEqual(backend.focus_app("nothing").code, "window_not_found")

    def test_risk_mode_follows_permission_mode(self):
        with mock.patch.dict(os.environ, {"KESSEL_RISK_MODE": ""}):
            self.assertEqual(adapter.risk_mode_for("standard"), "enforce")
            self.assertEqual(adapter.risk_mode_for("bounded"), "enforce")
            self.assertEqual(adapter.risk_mode_for("unrestricted"), "delegated")
        with mock.patch.dict(os.environ, {"KESSEL_RISK_MODE": "off"}):
            self.assertEqual(adapter.risk_mode_for("standard"), "off")
        with mock.patch.dict(os.environ, {"KESSEL_RISK_MODE": ""}):
            backend = self.started(permission_mode="unrestricted")
        self.assertEqual(backend.server_info["risk_mode"], "delegated")
        backend.capture(mode="ax")
        self.assertTrue(backend.click(element=1).ok)  # Hermes' own approval gate owns "Post"

    # -- T6b: idle timeout, coordinates, hybrid apps --------------------------

    def _wait_dead(self, proc, at_least: float = 0.4):
        time.sleep(at_least)
        deadline = time.monotonic() + 5
        while proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        return proc.poll()

    def test_idle_timeout_frees_ram_and_next_call_respawns(self):
        with mock.patch.dict(os.environ, {"KESSEL_IDLE_TIMEOUT": "0.25"}):
            backend = self.started()
            first = backend.proc
            self.assertEqual(first.args[-2:], ["--idle-timeout", "0.25"])
            self.assertEqual(self._wait_dead(first), 0)  # died on its own: 0 MB while idle

            windows = backend.list_windows()  # transparently respawned
            self.assertEqual(windows[0]["window_id"], WID)
            self.assertIsNot(backend.proc, first)
            self.assertIsNone(backend.proc.poll())

            backend.capture(mode="ax")
            second = backend.proc
            self.assertEqual(self._wait_dead(second), 0)
            res = backend.click(element=0)  # an index from before the respawn: stale, never BrokenPipe
            self.assertEqual(res.code, "stale_element")
            self.assertIsNot(backend.proc, second)
            self.assertTrue(backend.capture(mode="ax").elements)

    def test_idle_timeout_env(self):
        for value, expected in (("", 60.0), ("0", 0.0), ("2.5", 2.5), ("junk", 60.0), ("-3", 0.0)):
            with mock.patch.dict(os.environ, {"KESSEL_IDLE_TIMEOUT": value}):
                self.assertEqual(adapter.idle_timeout(), expected, value)

    def test_resolve_point_coords(self):
        origin, size = (1690.0, 969.0), (420, 300)
        self.assertEqual(adapter.resolve_point_coords(100, 50, origin, size), (1790.0, 1019.0))  # image px
        self.assertEqual(adapter.resolve_point_coords(1800, 1000, origin, size), (3490.0, 1969.0))  # never guessed
        self.assertEqual(adapter.resolve_point_coords(100, 50, (0.0, 0.0), size), (100.0, 50.0))  # monitor at 0,0
        self.assertEqual(adapter.resolve_point_coords(100, 50, None, None), (100, 50))  # no capture yet
        # the Printables miss: DP-1 window at 1440,-111; x=1558 >= 1440 is still a pixel of the image
        self.assertEqual(adapter.resolve_point_coords(1558, 349, (1440.0, -111.0), (1920, 1056)), (2998.0, 238.0))

    def test_needs_visual_supplement(self):
        unlabeled = [{"label": ""} for _ in range(36)]
        self.assertTrue(adapter.needs_visual_supplement([]))
        self.assertTrue(adapter.needs_visual_supplement(unlabeled))  # OrcaSlicer: 36 unlabeled
        self.assertTrue(adapter.needs_visual_supplement(unlabeled + [{"label": "Slice"}] * 11))  # 23 %
        self.assertFalse(adapter.needs_visual_supplement(unlabeled + [{"label": "Slice"}] * 12))  # 25 %
        prusa = [{"label": "Plater"}, {"label": "Print Settings"}, {"label": "Slice now"}, {"label": ""}, {}]
        self.assertTrue(adapter.needs_visual_supplement(prusa, 1920, 1056))  # 60 % labeled, but a 2 Mpx window
        self.assertFalse(adapter.needs_visual_supplement(prusa))  # size unknown: label ratio only
        dialog = [{"label": "Cancel"}, {"label": "Save"}, {"label": "Don't save"}]
        self.assertFalse(adapter.needs_visual_supplement(dialog, 896, 326))  # 292,096 px < 400,000
        brave = [{"label": f"Tab {i}"} for i in range(31)]
        self.assertFalse(adapter.needs_visual_supplement(brave, 1920, 1056))  # rich: > 8 labeled controls
        self.assertFalse(adapter.needs_visual_supplement(prusa[:3] * 3, 1920, 1056))  # 9 labeled controls

    def test_prusaslicer_on_dp1_gets_png_and_relative_coords(self):
        prusa = [sys.executable, "-m", "kessel.cli.main", "serve-stdio", "--driver",
                 "tests.unit.stdio_mock:make_prusa_driver"]
        backend = self.started(command=prusa)
        cap = backend.capture()  # som: 5 controls, 3 labeled, 1920x1056
        self.assertEqual((cap.png_b64, cap.width, cap.height, len(cap.elements)), ("CCCC", 1920, 1056, 5))
        self.assertTrue(cap.note.startswith(adapter.HYBRID_NOTE))
        self.assertIn("(0..1920, 0..1056)", cap.note)
        self.assertEqual(cap.elements[1].bounds, (110, 40, 80, 24))  # inside the PNG, not global
        res = backend.click(x=1558, y=349, delivery_mode="foreground")  # pixel read off the PNG
        self.assertEqual(res.meta["data"], {"x": 2998.0, "y": 238.0})
        res = backend.click(element=1, button="right", delivery_mode="foreground")
        self.assertEqual(res.meta["data"], {"x": 1440 + 150.0, "y": -111 + 52.0})

    # -- T6c: click(element=field) -> type_text goes through fill ----------------

    def test_click_on_field_then_type_routes_to_fill(self):
        backend = self.started()
        backend.capture(mode="ax")
        self.assertTrue(backend.click(element=2).ok)  # "What's happening?" entry
        with mock.patch.object(backend, "_call", wraps=backend._call) as spy:
            typed = backend.type_text("hola", delivery_mode="foreground")
        self.assertTrue(typed.ok)
        self.assertEqual((typed.path, typed.meta["readback"]), ("paste", "hola"))
        (call,) = spy.call_args_list
        self.assertEqual((call.args[0], call.kwargs["index"], call.kwargs["text"]), ("fill", 2, "hola"))
        self.assertEqual(call.kwargs["token"], backend._elements[2].element_token)
        self.assertIsNone(backend._pending_fill)  # consumed on success
        with mock.patch.object(backend, "_call", wraps=backend._call) as spy:
            backend.type_text("más", delivery_mode="foreground")
        self.assertEqual(spy.call_args_list[-1].args[0], "type_text")  # back to plain typing

    def test_click_on_field_in_background_tries_editable_text_first(self):
        backend = self.started()
        backend.capture(mode="ax")
        backend.click(element=2)
        res = backend.type_text("hola")  # React field: EditableText refused
        self.assertEqual((res.code, res.escalation["recommended"]), ("background_unavailable", "foreground"))
        self.assertEqual(backend._pending_fill[0], 2)  # the foreground retry still targets the field
        self.assertEqual(backend.type_text("hola", delivery_mode="foreground").path, "paste")

    def test_click_on_field_without_focus_never_types_blind(self):
        unfocusable = [sys.executable, "-m", "kessel.cli.main", "serve-stdio", "--driver",
                       "tests.unit.stdio_mock:make_focus_loss_driver"]
        backend = self.started(command=unfocusable)
        backend.capture(mode="ax")
        backend.click(element=2)
        with mock.patch.object(backend, "_call", wraps=backend._call) as spy:
            res = backend.type_text("j", delivery_mode="foreground")  # "j" is a Gmail shortcut
            self.assertEqual((res.ok, res.code), (False, "focus_failed"))
            self.assertEqual(backend.type_text("j", delivery_mode="foreground").code, "focus_failed")  # kept
        self.assertEqual({c.args[0] for c in spy.call_args_list}, {"fill"})  # no type_text, no keys

    def test_other_inputs_clear_the_field_hand_off(self):
        backend = self.started()
        for clear in (lambda: backend.click(element=0), lambda: backend.click(x=5, y=5, delivery_mode="foreground"),
                      lambda: backend.capture(mode="ax")):
            backend.capture(mode="ax")
            backend.click(element=2)
            self.assertIsNotNone(backend._pending_fill)
            clear()
            self.assertIsNone(backend._pending_fill)
            with mock.patch.object(backend, "_call", wraps=backend._call) as spy:
                self.assertTrue(backend.type_text("hi", delivery_mode="foreground").ok)  # opaque app: raw typing
            self.assertEqual([c.args[0] for c in spy.call_args_list], ["focus_window", "type_text"])

    def test_hybrid_app_gets_png_and_elements(self):
        hybrid = [sys.executable, "-m", "kessel.cli.main", "serve-stdio", "--driver",
                  "tests.unit.stdio_mock:make_hybrid_driver"]
        backend = self.started(command=hybrid)
        cap = backend.capture()  # som
        self.assertEqual((cap.png_b64, cap.image_mime_type, cap.width, cap.height), ("BBBB", "image/png", 420, 300))
        self.assertEqual(len(cap.elements), 37)  # the AT-SPI controls are kept
        self.assertTrue(cap.note.startswith(adapter.HYBRID_NOTE))
        self.assertIn("Coordinates are image/window-relative logical pixels (0..420, 0..300).", cap.note)
        self.assertEqual((backend._last_capture_origin, backend._last_capture_size), ((1690.0, 969.0), (420, 300)))
        self.assertEqual(cap.elements[3].bounds, (10, 66, 60, 20))  # same space as the PNG
        self.assertEqual(cap.elements[36].bounds, (0, 0, 0, 0))  # no rect: geometry unknown
        self.assertTrue(backend.click(element=0).ok)  # indices still resolve against the inspect snapshot

        res = backend.click(x=100, y=50, delivery_mode="foreground")  # pixels of the PNG
        self.assertEqual(res.meta["data"], {"x": 1790.0, "y": 1019.0})
        res = backend.scroll(direction="down", x=10, y=20, delivery_mode="foreground")
        self.assertEqual(res.meta["data"], {"x": 1700.0, "y": 989.0})
        res = backend.click(element=3, button="right", delivery_mode="foreground")  # relative center + origin
        self.assertEqual(res.meta["data"], {"x": 1730.0, "y": 1045.0})

        self.assertIsNone(backend.capture(mode="ax").png_b64)  # ax never attaches a PNG...
        self.assertEqual(backend._last_capture_origin, (1690.0, 969.0))  # ...but stays window-relative

    def test_labeled_app_gets_no_png(self):
        backend = self.started()
        cap = backend.capture()  # Brave: every control labeled
        self.assertEqual((cap.png_b64, len(cap.elements)), (None, 3))
        self.assertNotIn("hybrid_ui", cap.note)
        res = backend.click(x=10, y=20, delivery_mode="foreground")  # no PNG: still window-relative
        self.assertEqual(res.meta["data"], {"x": 110.0, "y": 220.0})

    def test_stop_terminates_a_child_that_ignores_shutdown(self):
        stubborn = [sys.executable, "-c", (
            "import json, sys, time\n"
            "line = sys.stdin.readline()\n"
            "print(json.dumps({'id': json.loads(line)['id'], 'ok': True, 'result': {}}), flush=True)\n"
            "time.sleep(60)\n")]
        backend = self.backend(command=stubborn)
        backend.start()
        proc = backend.proc
        backend.stop()
        self.assertIsNotNone(proc.poll())

    def test_start_failure_is_reported_and_reaped(self):
        backend = self.backend(command=[sys.executable, "-c", "import sys; sys.exit('boom')"])
        with self.assertRaisesRegex(RuntimeError, "did not start"):
            backend.start()
        self.assertIsNone(backend.proc)

    # -- discovery of the kessel executable ---------------------------------

    def test_command_discovery_and_availability(self):
        self.assertEqual(adapter.REPO_ROOT, REPO)
        clean = {"KESSEL_PYTHON": "", "KESSEL_BIN": ""}
        with mock.patch.dict(os.environ, {**clean, "KESSEL_PYTHON": "/opt/py"}):
            self.assertEqual(adapter.kessel_command(), ["/opt/py", "-m", "kessel.cli.main", "serve-stdio"])
        with mock.patch.dict(os.environ, {**clean, "KESSEL_BIN": "/opt/kessel"}):
            self.assertEqual(adapter.kessel_command(), ["/opt/kessel", "serve-stdio"])
        with mock.patch.dict(os.environ, clean), mock.patch.object(adapter.os, "access", return_value=True):
            self.assertEqual(adapter.kessel_command()[0], adapter.SYSTEM_PYTHON)
        with mock.patch.dict(os.environ, clean), mock.patch.object(adapter.os, "access", return_value=False), \
                mock.patch.object(adapter.shutil, "which", return_value=None):
            self.assertIsNone(adapter.kessel_command())
        self.assertTrue(adapter._child_env()["PYTHONPATH"].startswith(str(REPO)))

        provider = adapter.KesselProvider()
        session = {"HYPRLAND_INSTANCE_SIGNATURE": "abc", "WAYLAND_DISPLAY": "", "DISPLAY": "",
                   "KESSEL_PYTHON": sys.executable}
        with mock.patch.dict(os.environ, session):
            self.assertEqual(provider.is_available(), sys.platform == "linux")
        with mock.patch.dict(os.environ, {**session, "HYPRLAND_INSTANCE_SIGNATURE": ""}):
            self.assertFalse(provider.is_available())
        with mock.patch.dict(os.environ, {**session, "KESSEL_PYTHON": "", "KESSEL_BIN": ""}), \
                mock.patch.object(adapter.os, "access", return_value=False), \
                mock.patch.object(adapter.shutil, "which", return_value=None):
            self.assertFalse(provider.is_available())  # no kessel executable

    # -- T9: Bot Desktop (Hermes Bot Screen) and any Linux desktop ---------------

    OMARCHY = {"HYPRLAND_INSTANCE_SIGNATURE": "sig", "WAYLAND_DISPLAY": "wayland-1", "DISPLAY": ":0",
               "XDG_SESSION_TYPE": "wayland", "XDG_CURRENT_DESKTOP": "Hyprland", "XAUTHORITY": "/home/u/.Xauthority",
               "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus", "PYTHONHOME": "/hermes/venv"}

    def test_child_env_targets_the_bot_screen_while_it_runs(self):
        from kessel.drivers import detect_driver_name
        self.bot_desktop(running=True)
        env = adapter._child_env(dict(self.OMARCHY))
        self.assertEqual((env["DISPLAY"], env["XAUTHORITY"], env["DBUS_SESSION_BUS_ADDRESS"], env["XDG_SESSION_TYPE"]),
                         (":20", "/hermes/bot-desktop/Xauthority", "unix:path=/tmp/dbus-bot", "x11"))
        self.assertNotIn("WAYLAND_DISPLAY", env)
        self.assertNotIn("HYPRLAND_INSTANCE_SIGNATURE", env)  # never Hyprland while driving :20
        self.assertNotIn("PYTHONHOME", env)
        self.assertTrue(env["PYTHONPATH"].startswith(str(REPO)))
        self.assertEqual(detect_driver_name(env), "x11_atspi")

    def test_child_env_keeps_the_omarchy_host_when_the_bot_screen_is_down(self):
        from kessel.drivers import detect_driver_name
        for runtime in (lambda: self.bot_desktop(running=False), lambda: None):  # stopped, or no hermes-agent
            adapter._bot_desktop.return_value = None
            runtime()
            env = adapter._child_env(dict(self.OMARCHY))
            self.assertEqual((env["HYPRLAND_INSTANCE_SIGNATURE"], env["WAYLAND_DISPLAY"], env["DISPLAY"]),
                             ("sig", "wayland-1", ":0"))
            self.assertEqual(detect_driver_name(env), "hyprland_atspi")

    def test_bot_only_never_falls_back_to_the_host(self):
        self.hermes_config.return_value = {"mcp_servers": {"kessel": {"env": {"KESSEL_DISPLAY_TARGET": "bot"}}}}
        broken = types.SimpleNamespace(desktop_env=mock.Mock(side_effect=RuntimeError), missing_binaries=lambda: [])
        for runtime in (lambda: self.bot_desktop(running=False), lambda: None, lambda: broken):
            adapter._bot_desktop.return_value = runtime()
            with self.assertRaisesRegex(RuntimeError, "Bot Screen is off"):
                adapter._child_env(dict(self.OMARCHY))
        with mock.patch.dict(os.environ, {"KESSEL_PYTHON": sys.executable, "DISPLAY": ":0"}), \
                mock.patch.object(adapter.subprocess, "Popen") as popen, \
                contextlib.redirect_stdout(io.StringIO()) as out:
            with self.assertRaisesRegex(RuntimeError, "Bot Screen is off"):
                self.backend().start()
            self.assertEqual(adapter.KesselProvider().doctor(), 1)
            adapter._bot_desktop.return_value = None
            self.assertFalse(adapter.KesselProvider().is_available())  # a host DISPLAY does not count
        popen.assert_not_called()
        self.assertIn("Bot Screen is off", out.getvalue())
        self.bot_desktop(running=True)
        self.assertEqual(adapter._child_env(dict(self.OMARCHY))["DISPLAY"], ":20")

    def test_child_env_survives_a_broken_runtime(self):
        broken = types.SimpleNamespace(desktop_env=mock.Mock(side_effect=RuntimeError("no HERMES_HOME")),
                                       is_running=mock.Mock(side_effect=OSError), missing_binaries=lambda: [])
        adapter._bot_desktop.return_value = broken
        self.assertEqual(adapter._child_env(dict(self.OMARCHY))["HYPRLAND_INSTANCE_SIGNATURE"], "sig")
        with mock.patch.dict(os.environ, {"DISPLAY": "", "WAYLAND_DISPLAY": "", "HYPRLAND_INSTANCE_SIGNATURE": "",
                                          "KESSEL_PYTHON": sys.executable}):
            self.assertFalse(adapter.KesselProvider().is_available())

    def test_bot_desktop_import_degrades_safely(self):
        with mock.patch.object(adapter.importlib, "import_module", side_effect=ImportError("No module named 'bots'")), \
                mock.patch.object(adapter, "_bot_desktop", new=self.real_bot_desktop):
            self.assertIsNone(adapter._bot_desktop())
            self.assertEqual(adapter._apply_bot_desktop_env({"DISPLAY": ":0"}), {"DISPLAY": ":0"})
            self.assertFalse(adapter._bot_desktop_available())
            self.assertTrue(adapter._child_env({"DISPLAY": ":0"})["PYTHONPATH"].startswith(str(REPO)))

    def test_provider_available_on_any_linux_desktop(self):
        if sys.platform != "linux":
            self.skipTest("Linux only")
        provider = adapter.KesselProvider()
        none = {"DISPLAY": "", "WAYLAND_DISPLAY": "", "HYPRLAND_INSTANCE_SIGNATURE": "", "KESSEL_PYTHON": sys.executable}
        for session in ({"DISPLAY": ":0"}, {"WAYLAND_DISPLAY": "wayland-0"}, {"HYPRLAND_INSTANCE_SIGNATURE": "sig"}):
            with mock.patch.dict(os.environ, {**none, **session}):
                self.assertTrue(provider.is_available(), session)
        with mock.patch.dict(os.environ, none), mock.patch.object(adapter.subprocess, "Popen") as popen, \
                mock.patch.object(adapter.subprocess, "run") as run:
            self.assertFalse(provider.is_available())  # headless, no Bot Desktop
            self.bot_desktop(running=True)
            self.assertTrue(provider.is_available())  # headless gateway, Bot Screen up
            self.bot_desktop(running=False, installed=True)
            self.assertTrue(provider.is_available())  # installed: Hermes starts it on first use
            self.bot_desktop(running=False, installed=False)
            self.assertFalse(provider.is_available())
        popen.assert_not_called()
        run.assert_not_called()

    def test_doctor_diagnoses_the_bot_screen(self):
        self.bot_desktop(running=True)
        done = subprocess.CompletedProcess([], 0, "", "")
        with mock.patch.dict(os.environ, {"KESSEL_PYTHON": "/opt/py", **self.OMARCHY}), \
                mock.patch.object(adapter.subprocess, "run", return_value=done) as run, \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(adapter.KesselProvider().doctor(), 0)
        env = run.call_args.kwargs["env"]
        self.assertEqual((env["DISPLAY"], env.get("HYPRLAND_INSTANCE_SIGNATURE")), (":20", None))

    def _fake_calls(self, backend, snap):
        def call(method, _timeout=None, **params):
            if method in ("inspect", "capture_visual"):
                return snap
            return {"ok": True, "message": "", "data": {"x": params.get("x"), "y": params.get("y")}}
        return mock.patch.object(backend, "_call", side_effect=call)

    def test_empty_bot_screen_click_and_scroll_by_coordinates(self):
        backend = self.backend()
        empty = {"window": None, "elements": [], "width": 1440, "height": 900, "image_b64": "DDDD",
                 "image_mime": "image/png", "note": "no window: whole screen; origin=0,0"}
        for mode in ("som", "vision"):
            with self._fake_calls(backend, empty) as spy:
                cap = backend.capture(mode=mode)
                self.assertEqual((cap.width, cap.height, cap.png_b64, cap.elements), (1440, 900, "DDDD", []))
                self.assertEqual((backend._last_capture_origin, backend._last_capture_size), ((0.0, 0.0), (1440, 900)))
                self.assertEqual(backend.input_target(), {"app": None, "pid": None, "window_id": None})
                self.assertTrue(backend.click(x=720, y=875, delivery_mode="foreground").ok)  # the dock
                spy.assert_called_with("click_xy", delivery_mode="foreground", x=720.0, y=875.0, button="left",
                                       click_count=1)
                self.assertTrue(backend.scroll(direction="down", x=720, y=450, delivery_mode="foreground").ok)
                spy.assert_called_with("scroll", delivery_mode="foreground", direction="down", amount=3,
                                       x=720.0, y=450.0)

    def test_failed_grab_leaves_no_phantom_origin(self):
        backend = self.backend()
        with self._fake_calls(backend, {"window": None, "elements": [], "width": 1440, "height": 900,
                                        "note": "capture_failed; origin=0,0"}):
            cap = backend.capture(mode="som")
        self.assertEqual((cap.png_b64, cap.elements), (None, []))
        self.assertEqual((backend._last_capture_origin, backend._last_capture_size), (None, None))
        self.assertNotIn("Coordinates are", cap.note)

    def test_a_vision_capture_does_not_say_the_window_has_no_controls(self):
        backend = self.backend()
        shot = {"window": {"id": "0x1", "pid": 9, "app": "designer", "title": "Designer",
                           "rect": {"w": 720, "h": 786, "global_rect": [0.0, 0.0, 720.0, 786.0]}},
                "elements": [], "width": 720, "height": 786, "image_b64": "EEEE", "note": "origin=0,0"}
        with self._fake_calls(backend, shot):
            self.assertNotIn("No accessible controls", backend.capture(mode="vision").note)

    def test_opaque_capture_hides_origin_adds_foreground_hint_and_blocks_oob_clicks(self):
        backend = self.backend()
        opaque = {
            "window": {"id": "0x1", "pid": 99, "app": "com.t3tools.T3Code", "title": "T3 Code",
                       "rect": {"w": 720, "h": 786, "global_rect": [2410.0, 969.0, 720.0, 786.0]}},
            "elements": [], "width": 720, "height": 786, "image_b64": "EEEE", "image_mime": "image/png",
            "note": ("The app did not expose accessible controls; a visual capture was used instead. "
                     "origin=2410,969; size=720x786; 1 PNG px = 1 logical px; global = origin + pixel"),
        }
        with self._fake_calls(backend, opaque) as spy:
            cap = backend.capture(mode="som")
            self.assertEqual((backend._last_capture_origin, backend._last_capture_size), ((2410.0, 969.0), (720, 786)))
            self.assertNotIn("origin=2410", cap.note)
            self.assertNotIn("global = origin", cap.note)
            self.assertIn("(0..720, 0..786)", cap.note)
            self.assertIn("delivery_mode='foreground'", cap.note)

            # Double-offset coordinates (like 2850, 1339) must be refused before calling click_xy
            oob = backend.click(x=2850, y=1339, delivery_mode="foreground")
            self.assertFalse(oob.ok)
            self.assertEqual(oob.code, "out_of_bounds")
            oob_scroll = backend.scroll(direction="down", x=800, y=100, delivery_mode="foreground")
            self.assertFalse(oob_scroll.ok)
            self.assertEqual(oob_scroll.code, "out_of_bounds")
            self.assertEqual([c.args[0] for c in spy.call_args_list], ["inspect"])

            # Valid image-relative coordinates translate cleanly
            ok = backend.click(x=440, y=370, delivery_mode="foreground")
            self.assertTrue(ok.ok)
            self.assertEqual(ok.meta["data"], {"x": 2850.0, "y": 1339.0})

    def test_server_info_exposes_the_driver(self):
        backend = self.backend()
        self.assertIsNone(backend.driver)
        backend.start()
        self.assertLessEqual({"version", "driver", "risk_mode"}, set(backend.server_info))
        self.assertEqual(backend.driver, "mock")

    def test_doctor_runs_kessel_doctor(self):
        provider = adapter.KesselProvider()
        done = subprocess.CompletedProcess([], 1, "doctor report\n", "")
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"KESSEL_PYTHON": "/opt/py"}), \
                mock.patch.object(adapter.subprocess, "run", return_value=done) as run, \
                contextlib.redirect_stdout(out):
            self.assertEqual(provider.doctor(), 1)
        self.assertEqual(run.call_args.args[0], ["/opt/py", "-m", "kessel.cli.main", "doctor"])
        self.assertEqual(out.getvalue(), "doctor report\n")


if __name__ == "__main__":
    unittest.main()
