"""Task 39: launch never takes a password prompt (or a fuzzy .desktop match) for the app that was asked for."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from kessel.adapters.mcp import McpServer
from kessel.adapters.mcp.launch import is_secret_prompt, resolve_launch_command
from kessel.adapters.mcp.runner import MtpRunner
from kessel.core.engine import KesselEngine
from kessel.core.types import ActionResult, Rect, Window
from tests.unit.test_mcp_opaque_and_launch import _call_tool
from tests.unit.test_mtp_runner import FakeEngram, FakePerception, OpaqueAppDriver

RECT = Rect(0, 0, 800, 600, global_rect=(0.0, 0.0, 800.0, 600.0))


def _win(wid: str, app: str, title: str = "", pid: int = 100) -> Window:
    return Window(wid, pid, app, title, workspace="1", focused=True, rect=RECT)


PROMPT = _win("0xprompt", "Gcr-prompter", pid=177)
# Another process and another class than the one asked for, as a flatpak/snap/wrapper window can be.
APP = _win("0xapp", "org.example.Real", "Real", pid=900)


class _Desktop:
    """A screen where windows appear after a number of polls of the window list."""

    def __init__(self, arrivals: dict[int, Window]) -> None:
        self.arrivals, self.polls, self.now, self.spawned = arrivals, 0, 0.0, False
        self.driver = OpaqueAppDriver(open_window=False)
        self.driver.windows.clear()
        self.typed: list[str] = []
        listing, typing = self.driver.list_windows, self.driver.type_text

        def list_windows():
            if self.spawned:
                if win := self.arrivals.get(self.polls):
                    self.driver.windows.append(win)
                self.polls += 1
            return listing()

        def type_text(text, *, delivery_mode="background"):
            self.typed.append(text)
            return typing(text, delivery_mode=delivery_mode)

        self.driver.list_windows, self.driver.type_text = list_windows, type_text

    def kwargs(self) -> dict:
        def spawn(argv, *, extra_env=None):
            self.spawned = True
            return 45

        def sleep(seconds):
            self.now += seconds

        return {"resolve_launch": lambda q: ([q], {}, f"bin:{q}"), "spawn_fn": spawn, "sleep_fn": sleep,
                "clock_fn": lambda: self.now}


class RunnerForeignPromptTest(unittest.TestCase):
    def _run(self, desktop, steps, **kw):
        self.engram = FakeEngram()
        self.booted: list[str] = []
        self.engram.record_boot_ms = lambda app, ms: self.booted.append(app)
        runner = MtpRunner(KesselEngine(desktop.driver), perception=FakePerception(), engram=self.engram,
                           **desktop.kwargs())
        return runner.run(steps, **kw)

    def test_prompt_that_shows_first_is_not_taken_as_the_app(self):
        desktop = _Desktop({0: PROMPT, 3: APP})
        out = self._run(desktop, [{"op": "launch", "app": "opencode"}])
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["window"]["id"], "0xapp")
        self.assertEqual(self.booted, ["org.example.Real"])
        message = out["steps"][0]["message"]
        self.assertIn("password prompt", message)
        self.assertIn("0xprompt", message)

    def test_only_a_prompt_fails_clearly_and_stores_nothing(self):
        desktop = _Desktop({0: PROMPT})
        out = self._run(desktop, [{"op": "launch", "app": "opencode", "wait_seconds": 4},
                                  {"op": "type", "text": "secret"}], stop_on_error=False)
        self.assertEqual(out["error_code"], "password_prompt_open", out)
        message = out["steps"][0]["message"]
        self.assertIn("Gcr-prompter", message)
        self.assertIn("0xprompt", message)
        self.assertIsNone(out["window"])
        self.assertEqual(self.booted, [])
        self.assertEqual(desktop.typed, [])  # the batch stops: the focused window is the password field
        self.assertEqual(len(out["steps"]), 1)

    def test_a_window_of_another_pid_and_class_is_still_taken_at_once(self):
        desktop = _Desktop({1: APP})
        out = self._run(desktop, [{"op": "launch", "app": "snap-wrapper", "wait_ready": False, "settle_ms": 0}])
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["window"]["id"], "0xapp")
        self.assertEqual(desktop.now, 0.2)
        self.assertNotIn("password prompt", out["steps"][0]["message"])

    def test_a_prompt_that_was_asked_for_is_the_app(self):
        desktop = _Desktop({0: _win("0xpin", "Pinentry-gtk-2")})
        out = self._run(desktop, [{"op": "launch", "app": "pinentry"}])
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["window"]["id"], "0xpin")
        self.assertNotIn("password prompt", out["steps"][0]["message"])


class PromptAlreadyOpenTest(unittest.TestCase):
    def test_a_prompt_left_from_before_is_named_and_holds_keystrokes(self):
        desktop = _Desktop({})
        desktop.driver.windows.append(PROMPT)
        engine = KesselEngine(desktop.driver)
        runner = MtpRunner(engine, perception=FakePerception(), **desktop.kwargs())
        out = runner.run([{"op": "launch", "app": "opencode", "wait_seconds": 1}])
        self.assertEqual(out["error_code"], "password_prompt_open", out)
        self.assertEqual(engine.keys("Return", delivery_mode="foreground").code, "password_prompt_open")


class KeystrokesWhileThePromptIsOpenTest(unittest.TestCase):
    """The prompt grabs the keyboard: focusing the app's window does not take keystrokes away from it."""

    def setUp(self):
        self.desktop = _Desktop({0: PROMPT, 1: APP})
        self.engine = KesselEngine(self.desktop.driver)
        self.runner = MtpRunner(self.engine, perception=FakePerception(), **self.desktop.kwargs())

    def test_type_and_keys_are_refused_until_the_prompt_closes(self):
        out = self.runner.run([{"op": "launch", "app": "opencode"}, {"op": "type", "text": "hello"},
                               {"op": "keys", "combo": "ctrl+a"}], stop_on_error=False)
        self.assertEqual((out["error_code"], out["failed_step"]), ("password_prompt_open", 1), out)
        self.assertEqual(len(out["steps"]), 2)
        self.assertEqual(self.desktop.typed, [])
        later = self.runner.run([{"op": "keys", "combo": "Return"}])  # another batch, prompt still there
        self.assertEqual(later["error_code"], "password_prompt_open", later)
        self.desktop.driver.windows.remove(PROMPT)  # the user answered it
        done = self.runner.run([{"op": "type", "text": "hello", "window": "0xapp"}])
        self.assertTrue(done["ok"], done)
        self.assertEqual(self.desktop.typed, ["hello"])

    def test_a_destructive_key_still_asks_for_confirmation_first(self):
        self.runner.run([{"op": "launch", "app": "opencode"}])
        self.engine.risk_guard.mode = "enforce"
        self.engine.activation_gate = lambda *a, **k: ActionResult(False, "keys", code="confirmation_required")
        self.assertEqual(self.engine.keys("Return", delivery_mode="foreground").code, "confirmation_required")

    def test_nothing_changes_when_no_prompt_was_seen(self):
        desktop = _Desktop({0: APP})
        runner = MtpRunner(KesselEngine(desktop.driver), perception=FakePerception(), **desktop.kwargs())
        out = runner.run([{"op": "launch", "app": "opencode"}, {"op": "type", "text": "hello"}])
        self.assertTrue(out["ok"], out)
        self.assertEqual(desktop.typed, ["hello"])


