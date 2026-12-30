"""Phase 1A: Windows app resolution, spawning and window binding (fakes; runs on Linux and Windows)."""

from __future__ import annotations

import json
import ntpath
import os
import re
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from kessel.adapters.mcp import launch
from kessel.adapters.mcp import runner as runner_mod
from kessel.adapters.mcp import server as server_mod
from kessel.adapters.mcp.launch import (
    CREATE_NEW_PROCESS_GROUP,
    DETACHED_PROCESS,
    Shortcut,
    StartApp,
    WindowsSources,
    is_secret_prompt,
    normalize_app_key,
    parse_windows_lnk,
    resolve_launch_command,
    spawn_detached,
    windows_alias_match,
)
from kessel.adapters.mcp.runner import MtpRunner
from kessel.core.engine import KesselEngine
from kessel.core.types import Rect, Window
from tests.unit.stdio_mock import StdioMockDriver
from tests.unit.test_mcp_opaque_and_launch import _call_tool
from tests.unit.test_mtp_runner import FakePerception

RECT = Rect(0, 0, 800, 600, global_rect=(0.0, 0.0, 800.0, 600.0))
NOTEPAD_ID = "Microsoft.WindowsNotepad_8wekyb3d8bbwe!App"
CALC_ID = "Microsoft.WindowsCalculator_8wekyb3d8bbwe!App"
PAINT_ID = "Microsoft.Paint_8wekyb3d8bbwe!App"
EDGE_ID = "MSEdge"
CODE_ID = "Microsoft.VisualStudioCode"
EXPLORER_ID = "Microsoft.Windows.Explorer"


class FakeFS:
    """Case-insensitive Windows filesystem fake (paths use backslashes; runs on any host)."""

    def __init__(self) -> None:
        self.files: dict[str, tuple[str, bytes]] = {}
        self.dirs: set[str] = set()

    @staticmethod
    def _key(path: str) -> str:
        return ntpath.normpath(path).casefold()

    def _add_parents(self, path: str) -> None:
        parent = ntpath.dirname(ntpath.normpath(path))
        while parent and parent not in (ntpath.dirname(parent),):
            self.dirs.add(parent.casefold())
            parent = ntpath.dirname(parent)

    def add_file(self, path: str, content: str | bytes = b"") -> str:
        path = ntpath.normpath(path)
        self._add_parents(path)
        data = content.encode("utf-8") if isinstance(content, str) else content
        self.files[self._key(path)] = (path, data)
        return path

    def add_dir(self, path: str) -> None:
        path = ntpath.normpath(path)
        self.dirs.add(path.casefold())
        self._add_parents(path)

    def isfile(self, path: str) -> bool:
        return self._key(path) in self.files

    def isdir(self, path: str) -> bool:
        return self._key(path) in self.dirs

    def exists(self, path: str) -> bool:
        return self.isfile(path) or self.isdir(path)

    def listdir(self, path: str) -> list[str]:
        key = self._key(path)
        if key not in self.dirs:
            raise FileNotFoundError(path)
        names: dict[str, str] = {}
        for stored, _ in self.files.values():
            if self._key(ntpath.dirname(stored)) == key:
                names[ntpath.basename(stored).casefold()] = ntpath.basename(stored)
        for stored in self.dirs:
            if stored != key and self._key(ntpath.dirname(stored)) == key:
                names.setdefault(ntpath.basename(stored).casefold(), ntpath.basename(stored))
        return sorted(names.values())

    def read_bytes(self, path: str) -> bytes:
        return self.files[self._key(path)][1]


def make_sources(
    fs: FakeFS | None = None,
    *,
    env: dict[str, str] | None = None,
    registry=None,
    start_apps=(),
    shortcuts=(),
) -> WindowsSources:
    fs = fs or FakeFS()
    base_env = {
        "SystemRoot": r"C:\Windows",
        "PATHEXT": ".COM;.EXE;.BAT;.CMD",
        "PATH": "",
    }
    if env:
        base_env.update(env)
    return WindowsSources(
        env=base_env,
        isfile=fs.isfile,
        isdir=fs.isdir,
        exists=fs.exists,
        listdir=fs.listdir,
        read_bytes=fs.read_bytes,
        registry=registry if registry is not None else {},
        start_apps=list(start_apps),
        shortcuts=list(shortcuts),
    )


def resolve_win(query: str, sources: WindowsSources, **kw):
    with mock.patch.object(launch, "_is_windows", return_value=True):
        return resolve_launch_command(query, windows_sources=sources, **kw)


def make_lnk(target: str, arguments: str = "") -> bytes:
    """Minimal Shell Link with LinkInfo local base path and optional unicode arguments."""
    flags = 0x2 | 0x80 | (0x20 if arguments else 0)
    header = bytearray(0x4C)
    struct.pack_into("<I", header, 0, 0x4C)
    struct.pack_into("<I", header, 0x14, flags)
    path_b = target.encode("cp1252")
    local_off = 0x1C
    suffix_off = local_off + len(path_b) + 1
    body = path_b + b"\x00" + b"\x00"
    info_size = 0x1C + len(body)
    linkinfo = (struct.pack("<IIIIIII", info_size, 0x1C, 0x1, 0, local_off, 0, suffix_off)
                + body)
    strings = b""
    if arguments:
        encoded = arguments.encode("utf-16-le")
        strings = struct.pack("<H", len(arguments)) + encoded
    return bytes(header) + linkinfo + strings


class SecretPromptWindowsTest(unittest.TestCase):
    def test_windows_credential_uac_and_security_prompts_are_recognised(self):
        for app in ("credentialuibroker", "CredentialDialogHost", "consent", "consent.exe",
                    "LogonUI", "LogonUI.exe", "Windows Security", "Seguridad de Windows",
                    "pinentry", "Pinentry-qt"):
            self.assertTrue(is_secret_prompt(app, "notepad"), app)

    def test_ordinary_windows_apps_are_not_prompts(self):
        for app in ("notepad", "applicationframehost", "calculator", "explorer", "msedge",
                    "code", "ConsentManager"):
            self.assertFalse(is_secret_prompt(app, "notepad"), app)

    def test_naming_the_prompt_takes_it(self):
        self.assertFalse(is_secret_prompt("consent", "consent"))
        self.assertFalse(is_secret_prompt("CredentialUIBroker", "credentialuibroker"))


