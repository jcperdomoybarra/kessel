"""``kessel uninstall``: argument parsing, ``--dry-run``, Lite vs ``--purge``. Everything lives under tmp_path."""

from __future__ import annotations

import io
from argparse import Namespace
from pathlib import Path

import pytest

from kessel.cli import setup_cmd, uninstall_cmd
from kessel.cli.main import build_parser, main


class Home:
    """A throwaway home that looks like an install made from a clone elsewhere (no ``src/install.py``)."""

    def __init__(self, tmp_path: Path, monkeypatch, *, tty: bool = False, answer: str = "n") -> None:
        self.home = tmp_path / "home"
        self.data = self.home / ".local" / "share" / "kessel"
        self.config = self.home / ".config" / "kessel"
        self.bin = self.home / ".local" / "bin"
        self.venv = self.data / "venv"
        self.out, self.err = io.StringIO(), io.StringIO()
        self.prompts: list[str] = []
        self.unwired = 0
        self.ctx = setup_cmd.Context(
            home=self.home, config_home=self.home / ".config", env={"HOME": str(self.home)},
            input_fn=lambda p: (self.prompts.append(p), answer)[1], is_tty=lambda: tty, out=self.out, err=self.err,
            platform="linux")
        monkeypatch.setattr(uninstall_cmd, "_unwire", lambda ctx: setattr(self, "unwired", self.unwired + 1))
        for d in (self.venv / "bin", self.bin, self.config):
            d.mkdir(parents=True)
        (self.data / "engram.db").write_text("db")
        (self.data / "brave-cdp-profile").mkdir()
        for name in uninstall_cmd.LINKS:
            (self.venv / "bin" / name).write_text("#!/bin/sh\n")
            (self.bin / name).symlink_to(self.venv / "bin" / name)
        claude = self.home / ".claude.json"
        claude.write_text("{}")
        self.backup = self.home / ".claude.json.kessel.bak"
        self.backup.write_text("{}")
        self.user_config = claude

    def run(self, *argv: str) -> int:
        args = build_parser().parse_args(["uninstall", *argv])
        return uninstall_cmd.run_uninstall(args, self.ctx)


@pytest.fixture
def home(tmp_path, monkeypatch):
    return Home(tmp_path, monkeypatch)


def test_parser_accepts_the_install_py_flags():
    args = build_parser().parse_args(["uninstall", "--purge", "-y", "--dry-run", "--venv-dir", "/v"])
    assert (args.command, args.purge, args.yes, args.dry_run, args.venv_dir) == ("uninstall", True, True, True, Path("/v"))
    args = build_parser().parse_args(["uninstall"])
    assert (args.purge, args.yes, args.dry_run, args.venv_dir) == (False, False, False, None)
    assert build_parser().parse_args(["--json", "uninstall"]).json is True


def test_main_dispatches_to_run_uninstall(monkeypatch):
    seen: list[Namespace] = []
    monkeypatch.setattr(uninstall_cmd, "run_uninstall", lambda args: seen.append(args) or 0)
    assert main(["uninstall", "--purge", "--yes"]) == 0
    assert seen[0].purge and seen[0].yes


def test_dry_run_prints_the_plan_and_changes_nothing(home):
    assert home.run("--purge", "--dry-run") == 0
    out = home.out.getvalue()
    assert "Remove the venv" in out and "Remove the Kessel data" in out and "Dry run: nothing was changed." in out
    assert home.unwired == 0
    assert home.venv.exists() and home.data.exists() and home.config.exists() and home.backup.exists()
    assert all((home.bin / n).is_symlink() for n in uninstall_cmd.LINKS)
    assert home.prompts == []


def test_lite_removes_venv_and_links_but_keeps_data_and_backups(home):
    assert home.run("--yes") == 0
    assert home.unwired == 1
    assert not home.venv.exists()
    assert not any((home.bin / n).is_symlink() for n in uninstall_cmd.LINKS)
    assert (home.data / "engram.db").exists() and (home.data / "brave-cdp-profile").is_dir()
    assert home.config.exists() and home.backup.exists() and home.user_config.exists()
    assert "kessel uninstall --purge" in home.out.getvalue()


def test_purge_removes_everything_of_kessel_and_nothing_else(home):
    assert home.run("--purge", "--yes") == 0
    assert not home.data.exists() and not home.config.exists() and not home.backup.exists()
    assert not any((home.bin / n).is_symlink() for n in uninstall_cmd.LINKS)
    assert home.user_config.exists()  # the user's own config is never touched
    assert "Purged" in home.out.getvalue()


def test_purge_works_without_any_installer_script_present(home):
    assert not (home.data / "src").exists() and not (home.data / "install.py").exists()
    assert home.run("--purge", "--yes") == 0
    assert not home.data.exists()


def test_symlinks_that_are_not_ours_are_left_alone(home):
    mine = home.bin / "kessel"
    mine.unlink()
    other = home.home / "pipx" / "kessel"
    other.parent.mkdir()
    other.write_text("#!/bin/sh\n")
    mine.symlink_to(other)
    assert home.run("--yes") == 0
    assert mine.is_symlink() and other.exists()


def test_a_missing_venv_is_not_an_error(home):
    import shutil

    shutil.rmtree(home.venv)
    assert home.run("--yes") == 0


def test_purge_refuses_home_and_filesystem_root(home):
    assert home.run("--purge", "--yes", "--data-dir", str(home.home)) == 1
    assert home.run("--purge", "--yes", "--config-dir", "/") == 1
    assert "refusing to purge" in home.err.getvalue()
    assert home.data.exists()


def test_without_a_terminal_it_requires_yes(home):
    assert home.run() == 1
    assert "--yes" in home.err.getvalue()
    assert home.venv.exists()


def test_terminal_confirmation_decides(tmp_path, monkeypatch):
    declined = Home(tmp_path / "a", monkeypatch, tty=True, answer="n")
    assert declined.run("--purge") == 1
    assert declined.data.exists() and "Purge Kessel? [y/N]" in declined.prompts[0]
    accepted = Home(tmp_path / "b", monkeypatch, tty=True, answer="y")
    assert accepted.run() == 0
    assert not accepted.venv.exists()