class ServerForeignPromptTest(unittest.TestCase):
    def _launch(self, desktop, **args):
        self.booted: list[str] = []
        engram = FakeEngram()
        engram.record_boot_ms = lambda app, ms: self.booted.append(app)
        server = McpServer(KesselEngine(desktop.driver), engram=engram, **desktop.kwargs())
        res = _call_tool(server, "kessel_launch", {"app": "opencode", "inspect_after": False, **args})
        return res["isError"], res["content"][0]["text"]

    def test_prompt_that_shows_first_is_not_taken_as_the_app(self):
        error, text = self._launch(_Desktop({0: PROMPT, 3: APP}))
        self.assertFalse(error, text)
        self.assertIn('"id":"0xapp"', text)
        self.assertIn("password prompt", text)
        self.assertEqual(self.booted, ["org.example.Real"])

    def test_only_a_prompt_fails_clearly_and_stores_nothing(self):
        error, text = self._launch(_Desktop({0: PROMPT}), wait_seconds=4)
        self.assertTrue(error, text)
        self.assertIn("password_prompt_open", text)
        self.assertIn("0xprompt", text)
        self.assertEqual(self.booted, [])


class SecretPromptTest(unittest.TestCase):
    def test_known_prompters_on_x11_and_wayland(self):
        for app in ("Gcr-prompter", "gcr-prompter", "org.gnome.keyring.SystemPrompter", "Pinentry-gtk-2",
                    "org.gnupg.pinentry-qt", "Polkit-gnome-authentication-agent-1", "Lxpolkit", "xfce-polkit",
                    "org.kde.polkit-kde-authentication-agent-1", "hyprpolkitagent", "lxqt-policykit-agent",
                    "Ssh-askpass", "org.kde.ksshaskpass", "org.kde.kwalletd6", "Evolution-user-prompter"):
            self.assertTrue(is_secret_prompt(app, "opencode"), app)

    def test_ordinary_apps_are_not_prompts(self):
        for app in ("", "org.gnome.seahorse.Application", "KeePassXC", "Bitwarden", "kwalletmanager5", "firefox"):
            self.assertFalse(is_secret_prompt(app, "opencode"), app)

    def test_naming_it_takes_it(self):
        self.assertFalse(is_secret_prompt("Pinentry-gtk-2", "/usr/bin/pinentry"))
        self.assertFalse(is_secret_prompt("Gcr-prompter", "/usr/libexec/gcr-prompter"))


class ExactExecutableTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def _entry(self, desktop_id: str, name: str, exec_line: str) -> None:
        (self.dir / f"{desktop_id}.desktop").write_text(
            f"[Desktop Entry]\nType=Application\nName={name}\nExec={exec_line}\n")

    def _resolve(self, query: str, *on_path: str, **kw):
        return resolve_launch_command(query, dirs=[self.dir],
                                      which_fn=lambda n: f"/usr/bin/{n}" if n in on_path else None, **kw)

    def test_a_program_that_runs_other_apps_is_not_replaced_by_one_of_them(self):
        self._entry("com.bitwarden.desktop", "Bitwarden",
                    "/usr/bin/flatpak run --command=bitwarden.sh com.bitwarden.desktop @@u %U @@")
        argv, _, source = self._resolve("flatpak", "flatpak", extra_args=["run", "md.obsidian.Obsidian"])
        self.assertEqual(source, "bin:flatpak")
        self.assertEqual(argv, ["/usr/bin/flatpak", "run", "md.obsidian.Obsidian"])

    def test_name_substring_does_not_override_the_executable(self):
        self._entry("org.example.Studio", "Code Studio", "/opt/studio/bin/studio %F")
        self.assertEqual(self._resolve("code", "code")[2], "bin:code")
        self.assertEqual(self._resolve("code")[2], "desktop:org.example.Studio")  # no executable: as before

    def test_entry_named_like_the_query_still_wins(self):
        self._entry("org.gnome.Nautilus", "Files", "env GDK_BACKEND=x11 nautilus %U")
        argv, env, source = self._resolve("nautilus", "nautilus")
        self.assertEqual((source, env), ("desktop:org.gnome.Nautilus", {"GDK_BACKEND": "x11"}))
        self._entry("firefox-private", "Firefox", "/opt/firefox/firefox --private-window %u")
        self.assertEqual(self._resolve("firefox", "firefox")[2], "desktop:firefox-private")

    def test_a_later_exact_name_beats_an_earlier_entry_of_the_same_program(self):
        self._entry("libreoffice-base", "LibreOffice Base", "libreoffice --base %U")
        self._entry("libreoffice-startcenter", "LibreOffice", "libreoffice %U")
        self.assertEqual(self._resolve("libreoffice", "libreoffice")[2], "desktop:libreoffice-startcenter")

    def test_a_name_that_is_no_shell_word_still_resolves(self):
        self._entry("baldur", "Baldur's Gate", "steam steam://rungameid/1")
        self.assertEqual(self._resolve("Baldur's Gate")[2], "desktop:baldur")


if __name__ == "__main__":
    unittest.main()
