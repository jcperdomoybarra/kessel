"""Shared stdlib-only Windows path normalization used by launch and CDP."""

from __future__ import annotations

import unittest


class WindowsNormalizePathTest(unittest.TestCase):
    def test_strips_trailing_dots_and_spaces_from_each_component(self):
        from kessel.core.winpath import windows_normalize_path

        cases = {
            r"C:\Tools\weird.cmd.": r"C:\Tools\weird.cmd",
            r"C:\Tools\weird.cmd ": r"C:\Tools\weird.cmd",
            r"C:\Tools\weird.cmd . .": r"C:\Tools\weird.cmd",
            r"C:\Windows\System32\cmd.exe.": r"C:\Windows\System32\cmd.exe",
            r"C:\Tools.\weird.cmd.": r"C:\Tools\weird.cmd",
            r"C:/Tools/weird.cmd.": r"C:/Tools/weird.cmd",
            "weird.cmd.": "weird.cmd",
            "weird.cmd . .": "weird.cmd",
        }
        for raw, want in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(windows_normalize_path(raw), want)

    def test_preserves_dot_components_and_normalizes_any_prefix(self):
        from kessel.core.winpath import windows_normalize_path

        self.assertEqual(windows_normalize_path(r"C:\Tools\..\weird.cmd."), r"C:\Tools\..\weird.cmd")
        self.assertEqual(windows_normalize_path(r"C:\Tools\weird.cmd..."), r"C:\Tools\weird.cmd")
        self.assertEqual(windows_normalize_path(r"\\?\C:\Tools\weird.cmd."),
                         r"\\?\C:\Tools\weird.cmd")
        self.assertEqual(windows_normalize_path(r"\\.\C:\d\x.cmd."), r"\\.\C:\d\x.cmd")
        self.assertEqual(windows_normalize_path(r"\\.\C:\Windows\System32\cmd.exe."),
                         r"\\.\C:\Windows\System32\cmd.exe")

    def test_drive_prefix_is_not_an_ntfs_stream(self):
        from kessel.core.winpath import windows_normalize_path

        cases = {
            "C:x.cmd": "C:x.cmd",
            "C:x.cmd.": "C:x.cmd",
            "C:dir\\x.cmd.": "C:dir\\x.cmd",
            "C:x.cmd:stream": "C:x.cmd",
            "c:": "c:",
        }
        for raw, want in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(windows_normalize_path(raw), want)

    def test_strips_ntfs_stream_suffix_for_resolution(self):
        from kessel.core.winpath import windows_normalize_path

        self.assertEqual(windows_normalize_path(r"C:\Tools\weird.cmd::$DATA"), r"C:\Tools\weird.cmd")
        self.assertEqual(windows_normalize_path(r"C:\Tools\weird.cmd:stream"), r"C:\Tools\weird.cmd")

    def test_shared_cmd_metacharacter_set(self):
        from kessel.core.winpath import windows_cmd_unsafe_char

        for ch in '&|<>^%!"\r\n':
            with self.subTest(ch=ch):
                self.assertEqual(windows_cmd_unsafe_char(f"a{ch}b"), ch)
        for value in ("normal", "a b", r"C:\Program Files\app.cmd", "https://example.com/?a=1"):
            with self.subTest(value=value):
                self.assertEqual(windows_cmd_unsafe_char(value), "")

    def test_only_exe_or_com_without_stream_colon_is_a_direct_executable(self):
        from kessel.core.winpath import windows_is_direct_exe

        for path in (
            r"C:\Tools\app.exe",
            r"C:\Tools\APP.EXE",
            r"C:\Tools\app.exe.",
            r"C:\Tools\app.exe ",
            r"C:\Tools\app.exe . .",
            r"C:\Tools\tool.com",
            "C:/Tools/app.exe",
            "C:app.exe",
        ):
            with self.subTest(path=path):
                self.assertTrue(windows_is_direct_exe(path))
        for path in (
            "",
            r"C:\d\weird.cmd",
            r"C:\d\weird.cmd\.",
            r"C:\d\weird.cmd/.",
            r"C:\d\weird.cmd\x\..",
            "C:\\Tools\\app.exe\\",
            r"C:\Tools\app.exe\.",
            r"C:\Tools\app.exe\x\..",
            r"C:\Tools\app.exe:stream",
            r"C:\Tools\a:b.exe",
            r"C:\Tools\b.exe:$DATA",
        ):
            with self.subTest(path=path):
                self.assertFalse(windows_is_direct_exe(path))
