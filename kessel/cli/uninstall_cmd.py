"""``kessel uninstall``: remove Kessel from any install method (editable clone, wheel, ``~/.local/share/kessel/src``).

Pure standard library and self-contained: it never needs ``install.py``. Same scope as ``install.py --uninstall`` /
``--purge``:

* Lite: unwire the harnesses (``kessel setup --uninstall``), remove the Omarchy bar widget, the symlinks that
  point into the installer's venv and that venv. Keeps user data and ``*.kessel.bak`` backups.
* ``--purge``: also the config dir, the data dir (``engram.db``, ``brave-cdp-profile``, ``src``), the overlay
  socket and Kessel's backups.

A git clone is never deleted unless it lives inside the data dir.
"""

from __future__ import annotations

import base64
import os
import shutil
import subprocess
import sys
from argparse import Namespace
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from kessel.cli import setup_cmd

LINKS = ("kessel", "kessel-omarchy-install")
WINDOWS_LINKS = ("kessel",)  # the Omarchy widget installer does not exist on Windows
EXIT_OK, EXIT_ERROR = 0, 1


@dataclass
class Step:
    label: str
    shown: str
    fn: Callable[[], None]


def add_arguments(p) -> None:
    windows = setup_cmd.is_windows()
    p.add_argument("--purge", action="store_true",
                   help="zero-trace: also remove the config dir, the data dir (engram.db, brave-cdp-profile, src), "
                        "the overlay socket and Kessel's *.kessel.bak backups")
    p.add_argument("-y", "--yes", action="store_true", help="do not ask for confirmation")
    p.add_argument("--dry-run", action="store_true", help="print every planned removal, change nothing")
    p.add_argument("--venv-dir", type=Path, default=None,
                   help="installer venv (default: %LOCALAPPDATA%\\kessel\\venv)" if windows
                   else "installer venv (default: ~/.local/share/kessel/venv)")
    p.add_argument("--bin-dir", type=Path, default=None,
                   help="link directory (default: %LOCALAPPDATA%\\kessel\\bin)" if windows
                   else "symlink directory (default: ~/.local/bin)")
    p.add_argument("--data-dir", type=Path, default=None,
                   help="Kessel data dir (default: %LOCALAPPDATA%\\kessel)" if windows
                   else "Kessel data dir (default: $XDG_DATA_HOME/kessel)")
    p.add_argument("--config-dir", type=Path, default=None,
                   help="Kessel config dir (default: %APPDATA%\\kessel)" if windows
                   else "Kessel config dir (default: $XDG_CONFIG_HOME/kessel)")


def _remove(label: str, path: Path, *, tree: bool = False) -> Step:
    def remove() -> None:
        if tree:
            shutil.rmtree(path, ignore_errors=True)
            if path.exists() and setup_cmd.is_windows() and _runs_inside(path):
                _remove_after_exit(path)
        else:
            path.unlink(missing_ok=True)

    return Step(label, f"rm {'-r ' if tree else ''}{path}", remove)


def _runs_inside(path: Path) -> bool:
    prefix = Path(_norm_path(sys.prefix))
    root = Path(_norm_path(path))
    return prefix == root or root in prefix.parents


def _remove_after_exit(path: Path) -> None:
    """Windows keeps a running ``python.exe`` locked: a hidden helper deletes what is left once we are gone."""
    quoted = str(path).replace("'", "''")
    script = (f"for($i=0; $i -lt 50 -and (Test-Path -LiteralPath '{quoted}'); $i++) {{ Start-Sleep -Milliseconds 400; "
              f"Remove-Item -LiteralPath '{quoted}' -Recurse -Force -ErrorAction SilentlyContinue }}")
    subprocess.Popen(["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand",
                      base64.b64encode(script.encode("utf-16-le")).decode("ascii")],
                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), cwd=os.environ.get("SYSTEMROOT"))


def _norm_path(path: Path | str) -> str:
    text = str(path)
    for prefix in ("\\\\?\\", "//?/"):
        if text.startswith(prefix):
            text = text[len(prefix):]
            break
    return os.path.normcase(os.path.normpath(text))


def _owned_link(path: Path, venv: Path) -> bool:
    """A symlink created by the installer: it points at ``<venv>/bin/<name>`` (the target may already be gone)."""
    try:
        return _norm_path(os.readlink(path)) == _norm_path(venv / "bin" / path.name)
    except OSError:
        return False


