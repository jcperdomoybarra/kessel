"""Unit tests for the disposable headless Hyprland harness (mocked, no display needed)."""

from __future__ import annotations

import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests.e2e import headless_hyprland as hh
from tests.e2e.headless_hyprland import (
    HeadlessHyprland,
    HeadlessHyprlandError,
    build_isolated_env,
    discover_instance,
    render_config,
)


def completed(returncode: int = 0, stdout: str = "", stderr: str = "") -> SimpleNamespace:
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class FakeProcess:
    def __init__(self, pid: int = 4242, returncode: int | None = None) -> None:
        self.pid = pid
        self.returncode = returncode
        self.wait_calls: list[float | None] = []

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        self.wait_calls.append(timeout)
        if self.returncode is None:
            self.returncode = -15
        return self.returncode

    def send_signal(self, sig: int) -> None:  # pragma: no cover - fallback only
        self.returncode = -sig


class StubbornProcess(FakeProcess):
    def wait(self, timeout: float | None = None) -> int:
        self.wait_calls.append(timeout)
        raise subprocess.TimeoutExpired(self.pid, timeout or 0)


def populate_instance(runtime_dir: Path, signature: str = "sig-test") -> None:
    inst = runtime_dir / "hypr" / signature
    inst.mkdir(parents=True, exist_ok=True)
    (inst / ".socket.sock").write_text("", encoding="utf-8")
    (runtime_dir / "wayland-1").write_text("", encoding="utf-8")


class ConfigTests(unittest.TestCase):
    def test_default_config_is_minimal_lua_with_headless_monitor(self):
        cfg = render_config()
        self.assertIn("hl.config({", cfg)
        self.assertIn("hl.monitor({", cfg)
        self.assertIn('output = "HEADLESS-1"', cfg)
        self.assertIn('mode = "1280x720@60"', cfg)
        self.assertIn('position = "0x0"', cfg)
        self.assertIn("debug = { enable_stdout_logs = true }", cfg)
        self.assertIn("no_hardware_cursors = true", cfg)
        self.assertIn("animations = { enabled = false }", cfg)
        self.assertNotIn("exec", cfg)
        self.assertNotIn("autostart", cfg)

    def test_custom_geometry_and_monitor(self):
        cfg = render_config(width=1920, height=1080, refresh=59.94, monitor="HEADLESS-2")
        self.assertIn('output = "HEADLESS-2"', cfg)
        self.assertIn('mode = "1920x1080@59.94"', cfg)
        self.assertIn('position = "0x0"', cfg)

    def test_invalid_config_arguments_rejected(self):
        with self.assertRaises(ValueError):
            render_config(width=0)
        with self.assertRaises(ValueError):
            render_config(height=-1)
        with self.assertRaises(ValueError):
            render_config(refresh=0)
        with self.assertRaises(ValueError):
            render_config(monitor="bad\nname")
        with self.assertRaises(ValueError):
            render_config(monitor="bad\"name")


class EnvTests(unittest.TestCase):
    @unittest.skipIf(sys.platform == "win32", "Linux-only: headless Hyprland harness POSIX env")
    def test_isolated_env_strips_live_session_and_keeps_path(self):
        runtime = Path("/tmp/khl-test-runtime")
        base = {
            "PATH": "/usr/bin:/bin",
            "HOME": "/home/tester",
            "WAYLAND_DISPLAY": "wayland-1",
            "WAYLAND_SOCKET": "7",
            "HYPRLAND_INSTANCE_SIGNATURE": "live-signature",
            "HYPRLAND_CONFIG": "/home/tester/.config/hypr/hyprland.lua",
            "HYPRLAND_CMD": "Hyprland --watchdog-fd 4",
            "DISPLAY": ":0",
            "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus",
            "XDG_RUNTIME_DIR": "/run/user/1000",
        }
        original = dict(base)
        env = build_isolated_env(runtime, base)

        self.assertEqual(base, original)  # never mutates the caller's mapping
        self.assertEqual(env["PATH"], "/usr/bin:/bin")
        self.assertEqual(env["HOME"], "/home/tester")
        for name in (
            "WAYLAND_DISPLAY",
            "WAYLAND_SOCKET",
            "HYPRLAND_INSTANCE_SIGNATURE",
            "HYPRLAND_CONFIG",
            "HYPRLAND_CMD",
            "DISPLAY",
            "DBUS_SESSION_BUS_ADDRESS",
        ):
            self.assertNotIn(name, env)
        resolved = str(runtime.resolve())
        self.assertEqual(env["XDG_RUNTIME_DIR"], resolved)
        self.assertEqual(env["XDG_CACHE_HOME"], f"{resolved}/cache")
        self.assertEqual(env["XDG_CONFIG_HOME"], f"{resolved}/config")
        self.assertEqual(env["XDG_STATE_HOME"], f"{resolved}/state")
        self.assertEqual(env["AQ_BACKENDS"], "headless")
        self.assertEqual(env["WLR_BACKENDS"], "headless")
        self.assertEqual(env["HYPRLAND_NO_CRASHREPORTER"], "1")
        self.assertEqual(env["HYPRLAND_NO_SD_VARS"], "1")
        self.assertEqual(env["XDG_SESSION_TYPE"], "wayland")
        self.assertNotEqual(env["XDG_RUNTIME_DIR"], "/run/user/1000")

    def test_isolated_env_does_not_mutate_os_environ(self):
        with mock.patch.dict(os.environ, {"WAYLAND_DISPLAY": "wayland-9", "DISPLAY": ":1"}, clear=False):
            before = dict(os.environ)
            env = build_isolated_env("/tmp/khl-env-check")
            self.assertEqual(dict(os.environ), before)
            self.assertNotIn("WAYLAND_DISPLAY", env)
            self.assertNotIn("DISPLAY", env)


