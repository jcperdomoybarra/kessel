"""``kessel setup`` warns about competing browser/desktop MCP servers already configured in a harness."""

from __future__ import annotations

import io
import json
from argparse import Namespace
from pathlib import Path

import pytest

from kessel.cli import setup_cmd as sc


def harness(tmp_path: Path, name: str) -> sc.Harness:
    home = tmp_path / "home"
    ctx = sc.Context(home=home, config_home=home / ".config", env={"HOME": str(home)}, platform="linux")
    return sc.harness_table(ctx)[name]


def write(h: sc.Harness, text: str) -> sc.Harness:
    h.config.parent.mkdir(parents=True, exist_ok=True)
    h.config.write_text(text)
    return h


def test_opencode_browse_by_name_and_enabled_flag(tmp_path):
    h = write(harness(tmp_path, "opencode"), json.dumps({"mcp": {
        "browse": {"type": "local", "command": ["x"], "enabled": True},
        "kessel": {"type": "local", "command": ["kessel", "serve-mcp"]},
        "playwright": {"type": "local", "command": ["npx", "@playwright/mcp"], "enabled": False},
        "docs": {"type": "remote", "url": "https://example.com/mcp"},
    }}))
    assert sc.competing_browser_mcps(h) == ["browse"]


def test_matches_by_command_or_package_even_with_a_custom_name(tmp_path):
    h = write(harness(tmp_path, "claude"), json.dumps({"mcpServers": {
        "web": {"command": "npx", "args": ["-y", "@playwright/mcp@latest"]},
        "devtools": {"command": "npx", "args": ["chrome-devtools-mcp"]},
        "cua": {"command": "/opt/cua-driver/bin/mcp"},
        "notes": {"command": "npx", "args": ["notes-mcp"]},
    }, "projects": {"/p": {"mcpServers": {"puppeteer": {"command": "x"}}}}}))
    assert sc.competing_browser_mcps(h) == ["web", "devtools", "cua", "puppeteer"]


def test_kessel_alone_is_never_a_conflict(tmp_path):
    h = write(harness(tmp_path, "antigravity"), json.dumps({"mcpServers": {"kessel": {"command": "kessel"}}}))
    assert sc.competing_browser_mcps(h) == []


def test_codex_toml(tmp_path):
    h = write(harness(tmp_path, "codex"), '[mcp_servers.browser-use]\ncommand = "uvx"\nargs = ["browser-use", "--mcp"]\n'
                                          '[mcp_servers.kessel]\ncommand = "kessel"\n')
    assert sc.competing_browser_mcps(h) == ["browser-use"]


def test_hermes_yaml(tmp_path):
    h = write(harness(tmp_path, "hermes"), "mcp_servers:\n  pw:\n    command: npx\n    args: [\"@playwright/mcp\"]\n"
                                           "  kessel:\n    command: kessel\n  other:\n    command: foo\n")
    assert sc.competing_browser_mcps(h) == ["pw"]


@pytest.mark.parametrize("name,text", [("claude", "{not json"), ("claude", "[]"), ("codex", "[[bad"),
                                       ("opencode", ""), ("hermes", "mcp_servers: {a: 1}\n")])
def test_unreadable_or_odd_configs_never_raise(tmp_path, name, text):
    assert sc.competing_browser_mcps(write(harness(tmp_path, name), text)) == []


def test_missing_config_is_empty(tmp_path):
    assert sc.competing_browser_mcps(harness(tmp_path, "opencode")) == []


def test_warning_names_the_servers_and_the_fix():
    msg = sc.competing_warning("opencode", ["browse", "playwright"])
    assert "browse, playwright" in msg and "wrong tool" in msg and '"enabled": false' in msg and "HARNESSES.md" in msg


def run_setup(tmp_path: Path, **kw):
    home = tmp_path / "home"
    out, err = io.StringIO(), io.StringIO()
    ctx = sc.Context(home=home, config_home=home / ".config", env={"HOME": str(home)}, which=lambda n: None,
                     is_tty=lambda: False, out=out, err=err, platform="linux")
    args = Namespace(harness=["opencode"], dry_run=True, uninstall=False, install_deps=False, ocr_lang=[], **kw)
    return sc.run_setup(args, ctx), out.getvalue(), err.getvalue()


def test_run_setup_warns_on_stderr_and_still_wires_kessel(tmp_path):
    write(harness(tmp_path, "opencode"), json.dumps({"mcp": {"browse": {"type": "local", "command": ["b"]}}}))
    code, out, err = run_setup(tmp_path)
    assert code == 0
    assert "opencode: warning: competing browser/desktop MCP server(s) configured: browse" in err
    assert "create the Kessel MCP entry" in out or "update the Kessel MCP entry" in out


def test_run_setup_json_reports_conflicts_on_stdout(tmp_path):
    write(harness(tmp_path, "opencode"), json.dumps({"mcp": {"browse": {"type": "local", "command": ["b"]}}}))
    code, out, err = run_setup(tmp_path, json=True)
    data = json.loads(out)
    assert code == 0 and data["ok"] is True
    assert data["competing_browser_mcps"] == {"opencode": ["browse"]}
    assert "browse" in data["warnings"][0] and "browse" in err


def test_run_setup_without_conflicts_is_quiet_and_uninstall_skips_the_check(tmp_path):
    assert "warning" not in run_setup(tmp_path)[2]
    write(harness(tmp_path, "opencode"), json.dumps({"mcp": {"browse": {"type": "local", "command": ["b"]}}}))
    home = tmp_path / "home"
    err = io.StringIO()
    ctx = sc.Context(home=home, config_home=home / ".config", env={"HOME": str(home)}, which=lambda n: None,
                     out=io.StringIO(), err=err, platform="linux")
    sc.run_setup(Namespace(harness=["opencode"], dry_run=True, uninstall=True, install_deps=False, ocr_lang=[]), ctx)
    assert "warning" not in err.getvalue()