class SpawnDetachedWindowsTest(unittest.TestCase):
    def test_windows_uses_detached_process_and_new_process_group(self):
        self.assertEqual((DETACHED_PROCESS, CREATE_NEW_PROCESS_GROUP), (0x00000008, 0x00000200))
        calls = []

        class Proc:
            pid = 4321

        def popen(argv, **kwargs):
            calls.append((argv, kwargs))
            return Proc()

        with mock.patch.object(launch, "_is_windows", return_value=True):
            pid = spawn_detached(["C:\\Windows\\System32\\notepad.exe"], base_env={}, popen_fn=popen)
        self.assertEqual(pid, 4321)
        argv, kwargs = calls[0]
        self.assertEqual(argv, ["C:\\Windows\\System32\\notepad.exe"])
        self.assertEqual(kwargs["creationflags"], DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP)
        self.assertNotIn("start_new_session", kwargs)
        self.assertEqual(kwargs["stdin"], launch.subprocess.DEVNULL)

    def test_posix_still_uses_start_new_session_and_no_creationflags(self):
        calls = []

        class Proc:
            pid = 99

        def popen(argv, **kwargs):
            calls.append((argv, kwargs))
            return Proc()

        with mock.patch.object(launch, "_is_windows", return_value=False):
            self.assertEqual(spawn_detached(["true"], base_env={}, popen_fn=popen), 99)
        _, kwargs = calls[0]
        self.assertIs(kwargs["start_new_session"], True)
        self.assertNotIn("creationflags", kwargs)

    def test_vscode_code_cmd_resolves_to_exe_and_keeps_electron_accessibility_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "version").mkdir()
            (root / "version" / "resources.pak").write_bytes(b"pak")
            exe = root / "Code.exe"
            exe.write_bytes(b"exe")
            bindir = root / "bin"
            bindir.mkdir()
            cmd = bindir / "code.cmd"
            cmd.write_text('@echo off\n"%~dp0..\\Code.exe" "%~dp0..\\version\\app\\out\\cli.js" %*\n',
                           encoding="utf-8")
            calls = []

            class Proc:
                pid = 777

            def popen(argv, **kwargs):
                calls.append((argv, kwargs))
                return Proc()

            with mock.patch.object(launch, "_is_windows", return_value=True):
                self.assertTrue(launch.is_electron(str(cmd)))
                self.assertEqual(spawn_detached([str(cmd)], base_env={"PATH": ""}, popen_fn=popen), 777)
            argv, kwargs = calls[0]
            self.assertEqual(os.path.basename(argv[0]).lower(), "code.exe")
            self.assertIn(launch.A11Y_FLAG, argv[1:])
            self.assertEqual(kwargs["env"].get("ACCESSIBILITY_ENABLED"), "1")
            self.assertEqual(kwargs["creationflags"], DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP)