class DiscoveryTests(unittest.TestCase):
    def test_discover_instance_returns_none_until_socket_exists(self):
        with tempfile.TemporaryDirectory() as td:
            runtime = Path(td)
            self.assertIsNone(discover_instance(runtime))
            (runtime / "hypr" / "sig-empty").mkdir(parents=True)
            self.assertIsNone(discover_instance(runtime))

            populate_instance(runtime, "sig-ready")
            self.assertEqual(discover_instance(runtime), ("sig-ready", "wayland-1"))

    def test_discover_instance_prefers_newest_socket_and_finds_wayland_socket(self):
        with tempfile.TemporaryDirectory() as td:
            runtime = Path(td)
            populate_instance(runtime, "sig-old")
            old = runtime / "hypr" / "sig-old" / ".socket.sock"
            os.utime(old, (100, 100))
            populate_instance(runtime, "sig-new")
            (runtime / "wayland-1").unlink()
            (runtime / "wayland-2").write_text("", encoding="utf-8")
            self.assertEqual(discover_instance(runtime), ("sig-new", "wayland-2"))


@unittest.skipIf(sys.platform == "win32", "Linux-only: headless Hyprland process-group lifecycle")
class LifecycleTests(unittest.TestCase):
    def _run_start(self, *, runtime_dir=None, popen=None, run=None, clock=None, **kwargs):
        return HeadlessHyprland(
            runtime_dir=runtime_dir,
            popen=popen,
            run=run,
            clock=clock or FakeClock(),
            sleep=(clock.sleep if clock is not None else FakeClock().sleep),
            start_timeout=kwargs.pop("start_timeout", 2.0),
            stop_timeout=kwargs.pop("stop_timeout", 1.0),
            **kwargs,
        )

    def test_start_waits_for_socket_and_hyprctl_then_stops_cleanly(self):
        fake_clock = FakeClock()
        seen: dict[str, object] = {}
        calls: list[list[str]] = []

        def fake_popen(cmd, **kw):
            env = kw["env"]
            runtime = Path(env["XDG_RUNTIME_DIR"])
            seen["runtime"] = runtime
            seen["cmd"] = cmd
            seen["env"] = env
            self.assertEqual(kw["start_new_session"], True)
            self.assertEqual(kw["stderr"], subprocess.STDOUT)
            populate_instance(runtime, "sig-abc")
            return FakeProcess(pid=5555)

        responses = [completed(1, stderr="not ready"), completed(1, stderr="still not ready"), completed(0, stdout="hyprctl 0.57.2\n")]

        def fake_run(cmd, **kw):
            calls.append(cmd)
            self.assertEqual(Path(kw["env"]["XDG_RUNTIME_DIR"]), seen["runtime"])
            return responses.pop(0)

        with mock.patch.object(hh.os, "killpg") as killpg:
            harness = self._run_start(runtime_dir=None, popen=fake_popen, run=fake_run, clock=fake_clock, poll_interval=0.05)
            with harness as running:
                self.assertTrue(running.ready)
                self.assertEqual(running.env["HYPRLAND_INSTANCE_SIGNATURE"], "sig-abc")
                self.assertEqual(running.env["WAYLAND_DISPLAY"], "wayland-1")
                self.assertEqual(running.env["XDG_RUNTIME_DIR"], str(seen["runtime"]))
                self.assertEqual(running.instance_signature, "sig-abc")
                self.assertEqual(running.wayland_display, "wayland-1")
                # 2 failed probes + 1 successful probe.
                self.assertEqual(len(calls), 3)
                self.assertEqual(fake_clock.sleeps, [0.05, 0.05])
                self.assertEqual(seen["cmd"], ["Hyprland", "-c", str(seen["runtime"] / "kessel-hyprland.lua")])
                self.assertTrue((seen["runtime"] / "kessel-hyprland.lua").exists())

            runtime = seen["runtime"]
            self.assertFalse(runtime.exists())  # owned temp runtime dir removed
            killpg.assert_called_once_with(5555, signal.SIGTERM)
            self.assertIsNone(harness.process)
            self.assertFalse(harness.ready)
            # Idempotent second stop does not signal again.
            harness.stop()
            killpg.assert_called_once()

    def test_hyprctl_runs_with_isolated_env_and_reports_errors(self):
        runtime_dir = None
        results = [
            completed(0, stdout="ready\n"),  # startup readiness probe
            completed(0, stdout="Version: 0.57.2\n"),
            completed(0, stdout="[{\"name\": \"HEADLESS-1\"}]"),
            completed(1, stderr="no such instance"),
        ]

        def fake_popen(cmd, **kw):
            nonlocal runtime_dir
            runtime_dir = Path(kw["env"]["XDG_RUNTIME_DIR"])
            populate_instance(runtime_dir)
            return FakeProcess(pid=6666)

        def fake_run(cmd, **kw):
            return results.pop(0)

        with mock.patch.object(hh.os, "killpg"), mock.patch.object(hh.os, "chmod"):
            with self._run_start(popen=fake_popen, run=fake_run) as harness:
                self.assertIn("0.57.2", harness.hyprctl("version"))
                self.assertIn("HEADLESS-1", harness.hyprctl("monitors", "-j"))
                with self.assertRaises(HeadlessHyprlandError) as ctx:
                    harness.hyprctl("dispatch", "kill")
                self.assertIn("no such instance", str(ctx.exception))
            self.assertFalse(runtime_dir.exists())

    def test_hyprctl_before_start_raises(self):
        harness = self._run_start()
        with self.assertRaises(HeadlessHyprlandError):
            harness.hyprctl("version")

    def test_start_failure_when_process_exits_early_includes_log_tail_and_cleans_up(self):
        seen: dict[str, object] = {}

        def fake_popen(cmd, **kw):
            runtime = Path(kw["env"]["XDG_RUNTIME_DIR"])
            seen["runtime"] = runtime
            kw["stdout"].write(b"fatal: no allocator available\n")
            kw["stdout"].flush()
            return FakeProcess(pid=7777, returncode=1)

        with mock.patch.object(hh.os, "killpg") as killpg:
            harness = self._run_start(popen=fake_popen, run=mock.Mock())
            with self.assertRaises(HeadlessHyprlandError) as ctx:
                harness.start()
            message = str(ctx.exception)
            self.assertIn("exited with code 1", message)
            self.assertIn("no allocator available", message)
            killpg.assert_not_called()  # already dead; no signal sent
            self.assertIsNone(harness.process)
            self.assertFalse(seen["runtime"].exists())

    def test_start_timeout_raises_and_terminates_spawned_group(self):
        fake_clock = FakeClock()

        def fake_popen(cmd, **kw):
            fake_clock.now = 0.0
            return FakeProcess(pid=8888)

        with mock.patch.object(hh.os, "killpg") as killpg:
            harness = self._run_start(
                popen=fake_popen,
                run=mock.Mock(return_value=completed(0)),
                clock=fake_clock,
                start_timeout=0.2,
                poll_interval=0.05,
            )
            with self.assertRaises(HeadlessHyprlandError) as ctx:
                harness.start()
            self.assertIn("timed out", str(ctx.exception))
            killpg.assert_called_with(8888, signal.SIGTERM)
            self.assertFalse(harness.ready)
            self.assertIsNone(harness.process)

    def test_body_exception_still_cleans_up(self):
        seen: dict[str, object] = {}

        def fake_popen(cmd, **kw):
            runtime = Path(kw["env"]["XDG_RUNTIME_DIR"])
            seen["runtime"] = runtime
            populate_instance(runtime)
            return FakeProcess(pid=9999)

        def fake_run(cmd, **kw):
            return completed(0, stdout="ok\n")

        with mock.patch.object(hh.os, "killpg") as killpg:
            harness = self._run_start(popen=fake_popen, run=fake_run)
            with self.assertRaises(ValueError):
                with harness:
                    raise ValueError("test body failed")
            killpg.assert_called_once_with(9999, signal.SIGTERM)
            self.assertFalse(seen["runtime"].exists())
            self.assertIsNone(harness.process)

    def test_stop_escalates_to_sigkill_when_process_ignores_sigterm(self):
        with tempfile.TemporaryDirectory() as td:
            runtime = Path(td) / "run"
            runtime.mkdir(mode=0o700)
            harness = self._run_start(
                runtime_dir=runtime,
                popen=mock.Mock(),
                run=mock.Mock(),
                stop_timeout=0.1,
            )
            harness.runtime_dir = runtime
            harness._owns_runtime_dir = False
            harness.process = StubbornProcess(pid=1234)
            with mock.patch.object(hh.os, "killpg") as killpg:
                harness.stop()
            self.assertEqual(
                killpg.call_args_list,
                [mock.call(1234, signal.SIGTERM), mock.call(1234, signal.SIGKILL)],
            )
            self.assertIsNone(harness.process)

    def test_stop_does_not_signal_already_exited_process(self):
        harness = self._run_start()
        harness.process = FakeProcess(pid=2222, returncode=0)
        with mock.patch.object(hh.os, "killpg") as killpg:
            harness.stop()
        killpg.assert_not_called()
        self.assertIsNone(harness.process)

    def test_user_supplied_runtime_dir_is_preserved_but_harness_files_are_removed(self):
        with tempfile.TemporaryDirectory() as td:
            runtime = Path(td) / "run"
            runtime.mkdir(mode=0o700)

            def fake_popen(cmd, **kw):
                populate_instance(runtime)
                return FakeProcess(pid=3333)

            def fake_run(cmd, **kw):
                return completed(0, stdout="ok\n")

            harness = self._run_start(runtime_dir=runtime, popen=fake_popen, run=fake_run)
            with mock.patch.object(hh.os, "killpg") as killpg:
                with harness:
                    config_text = (runtime / "kessel-hyprland.lua").read_text(encoding="utf-8")
                    self.assertIn("output = \"HEADLESS-1\"", config_text)
                    log_path = runtime / "hyprland-stdout.log"
                    self.assertTrue(log_path.exists())
                killpg.assert_called_once_with(3333, signal.SIGTERM)
            self.assertTrue(runtime.exists())
            self.assertFalse((runtime / "kessel-hyprland.lua").exists())
            self.assertFalse((runtime / "hyprland-stdout.log").exists())


