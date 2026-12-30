"""install.ps1 stays in step with the Python side, plus the Windows pieces it relies on."""

from __future__ import annotations

import importlib.util
import re
from argparse import ArgumentParser, Namespace
from pathlib import Path

from kessel.cli import setup_cmd, uninstall_cmd
from kessel.core import hooks
from kessel.core.types import Rect

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = (ROOT / "install.ps1").read_text(encoding="utf-8-sig")


def _install_py():
    spec = importlib.util.spec_from_file_location("kessel_install_script", ROOT / "install.py")
    module = importlib.util.module_from_spec(spec)
    import sys

    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_powershell_files_keep_the_bom():
    # Windows PowerShell 5.1 reads BOM-less files as ANSI, which garbles the Spanish strings.
    for path in (ROOT / "install.ps1", ROOT / "kessel/adapters/windows/tray.ps1"):
        assert path.read_bytes().startswith(b"\xef\xbb\xbf"), path


def test_ocr_language_names_match_install_py():
    block = SCRIPT.split("$OcrNames = @{}", 1)[1].split(").Split(", 1)[0]
    names = dict(pair.split(":") for pair in "".join(re.findall(r'"([^"]*)"', block)).split())
    assert names == _install_py().OCR_LANG_NAMES


def test_harness_names_match_setup():
    line = re.search(r"\$HarnessNames = @\(([^)]*)\)", SCRIPT).group(1)
    assert tuple(re.findall(r'"(\w+)"', line)) == setup_cmd.HARNESSES


def test_setup_no_deps_skips_the_dependency_step(tmp_path, monkeypatch):
    parser = ArgumentParser()
    setup_cmd.add_arguments(parser)
    called = []
    monkeypatch.setattr(setup_cmd, "handle_deps", lambda *a, **k: called.append(1) or 0)
    monkeypatch.setattr(setup_cmd, "detect_harnesses", lambda ctx: [])
    ctx = setup_cmd.Context(home=tmp_path, config_home=tmp_path / ".config", env={})
    assert setup_cmd.run_setup(parser.parse_args(["--no-deps"]), ctx) == 0
    assert not called


def test_windows_events_go_to_the_tray(monkeypatch):
    sent = []
    monkeypatch.setattr(hooks, "_is_windows", lambda platform=None: True)
    monkeypatch.setattr(hooks, "_send_to_windows_tray", lambda data: sent.append(data) or True)
    monkeypatch.delenv("KESSEL_OVERLAY", raising=False)
    monkeypatch.delenv("KESSEL_OVERLAY_SOCK", raising=False)
    assert hooks.emit_overlay_socket(Rect(1, 2, 3, 4), "click", "OK")
    assert b'"label":"OK"' in sent[0]
    monkeypatch.setenv("KESSEL_OVERLAY", "0")
    assert not hooks.emit_overlay_socket(Rect(1, 2, 3, 4), "click", "OK")
    assert len(sent) == 1


def test_locked_venv_is_removed_after_exit(tmp_path, monkeypatch):
    venv = tmp_path / "venv"
    venv.mkdir()
    later = []
    monkeypatch.setattr(uninstall_cmd.shutil, "rmtree", lambda *a, **k: None)  # python.exe still locked
    monkeypatch.setattr(uninstall_cmd.setup_cmd, "is_windows", lambda *a: True)
    monkeypatch.setattr(uninstall_cmd.sys, "prefix", str(venv))
    monkeypatch.setattr(uninstall_cmd, "_remove_after_exit", later.append)
    uninstall_cmd._remove("venv", venv, tree=True).fn()
    assert later == [venv]


def test_custom_datadir_is_only_removed_when_it_looks_like_kessel():
    assert ".kessel-install" in SCRIPT
    assert "function Test-KesselDataDir" in SCRIPT
    assert "function Test-ProtectedPath" in SCRIPT
    assert r"venv\pyvenv.cfg" in SCRIPT
    assert r"venv\Scripts\kessel.exe" in SCRIPT
    assert SCRIPT.count("Test-KesselDataDir $DataDir") >= 2
    assert "Test-ProtectedPath $leftover" in SCRIPT
    assert "not a Kessel folder" in SCRIPT


def test_user_path_roundtrips_through_the_registry_without_expanding():
    assert "DoNotExpandEnvironmentNames" in SCRIPT
    assert '[Environment]::SetEnvironmentVariable("Path"' not in SCRIPT
    assert '[Environment]::GetEnvironmentVariable("Path"' not in SCRIPT
    assert "RegistryValueKind" in SCRIPT and "ExpandString" in SCRIPT


def test_elevated_ocr_download_writes_straight_into_tessdata():
    block = SCRIPT.split("tessdata_fast", 1)[1].split("$source = Get-SourceDir", 1)[0]
    assert "$env:TEMP" not in block
    assert "Save-Url $url $data" in block
    assert "DownloadFile" in block
    assert "EncodedCommand" in block


def test_custom_zip_url_must_be_https_or_loopback():
    body = SCRIPT.split("function Get-ZipUrl", 1)[1].split("\n}", 1)[0]
    assert "KESSEL_ZIP_URL" in body
    assert "https://" in body and "http://localhost" in body and r"127\.0\.0\.1" in body
    assert "throw" in body


def test_runs_inside_compares_path_components(tmp_path, monkeypatch):
    kessel = tmp_path / "kessel"
    other = tmp_path / "kessel2"
    monkeypatch.setattr(uninstall_cmd.sys, "prefix", str(other / "venv"))
    assert not uninstall_cmd._runs_inside(kessel)
    monkeypatch.setattr(uninstall_cmd.sys, "prefix", str(kessel / "venv"))
    assert uninstall_cmd._runs_inside(kessel)
    assert uninstall_cmd._runs_inside(kessel / "venv")
    assert not uninstall_cmd._runs_inside(kessel / "venv2")