def _windows_link_candidates(bin_dir: Path, name: str):
    """Windows launchers: ``<name>.exe``, ``.cmd``/``.bat`` shims or an extensionless link."""
    for suffix in (".exe", ".cmd", ".bat", ""):
        yield bin_dir / f"{name}{suffix}"


def _owned_windows_link(path: Path, venv: Path, name: str) -> bool:
    """A Windows launcher created by the installer: a link/shim into ``<venv>/Scripts``."""
    scripts = venv / "Scripts"
    targets = {_norm_path(scripts / f"{name}.exe"), _norm_path(scripts / name)}
    try:
        raw = os.readlink(path)
    except OSError:
        raw = None
    if raw is not None:
        target = raw if os.path.isabs(raw) else str(path.parent / raw)
        return _norm_path(target) in targets
    if path.is_file() and path.suffix.lower() in (".cmd", ".bat"):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return False
        haystack = text.casefold().replace("\\", "\\").replace("/", "\\")
        for candidate in (scripts / f"{name}.exe", scripts / name):
            needle = str(candidate).casefold().replace("\\", "\\").replace("/", "\\")
            if needle and needle in haystack:
                return True
        for rel in (f"..\\venv\\Scripts\\{name}.exe", f"..\\venv\\Scripts\\{name}"):
            if rel.casefold() in haystack:
                return True
    return False


def _unwire(ctx: setup_cmd.Context) -> None:
    setup_cmd.run_setup(Namespace(harness=None, dry_run=False, uninstall=True, install_deps=False, ocr_lang=[]), ctx)


def _remove_widget() -> None:
    from kessel.adapters.omarchy import install as omarchy_install

    omarchy_install.main(["--uninstall"])


def _remove_windows_registry(bin_dir: Path) -> None:
    """Undo what ``install.ps1`` wrote under HKCU. No-op where there is no registry."""
    try:
        import winreg
    except ImportError:
        return
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", 0,
                            winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, "KesselTray")
    except OSError:
        pass
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0,
                            winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE) as key:
            value, kind = winreg.QueryValueEx(key, "Path")
            kept = [p for p in value.split(";") if p and _norm_path(p) != _norm_path(bin_dir)]
            winreg.SetValueEx(key, "Path", 0, kind, ";".join(kept))
    except OSError:
        pass


def _plan_windows(args, ctx: setup_cmd.Context) -> list[Step]:
    home, env = ctx.home, ctx.env
    local_raw = setup_cmd.env_value(env, "LOCALAPPDATA")
    roaming_raw = setup_cmd.env_value(env, "APPDATA")
    local = Path(local_raw) if local_raw else home / "AppData" / "Local"
    roaming = Path(roaming_raw) if roaming_raw else home / "AppData" / "Roaming"
    data_dir = args.data_dir or local / "kessel"
    config_dir = args.config_dir or roaming / "kessel"
    venv = args.venv_dir or data_dir / "venv"
    bin_dir = args.bin_dir or data_dir / "bin"
    home_res, local_res, roaming_res = home.resolve(), local.resolve(), roaming.resolve()
    protected = {
        Path("/"), home_res, *home_res.parents, local_res, *local_res.parents,
        roaming_res, *roaming_res.parents,
    }
    for root in (home, local, roaming):
        if root.anchor:
            protected.add(Path(root.anchor).resolve())
    if args.purge:
        for path in (data_dir, config_dir):
            if path.resolve() in protected:
                raise ValueError(f"refusing to purge {path}")
    if venv.resolve() in protected:
        raise ValueError(f"refusing to remove {venv}")

    steps: list[Step] = [Step("Unwire harnesses", "kessel setup --uninstall", lambda: _unwire(ctx))]
    if bin_dir.exists():
        steps.append(Step("Remove the tray autostart and the PATH entry", f"reg: Run\\KesselTray, user Path -{bin_dir}",
                          lambda: _remove_windows_registry(bin_dir)))
    for name in WINDOWS_LINKS:
        for candidate in _windows_link_candidates(bin_dir, name):
            if (candidate.exists() or candidate.is_symlink()) and _owned_windows_link(candidate, venv, name):
                steps.append(_remove(f"Remove link {candidate.name}", candidate))
    if venv.exists():
        steps.append(_remove("Remove the venv", venv, tree=True))
    if args.purge:
        for h in setup_cmd.harness_table(ctx).values():
            steps += [_remove(f"Remove {h.name} backup", bak)
                      for bak in sorted(h.config.parent.glob(h.config.name + ".kessel.bak*"))]
        steps.append(_remove("Remove the Kessel config", config_dir, tree=True))
        steps.append(_remove("Remove the Kessel data (engram.db, brave-cdp-profile, venv, src)", data_dir, tree=True))
    return steps