class WindowsResolveTest(unittest.TestCase):
    def test_direct_path_with_backslashes_spaces_quoted_and_unquoted(self):
        fs = FakeFS()
        app = fs.add_file(r"C:\Program Files\My App\app.exe")
        sources = make_sources(fs)
        argv, _, src = resolve_win(app, sources)
        self.assertEqual(argv, [app])
        self.assertEqual(src, f"path:{app}")

        argv, _, _ = resolve_win(f'"{app}" --flag "a b"', sources)
        self.assertEqual(argv, [app, "--flag", "a b"])
        argv, _, _ = resolve_win(f"{app} --flag value", sources)
        self.assertEqual(argv, [app, "--flag", "value"])

    def test_unquoted_direct_path_keeps_every_backslash(self):
        fs = FakeFS()
        app = fs.add_file(r"C:\Tools\deep\dir\app.exe")
        sources = make_sources(fs)
        argv, _, _ = resolve_win(r"C:\Tools\deep\dir\app.exe --out C:\tmp\x", sources)
        self.assertEqual(argv, [app, "--out", r"C:\tmp\x"])

    def test_path_prefers_exe_over_cmd_and_resolves_vscode_shim_to_exe(self):
        fs = FakeFS()
        fs.add_file(r"C:\Tools\foo.exe")
        fs.add_file(r"C:\Tools\foo.cmd", "@echo off\r\n")
        sources = make_sources(fs, env={"PATH": r"C:\Tools"})
        argv, _, src = resolve_win("foo", sources)
        self.assertEqual(argv, [r"C:\Tools\foo.exe"])
        self.assertTrue(src.startswith("bin:"))

        vscode = r"C:\Users\u\AppData\Local\Programs\Microsoft VS Code"
        fs.add_file(vscode + r"\bin\code.cmd",
                    '@echo off\r\n"%~dp0..\\Code.exe" "%~dp0..\\5333c1dd67\\resources\\app\\out\\cli.js" %*\r\n')
        fs.add_file(vscode + r"\Code.exe")
        fs.add_file(vscode + r"\5333c1dd67\resources.pak")
        sources = make_sources(fs, env={"PATH": vscode + r"\bin"})
        argv, _, src = resolve_win("code", sources)
        self.assertEqual(argv[0], vscode + r"\Code.exe")
        self.assertEqual(ntpath.basename(argv[0]), "Code.exe")
        self.assertEqual(src, "bin:code")

    def test_bare_cmd_without_sibling_exe_is_run_through_comspec_not_shell(self):
        fs = FakeFS()
        script = fs.add_file(r"C:\Tools\weird.cmd", "@echo off\r\n")
        sources = make_sources(fs, env={"PATH": r"C:\Tools"})
        argv, _, _ = resolve_win("weird --x", sources)
        self.assertEqual(ntpath.basename(argv[0]).lower(), "cmd.exe")
        self.assertIn("/c", argv)
        self.assertIn(script, argv)
        self.assertEqual(argv[-1], "--x")

    def test_app_paths_registry_in_hkcu_or_hklm(self):
        fs = FakeFS()
        edge = fs.add_file(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")
        sources = make_sources(fs, registry={"msedge.exe": edge})
        argv, _, src = resolve_win("msedge --new-window", sources)
        self.assertEqual(argv, [edge, "--new-window"])
        self.assertTrue(src.startswith("app_paths:"))

        code = fs.add_file(r"C:\Users\u\AppData\Local\Programs\Microsoft VS Code\Code.exe")
        sources = make_sources(fs, registry={"code.exe": f'"{code}"'})
        argv, _, _ = resolve_win("vscode", sources)
        self.assertEqual(argv, [code])

    def test_start_menu_shortcuts_localized_and_english(self):
        fs = FakeFS()
        code = fs.add_file(r"C:\Users\u\AppData\Local\Programs\Microsoft VS Code\Code.exe")
        sources = make_sources(
            fs,
            shortcuts=[
                Shortcut("Visual Studio Code", target=code),
                Shortcut("Bloc de notas", target=r"C:\Windows\System32\notepad.exe"),
                Shortcut("Calculadora", app_id=CALC_ID),
            ],
            start_apps=[
                StartApp("Bloc de notas", NOTEPAD_ID),
                StartApp("Calculadora", CALC_ID),
            ],
        )
        fs.add_file(r"C:\Windows\System32\notepad.exe")
        argv, _, src = resolve_win("vscode", sources)
        self.assertEqual(argv, [code])
        self.assertTrue(src.startswith("shortcut:"))
        argv, _, _ = resolve_win("notepad", sources)
        self.assertEqual(argv, [r"C:\Windows\System32\notepad.exe"])
        argv, _, src = resolve_win("calc", sources)
        self.assertEqual(argv, [r"C:\Windows\explorer.exe", rf"shell:AppsFolder\{CALC_ID}"])
        self.assertTrue(src.startswith("shortcut:"))

    def test_lnk_parser_extracts_target_arguments_and_app_id(self):
        target, args, app_id = parse_windows_lnk(make_lnk(r"C:\Tools\App.exe", "--open input.txt"))
        self.assertEqual(target, r"C:\Tools\App.exe")
        self.assertEqual(args, ["--open", "input.txt"])
        self.assertEqual(app_id, "")
        _, args, app_id = parse_windows_lnk(
            make_lnk(r"C:\Windows\explorer.exe", rf"shell:AppsFolder\{CALC_ID}"))
        self.assertEqual(args, [rf"shell:AppsFolder\{CALC_ID}"])
        self.assertEqual(app_id, CALC_ID)

    def test_uwp_start_apps_bilingual_queries_launch_via_explorer_shell_folder(self):
        apps = [
            StartApp("Bloc de notas", NOTEPAD_ID),
            StartApp("Calculadora", CALC_ID),
            StartApp("File Explorer", EXPLORER_ID),
            StartApp("Microsoft Edge", EDGE_ID),
            StartApp("Paint", PAINT_ID),
            StartApp("Visual Studio Code", CODE_ID),
        ]
        cases = {
            "notepad": NOTEPAD_ID, "Notepad": NOTEPAD_ID, "Bloc de notas": NOTEPAD_ID,
            "calculator": CALC_ID, "calc": CALC_ID, "Calculadora": CALC_ID,
            "paint": PAINT_ID, "mspaint": PAINT_ID, "Paint": PAINT_ID,
            "explorer": EXPLORER_ID, "File Explorer": EXPLORER_ID,
            "Explorador de archivos": EXPLORER_ID,
            "edge": EDGE_ID, "msedge": EDGE_ID, "Microsoft Edge": EDGE_ID,
            "code": CODE_ID, "vscode": CODE_ID, "Visual Studio Code": CODE_ID,
        }
        for query, expected in cases.items():
            sources = make_sources(start_apps=apps)
            argv, _, src = resolve_win(query, sources)
            self.assertEqual(argv, [r"C:\Windows\explorer.exe", rf"shell:AppsFolder\{expected}"], query)
            self.assertEqual(src, f"startapp:{expected}")

    def test_order_path_beats_app_paths_beats_shortcut_beats_start_apps(self):
        fs = FakeFS()
        on_path = fs.add_file(r"C:\Tools\calc.exe")
        via_reg = fs.add_file(r"C:\Reg\calc.exe")
        via_lnk = fs.add_file(r"C:\Lnk\calc.exe")
        sources = make_sources(fs, env={"PATH": r"C:\Tools"}, registry={"calc.exe": via_reg},
                               shortcuts=[Shortcut("Calculadora", target=via_lnk)],
                               start_apps=[StartApp("Calculadora", CALC_ID)])
        self.assertEqual(resolve_win("calc", sources)[0], [on_path])
        sources = make_sources(fs, registry={"calc.exe": via_reg},
                               shortcuts=[Shortcut("Calculadora", target=via_lnk)],
                               start_apps=[StartApp("Calculadora", CALC_ID)])
        self.assertEqual(resolve_win("calc", sources)[0], [via_reg])
        sources = make_sources(fs, shortcuts=[Shortcut("Calculadora", target=via_lnk)],
                               start_apps=[StartApp("Calculadora", CALC_ID)])
        self.assertEqual(resolve_win("calc", sources)[0], [via_lnk])
        sources = make_sources(fs, start_apps=[StartApp("Calculadora", CALC_ID)])
        self.assertEqual(resolve_win("calc", sources)[0][0], r"C:\Windows\explorer.exe")

    def test_missing_app_raises_file_not_found(self):
        with self.assertRaises(FileNotFoundError):
            resolve_win("does-not-exist-xyz", make_sources())

    def test_xdg_dirs_injection_keeps_linux_resolver_behaviour(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "foo.desktop").write_text("[Desktop Entry]\nType=Application\nName=Foo\nExec=/opt/foo\n")
            argv, _, src = resolve_launch_command("foo", dirs=[d])
            self.assertEqual((argv, src), (["/opt/foo"], "desktop:foo"))


class WindowsScriptInjectionTest(unittest.TestCase):
    META_CHARS = ("&", "|", "<", ">", "^", "%", "!", '"', "\r", "\n")

    def test_each_shell_metacharacter_in_argument_is_rejected_before_launch(self):
        for ch in self.META_CHARS:
            fs = FakeFS()
            fs.add_file(r"C:\Tools\weird.cmd", "@echo off\r\n")
            sources = make_sources(fs, env={"PATH": r"C:\Tools"})
            with self.subTest(ch=ch):
                with self.assertRaises(ValueError) as ctx:
                    resolve_win("weird", sources, extra_args=[f"a{ch}b"])
                self.assertIn("metacharacter", str(ctx.exception).lower())

    def test_url_query_with_ampersand_is_rejected_before_launch(self):
        fs = FakeFS()
        fs.add_file(r"C:\Tools\weird.cmd", "@echo off\r\n")
        sources = make_sources(fs, env={"PATH": r"C:\Tools"})
        with self.assertRaises(ValueError):
            resolve_win("weird", sources, extra_args=["https://example.com/?a=1&b=2"])
        with self.assertRaises(ValueError):
            resolve_win('weird "https://example.com/?a=1&b=2"', sources)

    def test_folder_with_ampersand_in_name_is_rejected(self):
        fs = FakeFS()
        script = fs.add_file(r"C:\Tools A&B\weird.cmd", "@echo off\r\n")
        sources = make_sources(fs, env={"PATH": r"C:\Tools A&B"})
        with self.assertRaises(ValueError):
            resolve_win("weird", sources)
        with self.assertRaises(ValueError):
            resolve_win(f'"{script}" --x', sources)

    def test_lnk_pointing_to_bat_is_rejected_when_arguments_are_unsafe(self):
        fs = FakeFS()
        bat = fs.add_file(r"C:\Tools\tool.bat", "@echo off\r\n")
        lnk = fs.add_file(r"C:\Tools\Tool.lnk", make_lnk(bat, "a&b"))
        sources = make_sources(fs)
        with self.assertRaises(ValueError):
            resolve_win(f'"{lnk}"', sources)
        sources = make_sources(fs, shortcuts=[Shortcut("Tool", path=lnk, target=bat)])
        with self.assertRaises(ValueError):
            resolve_win("Tool", sources, extra_args=["x|y"])

    def test_cmd_with_sibling_exe_still_accepts_ampersand(self):
        fs = FakeFS()
        fs.add_file(r"C:\Tools\code.cmd", '@echo off\r\n"%~dp0code.exe" %*\r\n')
        exe = fs.add_file(r"C:\Tools\code.exe")
        sources = make_sources(fs, env={"PATH": r"C:\Tools"})
        url = "https://example.com/?a=1&b=2"
        argv, _, _ = resolve_win("code", sources, extra_args=[url])
        self.assertEqual(argv, [exe, url])
        argv, _, _ = resolve_win(r'C:\Tools\code.cmd "a&b"', sources)
        self.assertEqual(argv, [exe, "a&b"])

    def test_normal_arguments_still_work_for_bare_cmd(self):
        fs = FakeFS()
        script = fs.add_file(r"C:\Tools\weird.cmd", "@echo off\r\n")
        sources = make_sources(fs, env={"PATH": r"C:\Tools"})
        argv, _, _ = resolve_win('weird --flag "a b" C:\\tmp\\x', sources)
        self.assertEqual(ntpath.basename(argv[0]).lower(), "cmd.exe")
        self.assertEqual(argv[3:], [script, "--flag", "a b", r"C:\tmp\x"])


class WindowsSpawnInjectionTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(launch, "_is_windows", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _recording_popen(self, calls):
        class Proc:
            pid = 4321

        def popen(argv, **kwargs):
            calls.append((argv, kwargs))
            return Proc()

        return popen

    def test_spawn_direct_bare_cmd_with_metacharacter_in_arg_is_rejected(self):
        calls = []
        with tempfile.TemporaryDirectory() as tmp:
            cmd = Path(tmp) / "weird.cmd"
            cmd.write_text("@echo off\r\n", encoding="utf-8")
            with self.assertRaises(OSError) as ctx:
                spawn_detached([str(cmd), "https://example.com/?a=1&b=2"], base_env={},
                               popen_fn=self._recording_popen(calls))
            self.assertIn("metacharacter", str(ctx.exception).lower())
            self.assertEqual(calls, [])

    def test_spawn_direct_bare_cmd_in_ampersand_folder_is_rejected(self):
        calls = []
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "Tools A&B"
            folder.mkdir()
            cmd = folder / "weird.cmd"
            cmd.write_text("@echo off\r\n", encoding="utf-8")
            with self.assertRaises(OSError):
                spawn_detached([str(cmd)], base_env={}, popen_fn=self._recording_popen(calls))
            self.assertEqual(calls, [])

    def test_spawn_cmd_exe_argv_with_unsafe_script_or_arg_is_rejected(self):
        calls = []
        popen = self._recording_popen(calls)
        cmd_exe = r"C:\Windows\System32\cmd.exe"
        for argv in (
            [cmd_exe, "/d", "/c", r"C:\Tools A&B\weird.cmd", "--x"],
            [cmd_exe, "/d", "/c", r"C:\Tools\weird.cmd", "https://example.com/?a=1&b=2"],
            [cmd_exe, "/d", "/c", r"C:\Tools\weird.cmd", "a|b"],
        ):
            with self.subTest(argv=argv):
                with self.assertRaises(OSError):
                    spawn_detached(argv, base_env={}, popen_fn=popen)
        self.assertEqual(calls, [])

    def test_spawn_cmd_exe_argv_with_safe_arguments_still_launches(self):
        calls = []
        cmd_exe = r"C:\Windows\System32\cmd.exe"
        pid = spawn_detached([cmd_exe, "/d", "/c", r"C:\Tools\weird.cmd", "--flag", "a b"],
                             base_env={}, popen_fn=self._recording_popen(calls))
        self.assertEqual(pid, 4321)
        self.assertEqual(calls[0][0], [cmd_exe, "/d", "/c", r"C:\Tools\weird.cmd", "--flag", "a b"])

    def test_spawn_cmd_with_sibling_exe_resolves_and_accepts_ampersand(self):
        calls = []
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            exe = root / "code.exe"
            exe.write_bytes(b"exe")
            cmd = root / "code.cmd"
            cmd.write_text('@echo off\r\n"%~dp0code.exe" %*\r\n', encoding="utf-8")
            pid = spawn_detached([str(cmd), "https://example.com/?a=1&b=2"], base_env={"PATH": ""},
                                 popen_fn=self._recording_popen(calls))
        self.assertEqual(pid, 4321)
        self.assertEqual(calls[0][0][0], str(exe))
        self.assertEqual(calls[0][0][1], "https://example.com/?a=1&b=2")

    WEIRD_CMD_PATHS = (
        r"C:\d\weird.cmd\.",
        "C:\\d\\weird.cmd/.",
        r"C:\d\weird.cmd\x\..",
    )

    def test_spawn_direct_weird_cmd_path_forms_with_metacharacter_are_rejected(self):
        calls = []
        popen = self._recording_popen(calls)
        for app in self.WEIRD_CMD_PATHS:
            with self.subTest(app=app):
                with self.assertRaises(OSError) as ctx:
                    spawn_detached([app, "a&echo.>marca"], base_env={"PATH": ""}, popen_fn=popen)
                self.assertIn("metacharacter", str(ctx.exception).lower())
        self.assertEqual(calls, [])

    def test_spawn_direct_exe_with_ampersand_argument_still_launches(self):
        calls = []
        app = r"C:\Tools\app.exe"
        url = "https://example.com/?a=1&b=2"
        pid = spawn_detached([app, url], base_env={"PATH": ""},
                             popen_fn=self._recording_popen(calls))
        self.assertEqual(pid, 4321)
        self.assertEqual(calls[0][0], [app, url])

    def test_spawn_direct_cmd_with_normal_argument_still_launches(self):
        calls = []
        app = r"C:\Tools\weird.cmd"
        pid = spawn_detached([app, "--flag", "a b"], base_env={"PATH": ""},
                             popen_fn=self._recording_popen(calls))
        self.assertEqual(pid, 4321)
        self.assertEqual(calls[0][0], [app, "--flag", "a b"])

    def test_spawn_direct_trailing_dot_space_cmd_is_rejected_with_metacharacter(self):
        for suffix in (".", " ", " . ."):
            calls = []
            with tempfile.TemporaryDirectory() as tmp:
                cmd = Path(tmp) / "weird.cmd"
                cmd.write_text("@echo off\r\n", encoding="utf-8")
                with self.subTest(suffix=suffix):
                    with self.assertRaises(OSError) as ctx:
                        spawn_detached([str(cmd) + suffix, "a&echo.>marca"], base_env={"PATH": ""},
                                       popen_fn=self._recording_popen(calls))
                    self.assertIn("metacharacter", str(ctx.exception).lower())
            self.assertEqual(calls, [])

    def test_spawn_direct_trailing_dot_space_cmd_with_safe_arg_still_launches(self):
        for suffix in (".", " ", " . ."):
            calls = []
            with tempfile.TemporaryDirectory() as tmp:
                cmd = Path(tmp) / "weird.cmd"
                cmd.write_text("@echo off\r\n", encoding="utf-8")
                with self.subTest(suffix=suffix):
                    pid = spawn_detached([str(cmd) + suffix, "normal-arg"], base_env={"PATH": ""},
                                         popen_fn=self._recording_popen(calls))
                    self.assertEqual(pid, 4321)
                    argv = calls[0][0]
                    self.assertTrue(argv[0].rstrip(" .").casefold().endswith("weird.cmd"))
                    self.assertEqual(argv[1:], ["normal-arg"])

    def test_spawn_cmd_exe_trailing_dot_space_or_mix_is_still_checked(self):
        calls = []
        popen = self._recording_popen(calls)
        cmd_exe = r"C:\Windows\System32\cmd.exe"
        for suffix in (".", " ", " . ."):
            with self.subTest(suffix=suffix):
                with self.assertRaises(OSError) as ctx:
                    spawn_detached([cmd_exe + suffix, "/c", "echo.>marca"], base_env={}, popen_fn=popen)
                self.assertIn("metacharacter", str(ctx.exception).lower())
        self.assertEqual(calls, [])

    def test_spawn_cmd_exe_trailing_dot_with_safe_argv_still_launches(self):
        calls = []
        cmd_exe = r"C:\Windows\System32\cmd.exe"
        pid = spawn_detached([cmd_exe + ".", "/c", "echo hi"], base_env={},
                             popen_fn=self._recording_popen(calls))
        self.assertEqual(pid, 4321)
        self.assertEqual(calls[0][0], [cmd_exe + ".", "/c", "echo hi"])

    def test_spawn_drive_relative_cmd_is_still_recognized_as_cmd(self):
        calls = []
        popen = self._recording_popen(calls)
        with self.assertRaises(OSError) as ctx:
            spawn_detached(["C:x.cmd", "a&echo.>marca"], base_env={}, popen_fn=popen)
        self.assertIn("metacharacter", str(ctx.exception).lower())
        self.assertEqual(calls, [])
        pid = spawn_detached(["C:x.cmd", "normal"], base_env={}, popen_fn=popen)
        self.assertEqual(pid, 4321)
        self.assertEqual(calls[0][0], ["C:x.cmd", "normal"])

    def test_spawn_device_prefixed_cmd_and_cmd_exe_are_still_checked(self):
        calls = []
        popen = self._recording_popen(calls)
        for argv in (
            [r"\\.\C:\d\x.cmd.", "a&echo.>marca"],
            [r"\\?\C:\d\x.cmd.", "a&echo.>marca"],
            [r"\\.\C:\Windows\System32\cmd.exe.", "/c", "echo.>marca"],
        ):
            with self.subTest(argv=argv):
                with self.assertRaises(OSError) as ctx:
                    spawn_detached(argv, base_env={}, popen_fn=popen)
                self.assertIn("metacharacter", str(ctx.exception).lower())
        self.assertEqual(calls, [])
        safe = [r"\\.\C:\d\x.cmd.", "normal"]
        self.assertEqual(spawn_detached(safe, base_env={}, popen_fn=popen), 4321)
        self.assertEqual(calls[0][0], safe)

    @unittest.skipIf(sys.platform == "win32",
                     "Linux-only: POSIX real filesystem treats trailing-dot names as distinct files")
    def test_linux_trailing_dot_name_is_just_another_file(self):
        calls = []
        with tempfile.TemporaryDirectory() as tmp:
            cmd = Path(tmp) / "weird.cmd."
            cmd.write_text("#!/bin/sh\n", encoding="utf-8")
            with mock.patch.object(launch, "_is_windows", return_value=False):
                pid = spawn_detached([str(cmd), "a&echo.>marca"], base_env={"PATH": ""},
                                     popen_fn=self._recording_popen(calls))
        self.assertEqual(pid, 4321)
        self.assertEqual(calls[0][0], [str(cmd), "a&echo.>marca"])


class WindowsTrailingDotResolveInjectionTest(unittest.TestCase):
    SUFFIXES = (".", " ", " . .")
    WEIRD_CMD_PATHS = (
        r"C:\d\weird.cmd\.",
        "C:\\d\\weird.cmd/.",
        r"C:\d\weird.cmd\x\..",
    )

    def _recording_popen(self, calls):
        class Proc:
            pid = 4321

        def popen(argv, **kwargs):
            calls.append((argv, kwargs))
            return Proc()

        return popen

    def test_resolve_then_spawn_weird_cmd_path_forms_with_metacharacter_are_rejected(self):
        for app in self.WEIRD_CMD_PATHS:
            fs = FakeFS()
            fs.add_file(r"C:\d\weird.cmd", "@echo off\r\n")
            sources = make_sources(fs)
            calls = []
            with self.subTest(app=app), mock.patch.object(launch, "_is_windows", return_value=True):
                argv, extra_env, _ = resolve_launch_command(
                    app, extra_args=["a&echo.>marca"], windows_sources=sources)
                with self.assertRaises(OSError) as ctx:
                    spawn_detached(argv, extra_env=extra_env, base_env={"PATH": ""},
                                   popen_fn=self._recording_popen(calls))
                self.assertIn("metacharacter", str(ctx.exception).lower())
            self.assertEqual(calls, [])

    def test_resolve_direct_exe_with_ampersand_argument_still_works(self):
        fs = FakeFS()
        exe = fs.add_file(r"C:\Tools\app.exe")
        sources = make_sources(fs)
        url = "https://example.com/?a=1&b=2"
        argv, _, _ = resolve_win(exe, sources, extra_args=[url])
        self.assertEqual(argv, [exe, url])

    def test_direct_path_with_trailing_dots_or_spaces_is_checked_as_cmd(self):
        for suffix in self.SUFFIXES:
            fs = FakeFS()
            script = fs.add_file(r"C:\Tools\weird.cmd", "@echo off\r\n")
            sources = make_sources(fs)
            with self.subTest(suffix=suffix):
                with self.assertRaises(ValueError) as ctx:
                    resolve_win(script + suffix, sources, extra_args=["a&echo.>marca"])
                self.assertIn("metacharacter", str(ctx.exception).lower())

    def test_path_lookup_with_trailing_dots_or_spaces_is_checked_as_cmd(self):
        for suffix in self.SUFFIXES:
            fs = FakeFS()
            fs.add_file(r"C:\Tools\weird.cmd", "@echo off\r\n")
            sources = make_sources(fs, env={"PATH": r"C:\Tools"})
            with self.subTest(suffix=suffix):
                with self.assertRaises(ValueError) as ctx:
                    resolve_win("weird.cmd" + suffix, sources, extra_args=["a&echo.>marca"])
                self.assertIn("metacharacter", str(ctx.exception).lower())

    def test_trailing_dots_or_spaces_with_normal_args_still_resolve_to_cmd(self):
        for suffix in self.SUFFIXES:
            fs = FakeFS()
            script = fs.add_file(r"C:\Tools\weird.cmd", "@echo off\r\n")
            sources = make_sources(fs, env={"PATH": r"C:\Tools"})
            with self.subTest(suffix=suffix):
                argv, _, _ = resolve_win(script + suffix, sources, extra_args=["normal-arg"])
                self.assertEqual(ntpath.basename(argv[0]).lower(), "cmd.exe")
                self.assertEqual(argv[-2:], [script, "normal-arg"])
                argv, _, _ = resolve_win(f'"weird.cmd{suffix}"', sources, extra_args=["normal-arg"])
                self.assertEqual(ntpath.basename(argv[0]).lower(), "cmd.exe")
                self.assertEqual(argv[-2:], [script, "normal-arg"])

    @unittest.skipIf(sys.platform == "win32",
                     "Linux-only: POSIX real filesystem treats trailing-dot names as distinct files")
    def test_linux_dot_name_resolver_does_not_normalize(self):
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "weird.cmd"
            dotted = Path(tmp) / "weird.cmd."
            real.write_text("#!/bin/sh\n", encoding="utf-8")
            dotted.write_text("#!/bin/sh\n", encoding="utf-8")
            real.chmod(0o755)
            dotted.chmod(0o755)
            argv, _, _ = resolve_launch_command(str(dotted), extra_args=["a&b"])
            self.assertEqual(argv, [str(dotted), "a&b"])


class WindowsLaunchInjectionIntegrationTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(launch, "_is_windows", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _unsafe_sources(self):
        fs = FakeFS()
        fs.add_file(r"C:\Tools\weird.cmd", "@echo off\r\n")
        return make_sources(fs, env={"PATH": r"C:\Tools"})

    def _runner(self, resolve_launch, spawn_fn=None):
        if spawn_fn is None:
            def spawn_fn(argv, extra_env=None):
                raise AssertionError("spawn must not be called for a rejected command")
        return MtpRunner(
            KesselEngine(FakeLaunchDriver(calc_frame_window())),
            perception=FakePerception(),
            sleep_fn=lambda _: None, clock_fn=lambda: 0.0,
            resolve_launch=resolve_launch, spawn_fn=spawn_fn,
        )

    def test_kessel_run_reports_failed_step_when_resolver_rejects_unsafe_script(self):
        sources = self._unsafe_sources()
        runner = self._runner(lambda q, extra_args=(): launch.resolve_launch_command(
            q, extra_args=extra_args, windows_sources=sources))
        out = runner.run([{"op": "launch", "app": "weird", "args": ["https://example.com/?a=1&b=2"],
                           "reuse_existing": False, "wait_ready": False, "settle_ms": 0,
                           "wait_seconds": 1}])
        self.assertFalse(out["ok"])
        self.assertEqual((out["failed_step"], out["error_code"]), (0, "app_not_found"))
        self.assertIn("metacharacter", out["steps"][0]["message"].lower())

    def test_kessel_run_reports_failed_step_when_spawn_rejects_unchecked_cmd_argv(self):
        calls = []
        popen = mock.Mock(side_effect=lambda *a, **kw: calls.append((a, kw)))
        script = r"C:\Tools\weird.cmd"
        argv = [r"C:\Windows\System32\cmd.exe", "/d", "/c", script, "https://example.com/?a=1&b=2"]
        runner = self._runner(
            lambda q, extra_args=(): (argv, {}, f"path:{script}"),
            spawn_fn=lambda argv, extra_env=None: spawn_detached(
                argv, extra_env=extra_env, base_env={}, popen_fn=popen),
        )
        out = runner.run([{"op": "launch", "app": "weird", "reuse_existing": False,
                           "wait_ready": False, "settle_ms": 0, "wait_seconds": 1}])
        self.assertFalse(out["ok"])
        self.assertEqual((out["failed_step"], out["error_code"]), (0, "launch_failed"))
        self.assertIn("metacharacter", out["steps"][0]["message"].lower())
        self.assertEqual(calls, [])

    def _server(self, resolve_launch, spawn_fn=None):
        if spawn_fn is None:
            def spawn_fn(argv, extra_env=None):
                raise AssertionError("spawn must not be called for a rejected command")
        return server_mod.McpServer(
            KesselEngine(FakeLaunchDriver(calc_frame_window())),
            sleep_fn=lambda _: None, clock_fn=lambda: 0.0,
            resolve_launch=resolve_launch, spawn_fn=spawn_fn,
        )

    def test_kessel_launch_refuses_when_resolver_rejects_unsafe_script(self):
        sources = self._unsafe_sources()
        server = self._server(lambda q, extra_args=(): launch.resolve_launch_command(
            q, extra_args=extra_args, windows_sources=sources))
        res = _call_tool(server, "kessel_launch",
                         {"app": "weird", "args": ["https://example.com/?a=1&b=2"], "inspect_after": False})
        self.assertTrue(res["isError"])
        body = json.loads(res["content"][0]["text"])
        self.assertEqual(body["code"], "app_not_found")
        self.assertIn("metacharacter", body["message"].lower())

    def test_kessel_launch_refuses_when_spawn_rejects_unchecked_cmd_argv(self):
        calls = []
        popen = mock.Mock(side_effect=lambda *a, **kw: calls.append((a, kw)))
        script = r"C:\Tools\weird.cmd"
        argv = [r"C:\Windows\System32\cmd.exe", "/d", "/c", script, "https://example.com/?a=1&b=2"]
        server = self._server(
            lambda q: (argv, {}, f"path:{script}"),
            spawn_fn=lambda argv, extra_env=None: spawn_detached(
                argv, extra_env=extra_env, base_env={}, popen_fn=popen),
        )
        res = _call_tool(server, "kessel_launch",
                         {"app": "weird", "inspect_after": False})
        self.assertTrue(res["isError"])
        body = json.loads(res["content"][0]["text"])
        self.assertEqual(body["code"], "launch_failed")
        self.assertIn("metacharacter", body["message"].lower())
        self.assertEqual(calls, [])


class FakeLaunchDriver(StdioMockDriver):
    """A screen where the spawned process exits and another PID's window arrives (UWP/AppFrameHost)."""

    def __init__(self, arrival: Window, polls: int = 1) -> None:
        super().__init__([], [])
        self.arrival, self.polls_left, self.spawned = arrival, polls, False

    def list_windows(self):
        if self.spawned:
            if self.polls_left > 0:
                self.polls_left -= 1
            elif self.arrival not in self.windows:
                self.windows.append(self.arrival)
        return list(self.windows)


def calc_frame_window(title: str = "Calculadora", app: str = "applicationframehost") -> Window:
    return Window("0xcalc", 9876, app, title, workspace="", focused=False, on_screen=True, rect=RECT)


class WindowsWindowBindingTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(launch, "_is_windows", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_runner_launch_binds_localized_uwp_window_from_another_pid(self):
        driver = FakeLaunchDriver(calc_frame_window())
        spawned = []

        def spawn(argv, *, extra_env=None):
            driver.spawned = True
            spawned.append(argv)
            return 4000  # explorer.exe PID: exits right after handing off to the Store app

        runner = MtpRunner(
            KesselEngine(driver), perception=FakePerception(),
            sleep_fn=lambda _: None, clock_fn=lambda: 0.0,
            resolve_launch=lambda q: ([r"C:\Windows\explorer.exe", rf"shell:AppsFolder\{CALC_ID}"],
                                      {}, f"startapp:{CALC_ID}"),
            spawn_fn=spawn,
        )
        out = runner.run([{"op": "launch", "app": "calc", "wait_ready": False, "settle_ms": 0,
                           "wait_seconds": 5}])
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["window"]["id"], "0xcalc")
        self.assertEqual(out["window"]["title"], "Calculadora")
        self.assertEqual(spawned, [[r"C:\Windows\explorer.exe", rf"shell:AppsFolder\{CALC_ID}"]])

    def test_server_launch_binds_spanish_notepad_title_for_english_query(self):
        arrival = Window("0xnote", 5555, "applicationframehost", "Bloc de notas - sin título",
                         workspace="", focused=False, on_screen=True, rect=RECT)
        driver = FakeLaunchDriver(arrival)
        spawned = []

        def spawn(argv, extra_env=None):
            driver.spawned = True
            spawned.append(argv)
            return 4001

        server = server_mod.McpServer(
            KesselEngine(driver), sleep_fn=lambda _: None, clock_fn=lambda: 0.0,
            resolve_launch=lambda q: ([r"C:\Windows\explorer.exe", rf"shell:AppsFolder\{NOTEPAD_ID}"],
                                      {}, f"startapp:{NOTEPAD_ID}"),
            spawn_fn=spawn,
        )
        res = _call_tool(server, "kessel_launch", {"app": "notepad", "inspect_after": False,
                                                   "settle_ms": 0, "wait_seconds": 5})
        self.assertFalse(res["isError"], res)
        text = res["content"][0]["text"]
        self.assertIn('"id":"0xnote"', text)
        self.assertIn("Bloc de notas", text)
        self.assertEqual(len(spawned), 1)

    def test_window_matching_accepts_bilingual_titles_without_pid(self):
        for query, title in (
            ("calc", "Calculadora"), ("calculator", "Calculadora"), ("calculadora", "Calculadora"),
            ("notepad", "Bloc de notas"), ("bloc de notas", "Bloc de notas"),
            ("explorer", "File Explorer"), ("explorador de archivos", "File Explorer"),
            ("paint", "Paint"), ("mspaint", "Paint"),
            ("edge", "Microsoft Edge"), ("msedge", "Microsoft Edge"),
            ("vscode", "Visual Studio Code"), ("code", "Visual Studio Code"),
        ):
            win = Window("0x1", 42, "applicationframehost", title, rect=RECT)
            self.assertTrue(windows_alias_match(query, title), (query, title))
            self.assertIs(runner_mod._match_app_window([win], query), win, (query, title))
            self.assertIs(server_mod._match_app_window([win], query), win, (query, title))
        self.assertIsNone(runner_mod._match_app_window([calc_frame_window(title="Settings")], "calc"))
        self.assertIsNone(server_mod._match_app_window([calc_frame_window(title="Settings")], "calc"))

    def test_match_prefers_visible_frame_over_hidden_uwp_content_window(self):
        hidden_content = Window("0xcontent", 555, "calculatorapp", "Calculadora", workspace="other",
                                focused=False, on_screen=False, rect=RECT)
        visible_frame = calc_frame_window()
        visible_frame = Window(visible_frame.id, visible_frame.pid, "applicationframehost", "Calculadora",
                               workspace="", focused=False, on_screen=True, rect=RECT)
        for matcher in (runner_mod._match_app_window, server_mod._match_app_window):
            self.assertIs(matcher([hidden_content, visible_frame], "calc"), visible_frame)
            self.assertIs(matcher([visible_frame, hidden_content], "calculator"), visible_frame)


class AliasMatchingSafetyTest(unittest.TestCase):
    def test_windows_alias_matching_is_only_applied_on_windows(self):
        win = Window("0xcalc", 123, "applicationframehost", "Calculadora", rect=RECT)
        with mock.patch.object(launch, "_is_windows", return_value=False):
            for matcher in (runner_mod._match_app_window, server_mod._match_app_window):
                self.assertIsNone(matcher([win], "calc"))
                self.assertIsNone(matcher([win], "calculator", allow_title_substring=True))

    def test_title_alias_requires_whole_title_or_last_separator_segment_to_match(self):
        with mock.patch.object(launch, "_is_windows", return_value=True):
            self.assertFalse(windows_alias_match("code", "OpenCode"))
            self.assertFalse(windows_alias_match("code", "Source code - Microsoft Edge"))
            self.assertFalse(windows_alias_match("edge", "Knowledge base - Notepad"))
            self.assertFalse(windows_alias_match("calc", "calculatorapp"))
            self.assertTrue(windows_alias_match("code", "main.py - Visual Studio Code"))
            self.assertTrue(windows_alias_match("edge", "Knowledge base - Microsoft Edge"))
            self.assertTrue(windows_alias_match("notepad", "Sin título: Bloc de notas"))
            self.assertTrue(windows_alias_match("notepad", "Bloc de notas"))

    def test_wrong_windows_are_never_bound_even_with_title_substring(self):
        wrong_code = Window("0xa", 1, "opencode", "OpenCode", rect=RECT)
        wrong_code2 = Window("0xb", 2, "msedge", "Source code - Microsoft Edge", rect=RECT)
        wrong_edge = Window("0xc", 3, "notepad", "Knowledge base - Notepad", rect=RECT)
        with mock.patch.object(launch, "_is_windows", return_value=True):
            for matcher in (runner_mod._match_app_window, server_mod._match_app_window):
                for allow in (False, True):
                    self.assertIsNone(matcher([wrong_code], "code", allow_title_substring=allow))
                    self.assertIsNone(matcher([wrong_code2], "code", allow_title_substring=allow))
                    self.assertIsNone(matcher([wrong_edge], "edge", allow_title_substring=allow))
                right = Window("0xd", 4, "code", "main.py - Visual Studio Code", rect=RECT)
                self.assertIs(matcher([wrong_code, right], "code"), right)

    def test_start_app_and_shortcut_resolution_does_not_use_raw_substrings(self):
        apps = [
            StartApp("Knowledge Center", "Knowledge.Center!App"),
            StartApp("OpenCode", "OpenCode.App!App"),
            StartApp("Barcode tool", "Barcode.Tool!App"),
        ]
        with self.assertRaises(FileNotFoundError):
            resolve_win("edge", make_sources(start_apps=apps))
        with self.assertRaises(FileNotFoundError):
            resolve_win("code", make_sources(start_apps=apps))

        fs = FakeFS()
        kc = fs.add_file(r"C:\Tools\Knowledge Center\app.exe")
        oc = fs.add_file(r"C:\Tools\OpenCode\app.exe")
        bc = fs.add_file(r"C:\Tools\Barcode tool\app.exe")
        shortcuts = [
            Shortcut("Knowledge Center", target=kc),
            Shortcut("OpenCode", target=oc),
            Shortcut("Barcode tool", target=bc),
        ]
        with self.assertRaises(FileNotFoundError):
            resolve_win("edge", make_sources(fs, shortcuts=shortcuts))
        with self.assertRaises(FileNotFoundError):
            resolve_win("code", make_sources(fs, shortcuts=shortcuts))


class WindowsScriptExeResolutionSafetyTest(unittest.TestCase):
    INTERPRETERS = (
        "cmd", "powershell", "pwsh", "python", "pythonw", "py",
        "node", "wscript", "cscript", "mshta", "java", "perl", "bash",
    )
    GRAPHICAL_LAUNCHERS = ("code", "code-insiders", "codium", "cursor", "windsurf")

    def test_launcher_wrapping_a_different_exe_is_not_rewritten(self):
        wrappers = (
            r'"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe" -File "%~dp0t.ps1" %*',
            r'"C:\Tools\python.exe" -c "import sys" %*',
            r'"C:\Tools\node.exe" -e "console.log(1)" %*',
            r'"C:\Windows\System32\cmd.exe" /c "%~dp0t.cmd" %*',
        )
        for line in wrappers:
            fs = FakeFS()
            script = fs.add_file(r"C:\Tools\code.cmd", "@echo off\r\n" + line + "\r\n")
            for inner in re.findall(r'"([^"\r\n]*?\.exe)"', line, re.IGNORECASE):
                fs.add_file(inner)
            sources = make_sources(fs, env={"PATH": r"C:\Tools"})
            with self.subTest(line=line):
                argv, _, _ = resolve_win("code", sources, extra_args=["safe"])
                self.assertEqual(ntpath.basename(argv[0]).lower(), "cmd.exe")
                self.assertIn("/c", argv)
                self.assertIn(script, argv)
                with self.assertRaises(ValueError):
                    resolve_win("code", sources, extra_args=["a&echo.>marca"])

    def test_known_graphical_launcher_shims_resolve_to_same_named_exe(self):
        for stem in self.GRAPHICAL_LAUNCHERS:
            fs = FakeFS()
            app_dir = rf"C:\Apps\{stem}"
            exe = fs.add_file(rf"{app_dir}\{stem.capitalize()}.EXE")
            script = fs.add_file(
                rf"{app_dir}\bin\{stem}.CMD",
                f'@echo off\r\n"%~dp0..\\{stem}.exe" %*\r\n',
            )
            sources = make_sources(fs, env={"PATH": ntpath.dirname(script)})
            with self.subTest(stem=stem):
                argv, _, _ = resolve_win(stem, sources, extra_args=["safe"])
                self.assertEqual(argv, [exe, "safe"])

    def test_unknown_script_with_matching_sibling_exe_is_not_rewritten(self):
        for stem in ("tool", "py", "perl", "bash"):
            fs = FakeFS()
            fs.add_file(rf"C:\Tools\{stem}.exe")
            script = fs.add_file(
                rf"C:\Tools\{stem}.cmd",
                f'@echo off\r\n"%~dp0{stem}.exe" %*\r\n',
            )
            sources = make_sources(fs, env={"PATH": r"C:\Tools"})
            with self.subTest(stem=stem):
                argv, _, _ = resolve_win(script, sources, extra_args=["safe"])
                self.assertEqual(ntpath.basename(argv[0]).lower(), "cmd.exe")
                self.assertIn(script, argv)
                with self.assertRaises(ValueError):
                    resolve_win(script, sources, extra_args=["a&echo.>marca"])

    def test_interpreter_named_script_is_not_rewritten_to_its_exe(self):
        for stem in self.INTERPRETERS:
            fs = FakeFS()
            fs.add_file(rf"C:\Tools\{stem}.exe")
            script = fs.add_file(rf"C:\Tools\{stem}.cmd", f'@echo off\r\n"%~dp0{stem}.exe" %*\r\n')
            sources = make_sources(fs, env={"PATH": r"C:\Tools"})
            with self.subTest(stem=stem):
                argv, _, _ = resolve_win(script, sources, extra_args=["safe"])
                self.assertEqual(ntpath.basename(argv[0]).lower(), "cmd.exe")
                self.assertIn(script, argv)

    def test_script_quoting_same_stem_exe_still_resolves_case_insensitively(self):
        fs = FakeFS()
        script = fs.add_file(
            r"C:\Tools\code.cmd",
            '@echo off\r\n"C:\\Other\\Deep\\Code.exe" "%~dp0..\\resources\\app\\out\\cli.js" %*\r\n',
        )
        exe = fs.add_file(r"C:\Other\Deep\Code.exe")
        sources = make_sources(fs, env={"PATH": r"C:\Tools"})
        argv, _, _ = resolve_win("code", sources, extra_args=["a&b"])
        self.assertEqual(argv, [exe, "a&b"])
        self.assertNotIn(script, argv)


class ScriptExeOsResolutionSafetyTest(unittest.TestCase):
    INTERPRETERS = WindowsScriptExeResolutionSafetyTest.INTERPRETERS
    GRAPHICAL_LAUNCHERS = WindowsScriptExeResolutionSafetyTest.GRAPHICAL_LAUNCHERS

    def test_os_resolver_does_not_rewrite_launcher_to_different_exe_in_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "deep" / "powershell.exe"
            target.parent.mkdir()
            target.write_bytes(b"exe")
            script = root / "code.cmd"
            script.write_text(f'@echo off\r\n"{target}" -File t.ps1 %*\r\n', encoding="utf-8")
            self.assertIsNone(launch._resolve_script_exe_os(str(script)))

    def test_os_resolver_refuses_interpreter_named_script_with_sibling_exe(self):
        for stem in self.INTERPRETERS:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / f"{stem}.exe").write_bytes(b"exe")
                script = root / f"{stem}.cmd"
                script.write_text(
                    f'@echo off\r\n"%~dp0{stem}.exe" %*\r\n', encoding="utf-8")
                with self.subTest(stem=stem):
                    self.assertIsNone(launch._resolve_script_exe_os(str(script)))

    def test_os_resolver_refuses_unknown_script_with_sibling_exe(self):
        for stem in ("tool", "py", "perl", "bash"):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / f"{stem}.exe").write_bytes(b"exe")
                script = root / f"{stem}.cmd"
                script.write_text(
                    f'@echo off\r\n"%~dp0{stem}.exe" %*\r\n', encoding="utf-8")
                with self.subTest(stem=stem):
                    self.assertIsNone(launch._resolve_script_exe_os(str(script)))

    def test_os_resolver_recognizes_known_graphical_launchers_case_insensitively(self):
        for stem in self.GRAPHICAL_LAUNCHERS:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / f"{stem.upper()}.EXE").write_bytes(b"exe")
                script = root / f"{stem.capitalize()}.CMD"
                script.write_text("@echo off\r\n", encoding="utf-8")
                with self.subTest(stem=stem):
                    resolved = launch._resolve_script_exe_os(str(script))
                    self.assertIsNotNone(resolved)
                    self.assertEqual(Path(resolved).name.casefold(), f"{stem}.exe")
                    self.assertEqual(os.path.dirname(resolved), str(root))

    def test_os_resolver_still_matches_same_stem_exe_in_script(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script_dir, work_dir = root / "scripts" / "deep", root / "work"
            script_dir.mkdir(parents=True)
            work_dir.mkdir()
            (work_dir / "Cursor.exe").write_bytes(b"exe")
            script = script_dir / "cursor.cmd"
            script.write_text('@echo off\r\n"Cursor.exe" %*\r\n', encoding="utf-8")
            old_cwd = os.getcwd()
            os.chdir(work_dir)
            try:
                self.assertEqual(launch._resolve_script_exe_os(str(script)), "Cursor.exe")
            finally:
                os.chdir(old_cwd)


if __name__ == "__main__":
    unittest.main()
