"""Phase 1B: Windows paths, Edge/Chromium binary discovery, and dedicated-profile safety (fakes).

All platform/environment inputs are injected so these tests run on Linux and Windows.
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from kessel.core import cdp, engram, hooks
from kessel.core.cdp import CdpConfig, CdpSecurityError


def touch(root: Path, *parts: str) -> str:
    path = root.joinpath(*parts)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("", encoding="utf-8")
    return str(path)


class WindowsPathTests(unittest.TestCase):
    def test_engram_windows_default_is_under_localappdata(self) -> None:
        env = {"LOCALAPPDATA": r"C:\Users\u\AppData\Local"}
        path = engram.default_db_path(env=env, platform="win32")
        self.assertEqual(str(path), r"C:\Users\u\AppData\Local\kessel\engram.db")

    def test_engram_windows_fallback_uses_profile_localappdata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            env = {"USERPROFILE": str(home), "HOME": str(home)}
            path = engram.default_db_path(env=env, platform="win32")
            self.assertEqual(path, home / "AppData" / "Local" / "kessel" / "engram.db")

    def test_engram_env_override_wins_on_windows_and_linux(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "custom.db")
            for platform_name in ("win32", "linux"):
                env = {"KESSEL_ENGRAM_DB": db, "LOCALAPPDATA": os.path.join(tmp, "local")}
                self.assertEqual(engram.default_db_path(env=env, platform=platform_name), Path(db))
                with mock.patch.dict(os.environ, env):
                    store = engram.EngramStore(env=env, platform=platform_name)
                    self.assertTrue(store.enabled)
                    self.assertTrue(Path(db).exists())
                    store.close()
                    Path(db).unlink(missing_ok=True)

    def test_engram_store_injects_env_and_platform(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            local = Path(tmp) / "Local"
            store = engram.EngramStore(env={"LOCALAPPDATA": str(local)}, platform="win32")
            try:
                self.assertTrue(store.enabled)
                self.assertTrue((local / "kessel" / "engram.db").exists())
            finally:
                store.close()

    def test_cdp_windows_config_and_profile_paths(self) -> None:
        env = {
            "APPDATA": r"C:\Users\u\AppData\Roaming",
            "LOCALAPPDATA": r"C:\Users\u\AppData\Local",
        }
        self.assertEqual(
            str(cdp.default_config_path(env=env, platform="win32")),
            r"C:\Users\u\AppData\Roaming\kessel\cdp.json",
        )
        self.assertEqual(
            cdp._default_profile_dir(env=env, platform="win32"),
            r"C:\Users\u\AppData\Local\kessel\brave-cdp-profile",
        )

    def test_cdp_windows_fallback_uses_userprofile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            env = {"USERPROFILE": str(home), "HOME": str(home)}
            self.assertEqual(
                cdp.default_config_path(env=env, platform="win32"),
                home / "AppData" / "Roaming" / "kessel" / "cdp.json",
            )
            self.assertEqual(
                Path(cdp._default_profile_dir(env=env, platform="win32")),
                home / "AppData" / "Local" / "kessel" / "brave-cdp-profile",
            )

    def test_cdp_env_override_and_linux_paths_still_work(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            override = os.path.join(tmp, "override.json")
            self.assertEqual(
                cdp.default_config_path(env={"KESSEL_CDP_CONFIG": override}, platform="win32"),
                Path(override),
            )
            linux_env = {
                "HOME": tmp,
                "XDG_CONFIG_HOME": os.path.join(tmp, "xc"),
                "XDG_DATA_HOME": os.path.join(tmp, "xd"),
            }
            self.assertEqual(
                cdp.default_config_path(env=linux_env, platform="linux"),
                Path(tmp) / "xc" / "kessel" / "cdp.json",
            )
            self.assertEqual(
                cdp._default_profile_dir(env=linux_env, platform="linux"),
                str(Path(tmp) / "xd" / "kessel" / "brave-cdp-profile"),
            )

    def test_hooks_overlay_disabled_on_windows(self) -> None:
        self.assertEqual(
            hooks.default_overlay_socket_path(
                env={"XDG_RUNTIME_DIR": "/run/user/1000"}, platform="win32"
            ),
            "",
        )
        self.assertEqual(
            hooks.default_overlay_socket_path(
                env={"XDG_RUNTIME_DIR": "/run/user/1000"}, platform="linux"
            ),
            "/run/user/1000/kessel-overlay.sock",
        )


class EdgeBrowserTests(unittest.TestCase):
    def test_edge_binary_names(self) -> None:
        self.assertEqual(
            set(cdp._BROWSER_BINARIES["edge"]),
            {"msedge", "msedge.exe", "microsoft-edge", "microsoft-edge-stable"},
        )
        for alias in ("msedge", "msedge.exe", "microsoft-edge", "microsoft-edge-stable"):
            with self.subTest(alias=alias):
                found = cdp.resolve_browser_binary(
                    "edge",
                    platform="win32",
                    env={},
                    which=lambda name, a=alias: r"C:\Edge\msedge.exe" if name == a else None,
                    isfile=lambda _p: False,
                )
                self.assertEqual(found, r"C:\Edge\msedge.exe")

    def test_windows_searches_standard_paths_for_edge_chrome_brave_vivaldi_chromium(self) -> None:
        cases = (
            ("edge", ("Microsoft", "Edge", "Application", "msedge.exe"), "pf"),
            ("chrome", ("Google", "Chrome", "Application", "chrome.exe"), "pfx"),
            ("brave", ("BraveSoftware", "Brave-Browser", "Application", "brave.exe"), "local"),
            ("vivaldi", ("Vivaldi", "Application", "vivaldi.exe"), "local"),
            ("chromium", ("Chromium", "Application", "chrome.exe"), "pf"),
        )
        for browser, rel, root_key in cases:
            with self.subTest(browser=browser), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                roots = {
                    "pf": base / "Program Files",
                    "pfx": base / "Program Files (x86)",
                    "local": base / "LocalAppData",
                }
                expected = touch(roots[root_key], *rel)
                env = {
                    "PROGRAMFILES": str(roots["pf"]),
                    "PROGRAMFILES(X86)": str(roots["pfx"]),
                    "LOCALAPPDATA": str(roots["local"]),
                }
                found = cdp.resolve_browser_binary(
                    browser, env=env, platform="win32", which=lambda _n: None
                )
                self.assertEqual(found, expected)

    def test_edge_found_in_each_windows_root(self) -> None:
        for key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            with self.subTest(root=key), tempfile.TemporaryDirectory() as tmp:
                roots = {
                    "PROGRAMFILES": Path(tmp) / "PF",
                    "PROGRAMFILES(X86)": Path(tmp) / "PFX",
                    "LOCALAPPDATA": Path(tmp) / "LAD",
                }
                expected = touch(
                    roots[key], "Microsoft", "Edge", "Application", "msedge.exe"
                )
                env = {k: str(v) for k, v in roots.items()}
                self.assertEqual(
                    cdp.resolve_browser_binary(
                        "edge", env=env, platform="win32", which=lambda _n: None
                    ),
                    expected,
                )

    def test_default_browser_on_windows_falls_back_to_installed_edge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            roots = {
                "PROGRAMFILES": base / "PF",
                "PROGRAMFILES(X86)": base / "PFX",
                "LOCALAPPDATA": base / "LAD",
            }
            touch(roots["PROGRAMFILES(X86)"], "Microsoft", "Edge", "Application", "msedge.exe")
            env = {k: str(v) for k, v in roots.items()}
            self.assertEqual(
                cdp._default_browser(env=env, platform="win32", which=lambda _n: None),
                "edge",
            )
            touch(
                roots["LOCALAPPDATA"],
                "BraveSoftware",
                "Brave-Browser",
                "Application",
                "brave.exe",
            )
            self.assertEqual(
                cdp._default_browser(env=env, platform="win32", which=lambda _n: None),
                "brave",
            )

    def test_linux_default_browser_stays_brave(self) -> None:
        self.assertEqual(cdp._default_browser(env={}, platform="linux"), "brave")

    def test_load_config_uses_edge_default_on_windows_when_brave_absent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            pf, pfx, local = base / "PF", base / "PFX", base / "LAD"
            touch(pfx, "Microsoft", "Edge", "Application", "msedge.exe")
            env = {
                "PROGRAMFILES": str(pf),
                "PROGRAMFILES(X86)": str(pfx),
                "LOCALAPPDATA": str(local),
                "APPDATA": str(base / "Roaming"),
            }
            cfg = cdp.load_cdp_config(base / "missing.json", env=env, platform="win32")
            self.assertEqual(cfg.browser, "edge")
            self.assertEqual(
                cfg.profile_dir,
                str(local / "kessel" / "brave-cdp-profile"),
            )


class WindowsCdpLaunchSafetyTests(unittest.TestCase):
    def test_windows_personal_profiles_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            local = Path(tmp) / "Local"
            env = {"LOCALAPPDATA": str(local)}
            bad = [
                local / "Microsoft" / "Edge" / "User Data" / "Default",
                local / "Google" / "Chrome" / "User Data" / "Default",
                local / "BraveSoftware" / "Brave-Browser" / "User Data" / "Default",
                local / "Chromium" / "User Data" / "Default",
                local / "Vivaldi" / "User Data" / "Default",
            ]
            for path in bad:
                with self.subTest(path=str(path)), self.assertRaises(CdpSecurityError):
                    cdp.validate_profile_dir(path, env=env, platform="win32")

    def test_windows_launch_uses_detached_flags_and_dedicated_profile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "isolated-profile"
            cfg = CdpConfig(
                enabled=True,
                port=45999,
                profile_dir=str(profile),
                browser="edge",
            )
            fake = mock.Mock(pid=4321)
            with mock.patch.object(cdp, "_is_reachable", return_value=False), \
                    mock.patch.object(
                        cdp,
                        "resolve_browser_binary",
                        return_value=r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
                    ), \
                    mock.patch.object(cdp, "needs_basic_password_store", return_value=False), \
                    mock.patch.object(cdp.subprocess, "Popen", return_value=fake) as popen:
                res = cdp.launch_cdp_browser(
                    cfg,
                    url="about:blank",
                    env={"LOCALAPPDATA": str(Path(tmp) / "Local")},
                    platform="win32",
                )
            self.assertTrue(res["ok"], res)
            self.assertTrue(res["spawned"])
            self.assertEqual(res["pid"], 4321)
            argv = res["argv"]
            self.assertIn(f"--user-data-dir={profile.resolve()}", argv)
            kwargs = popen.call_args.kwargs
            self.assertEqual(kwargs["creationflags"], 0x8 | 0x200)
            self.assertNotIn("start_new_session", kwargs)
            self.assertNotIn("--password-store=basic", argv)

    def test_windows_launch_rejects_personal_profile_before_spawning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            local = Path(tmp) / "Local"
            personal = local / "Microsoft" / "Edge" / "User Data"
            cfg = CdpConfig(enabled=True, profile_dir=str(personal), browser="edge")
            with mock.patch.object(cdp, "_is_reachable", return_value=False), \
                    mock.patch.object(cdp.subprocess, "Popen") as popen:
                with self.assertRaises(CdpSecurityError):
                    cdp.launch_cdp_browser(
                        cfg,
                        env={"LOCALAPPDATA": str(local)},
                        platform="win32",
                    )
            popen.assert_not_called()

    def test_windows_process_matching_handles_quoted_command_lines(self) -> None:
        profile = Path(r"C:\Users\Some User\AppData\Local\kessel\brave-cdp-profile")
        procs = [
            (10, f'"C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe" '
                 f'"--user-data-dir={profile}" --remote-debugging-port=9222'),
            (11, '"C:\\Program Files\\msedge.exe" "--user-data-dir=C:\\Other\\Prof"'),
            (12, '"C:\\Program Files\\msedge.exe" --user-data-dir '
                 f'"{profile}"'),
        ]
        self.assertEqual(
            cdp.isolated_browser_pids(
                profile, platform="win32", processes=lambda: procs
            ),
            [10, 12],
        )


class WindowsCdpCmdShimInjectionTests(unittest.TestCase):
    def _launch(self, tmp: str, binary: str, *, url: str | None = None,
                profile_dir: str | None = None, spawn: bool = True, platform: str = "win32"):
        profile = profile_dir or str(Path(tmp) / "isolated-profile")
        cfg = CdpConfig(enabled=True, port=9333, profile_dir=profile, browser="brave")
        fake = mock.Mock(pid=4321)
        with mock.patch.object(cdp, "_is_reachable", return_value=False), \
                mock.patch.object(cdp, "resolve_browser_binary", return_value=binary), \
                mock.patch.object(cdp, "needs_basic_password_store", return_value=False), \
                mock.patch.object(cdp.subprocess, "Popen", return_value=fake) as popen:
            res = cdp.launch_cdp_browser(
                cfg,
                url=url,
                spawn=spawn,
                env={"LOCALAPPDATA": str(Path(tmp) / "Local")},
                platform=platform,
            )
        return res, popen

    def test_windows_cmd_or_bat_browser_refuses_url_metacharacters(self):
        shims = [
            r"C:\Tools\brave.cmd",
            r"C:\Tools\brave.CMD",
            r"C:\Tools\brave.bat",
            r"C:\Tools\brave.cmd.",
            r"C:\Tools\brave.cmd ",
            r"C:\Tools\brave.cmd . .",
        ]
        for binary in shims:
            with tempfile.TemporaryDirectory() as tmp:
                with self.subTest(binary=binary):
                    res, popen = self._launch(
                        tmp, binary, url="http://127.0.0.1/?a=1&echo.>marca")
                self.assertFalse(res["ok"], res)
                self.assertEqual(res["code"], "spawn_failed")
                self.assertIn("metacharacter", res["message"].lower())
                popen.assert_not_called()

    def test_windows_weird_cmd_path_forms_refuse_url_metacharacters(self):
        for binary in (
            r"C:\d\weird.cmd\.",
            "C:\\d\\weird.cmd/.",
            r"C:\d\weird.cmd\x\..",
        ):
            with tempfile.TemporaryDirectory() as tmp:
                with self.subTest(binary=binary):
                    res, popen = self._launch(
                        tmp, binary, url="http://127.0.0.1/?a=1&echo.>marca")
                self.assertFalse(res["ok"], res)
                self.assertEqual(res["code"], "spawn_failed")
                self.assertIn("metacharacter", res["message"].lower())
                popen.assert_not_called()

    def test_windows_exe_browser_still_accepts_ampersand_url(self):
        with tempfile.TemporaryDirectory() as tmp:
            res, popen = self._launch(
                tmp, r"C:\Tools\brave.exe", url="http://127.0.0.1/?a=1&echo.>marca")
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["spawned"])
        self.assertEqual(res["pid"], 4321)
        popen.assert_called_once()

    def test_windows_cmd_browser_refuses_each_url_or_argument_metacharacter(self):
        for ch in '&|<>^%!"\r\n':
            with tempfile.TemporaryDirectory() as tmp:
                with self.subTest(ch=ch):
                    res, popen = self._launch(
                        tmp, r"C:\Tools\brave.cmd", url=f"http://127.0.0.1/?a=1{ch}echo.>marca")
                self.assertFalse(res["ok"], res)
                self.assertIn("metacharacter", res["message"].lower())
                popen.assert_not_called()

    def test_windows_cmd_browser_refuses_metacharacter_in_binary_or_profile_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            res, popen = self._launch(tmp, r"C:\Tools A&B\brave.cmd", url="http://127.0.0.1/")
            self.assertFalse(res["ok"], res)
            self.assertIn("metacharacter", res["message"].lower())
            popen.assert_not_called()
        with tempfile.TemporaryDirectory() as tmp:
            profile = str(Path(tmp) / "Prof&ile")
            res, popen = self._launch(
                tmp, r"C:\Tools\brave.cmd", url="http://127.0.0.1/", profile_dir=profile)
            self.assertFalse(res["ok"], res)
            self.assertIn("metacharacter", res["message"].lower())
            popen.assert_not_called()

    def test_windows_cmd_browser_with_safe_arguments_still_launches(self):
        for binary in (r"C:\Tools\brave.cmd", r"C:\Tools\brave.cmd.", r"C:\Tools\brave.cmd "):
            with tempfile.TemporaryDirectory() as tmp:
                with self.subTest(binary=binary):
                    res, popen = self._launch(
                        tmp, binary, url="http://127.0.0.1/safe-path?x=1")
                self.assertTrue(res["ok"], res)
                self.assertTrue(res["spawned"])
                self.assertEqual(res["pid"], 4321)
                self.assertTrue(popen.called)

    def test_cmd_browser_refuses_even_when_spawn_is_false(self):
        with tempfile.TemporaryDirectory() as tmp:
            res, popen = self._launch(
                tmp, r"C:\Tools\brave.cmd",
                url="http://127.0.0.1/?a=1&echo.>marca", spawn=False)
        self.assertFalse(res["ok"], res)
        self.assertIn("metacharacter", res["message"].lower())
        popen.assert_not_called()

    def test_linux_cmd_named_binary_is_not_treated_as_windows_shim(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(cdp, "_is_reachable", return_value=False), \
                    mock.patch.object(cdp, "resolve_browser_binary", return_value="/tmp/brave.cmd"), \
                    mock.patch.object(cdp, "needs_basic_password_store", return_value=False), \
                    mock.patch.object(cdp.subprocess, "Popen", return_value=mock.Mock(pid=55)) as popen:
                res = cdp.launch_cdp_browser(
                    CdpConfig(enabled=True, port=9333,
                              profile_dir=str(Path(tmp) / "isolated-profile"),
                              browser="brave"),
                    url="http://127.0.0.1/?a=1&echo.>marca",
                    env={"HOME": tmp, "XDG_DATA_HOME": str(Path(tmp) / "data"),
                         "XDG_CONFIG_HOME": str(Path(tmp) / "config")},
                    platform="linux",
                )
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["spawned"])
        popen.assert_called_once()


class WindowsCdpUrlOptionGuardTests(unittest.TestCase):
    def _run(self, url: str, *, spawn: bool = False):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = CdpConfig(
                enabled=True,
                port=9333,
                profile_dir=str(Path(tmp) / "isolated-profile"),
                browser="brave",
            )
            with mock.patch.object(cdp, "_is_reachable", return_value=False), \
                    mock.patch.object(
                        cdp, "resolve_browser_binary",
                        return_value=r"C:\Program Files\Brave\brave.exe",
                    ), \
                    mock.patch.object(cdp, "needs_basic_password_store", return_value=False), \
                    mock.patch.object(
                        cdp.subprocess, "Popen", return_value=mock.Mock(pid=4321)
                    ) as popen:
                res = cdp.launch_cdp_browser(
                    cfg,
                    url=url,
                    spawn=spawn,
                    env={"LOCALAPPDATA": str(Path(tmp) / "Local")},
                    platform="win32",
                )
        return res, popen

    def test_windows_rejects_leading_slash_url_as_an_option(self) -> None:
        for bad in ("/gpu-launcher=1", "  /gpu-launcher=1", "  --user-data-dir=x"):
            with self.subTest(url=bad):
                with self.assertRaises(cdp.CdpError):
                    self._run(bad)

    def test_windows_strips_url_before_passing_to_argv(self) -> None:
        res, _ = self._run("  about:blank  ")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["argv"][-1], "about:blank")


if __name__ == "__main__":
    unittest.main()