def plan(args, ctx: setup_cmd.Context) -> list[Step]:
    if setup_cmd.is_windows(ctx.platform):
        return _plan_windows(args, ctx)
    home, env = ctx.home, ctx.env
    data_xdg = env.get("XDG_DATA_HOME")
    data_dir = args.data_dir or (Path(data_xdg) if data_xdg else home / ".local" / "share") / "kessel"
    config_dir = args.config_dir or ctx.config_home / "kessel"
    venv = args.venv_dir or home / ".local" / "share" / "kessel" / "venv"
    bin_dir = args.bin_dir or home / ".local" / "bin"
    protected = (Path("/"), home.resolve(), *home.resolve().parents)
    if args.purge:
        for path in (data_dir, config_dir):
            if path.resolve() in protected:
                raise ValueError(f"refusing to purge {path}")
    if venv.resolve() in protected:
        raise ValueError(f"refusing to remove {venv}")

    from kessel.adapters.omarchy.install import PLUGIN_ID

    steps: list[Step] = []
    if (ctx.config_home / "omarchy" / "plugins" / PLUGIN_ID).exists():
        steps.append(Step("Remove the Omarchy bar widget", "kessel-omarchy-install --uninstall", _remove_widget))
    steps.append(Step("Unwire harnesses", "kessel setup --uninstall", lambda: _unwire(ctx)))
    steps += [_remove(f"Remove symlink {name}", bin_dir / name)
              for name in LINKS if _owned_link(bin_dir / name, venv)]
    if venv.exists():
        steps.append(_remove("Remove the venv", venv, tree=True))
    if args.purge:
        runtime = env.get("XDG_RUNTIME_DIR")
        if runtime:
            steps.append(_remove("Remove the stale overlay socket", Path(runtime) / "kessel-overlay.sock"))
        for h in setup_cmd.harness_table(ctx).values():
            steps += [_remove(f"Remove {h.name} backup", bak)
                      for bak in sorted(h.config.parent.glob(h.config.name + ".kessel.bak*"))]
        steps.append(_remove("Remove the Kessel config", config_dir, tree=True))
        steps.append(_remove("Remove the Kessel data (engram.db, brave-cdp-profile, venv, src)", data_dir, tree=True))
    return steps


def run_uninstall(args, ctx: setup_cmd.Context | None = None) -> int:
    ctx = ctx or setup_cmd.Context.from_env()
    try:
        steps = plan(args, ctx)
    except ValueError as exc:
        print(f"error: {exc}", file=ctx.err)
        return EXIT_ERROR
    for i, step in enumerate(steps, 1):
        ctx.say(f"[{i}/{len(steps)}] {step.label}\n  $ {step.shown}")
    if args.dry_run:
        ctx.say("Dry run: nothing was changed.")
        return EXIT_OK
    if not args.yes:
        if not ctx.is_tty():
            print("error: no terminal to confirm; re-run with --yes (or --dry-run to preview)", file=ctx.err)
            return EXIT_ERROR
        try:
            answer = ctx.input_fn(f"\n{'Purge' if args.purge else 'Uninstall'} Kessel? [y/N] ")
        except EOFError:
            answer = ""
        if answer.strip().lower() not in ("y", "yes"):
            ctx.say("Aborted.")
            return EXIT_ERROR
    for step in steps:
        step.fn()
    if args.purge:
        if setup_cmd.is_windows(ctx.platform):
            ctx.say("\nPurged: no Kessel files remain. OS packages were never touched.")
        else:
            ocr = " ".join(p for p in setup_cmd.wanted_packages(ctx.env, []) if p.startswith("tesseract"))
            ctx.say("\nPurged: no Kessel files remain. OS packages were never touched; to also drop the optional OCR "
                    f"packages (only if nothing else uses them):\n  omarchy pkg drop {ocr}")
    elif setup_cmd.is_windows(ctx.platform):
        ctx.say("\nKept your data (%LOCALAPPDATA%\\kessel: engram.db, brave-cdp-profile, src), config "
                "(%APPDATA%\\kessel) and *.kessel.bak backups; run `kessel uninstall --purge` to remove everything.")
    else:
        ctx.say("\nKept your data (~/.config/kessel, engram.db, brave-cdp-profile, src) and *.kessel.bak "
                "backups; run `kessel uninstall --purge` to remove everything.")
    return EXIT_OK