class CliTests(unittest.TestCase):
    def test_main_without_smoke_prints_help(self):
        out = io.StringIO()
        with redirect_stdout(out):
            rc = hh.main([])
        self.assertEqual(rc, 0)
        self.assertIn("--smoke", out.getvalue())

    def test_main_smoke_prints_json_and_exit_code(self):
        with mock.patch.object(hh, "smoke", return_value={"ok": True, "monitors": []}) as smoke:
            out = io.StringIO()
            with redirect_stdout(out):
                rc = hh.main(["--smoke", "--timeout", "3"])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out.getvalue())["ok"], True)
            smoke.assert_called_once_with(timeout=3.0)

        with mock.patch.object(hh, "smoke", return_value={"ok": False, "error": "boom"}):
            out = io.StringIO()
            with redirect_stdout(out):
                rc = hh.main(["--smoke"])
            self.assertEqual(rc, 1)
            self.assertEqual(json.loads(out.getvalue())["error"], "boom")

    def test_smoke_helper_success_and_failure(self):
        class FakeHarness:
            def __init__(self, start_timeout=15.0):
                self.start_timeout = start_timeout
                self.env = {}
                self.runtime_dir = None
                self.process = None
                self.started = False

            def __enter__(self):
                self.started = True
                self.env = {
                    "XDG_RUNTIME_DIR": "/tmp/khl-fake",
                    "HYPRLAND_INSTANCE_SIGNATURE": "sig",
                    "WAYLAND_DISPLAY": "wayland-1",
                }
                return self

            def __exit__(self, *exc):
                self.process = None
                return False

            def hyprctl(self, *args):
                if args == ("version",):
                    return "Hyprland 0.57.2\nBuild info\n"
                return '[{"name": "HEADLESS-1", "width": 1280, "height": 720}]'

            def stop(self):
                self.process = None

        with mock.patch.object(hh, "HeadlessHyprland", FakeHarness):
            result = hh.smoke(timeout=2.0)
        self.assertTrue(result["ok"])
        self.assertEqual(result["version"], "Hyprland 0.57.2")
        self.assertEqual(result["monitors"][0]["name"], "HEADLESS-1")
        self.assertEqual(result["env"]["WAYLAND_DISPLAY"], "wayland-1")
        self.assertEqual(result["steps"], ["started", "hyprctl-version", "hyprctl-monitors"])
        self.assertIn("cleanup", result)

        class FailingHarness(FakeHarness):
            def __enter__(self):
                raise HeadlessHyprlandError("backend unavailable")

        with mock.patch.object(hh, "HeadlessHyprland", FailingHarness):
            failed = hh.smoke(timeout=2.0)
        self.assertFalse(failed["ok"])
        self.assertIn("backend unavailable", failed["error"])
        self.assertIn("cleanup", failed)


if __name__ == "__main__":
    unittest.main()
