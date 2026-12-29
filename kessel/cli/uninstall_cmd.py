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

import os
import shutil
from argparse import Namespace
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from kessel.cli import setup_cmd

LINKS = ("kessel", "kessel-omarchy-install")
EXIT_OK, EXIT_ERROR = 0, 1


@dataclass
class Step:
    label: str
    shown: str
    fn: Callable[[], None]


def add_arguments(p) -> None:
    p.add_argument("--purge", action="store_true",
                   help="zero-trace: also remove the config dir, the data dir (engram.db, brave-cdp-profile, src), "
                        "the overlay socket and Kessel's *.kessel.bak backups")
    p.add_argument("-y", "--yes", action="store_true", help="do not ask for confirmation")
    p.add_argument("--dry-run", action="store_true", help="print every planned removal, change nothing")
    p.add_argument("--venv-dir", type=Path, default=None, help="installer venv (default: ~/.local/share/kessel/venv)")
    p.add_argument("--bin-dir", type=Path, default=None, help="symlink directory (default: ~/.local/bin)")
    p.add_argument("--data-dir", type=Path, default=None, help="Kessel data dir (default: $XDG_DATA_HOME/kessel)")
    p.add_argument("--config-dir", type=Path, default=None, help="Kessel config dir (default: $XDG_CONFIG_HOME/kessel)")


def _remove(label: str, path: Path, *, tree: bool = False) -> Step:
    def remove() -> None:
        if tree:
            shutil.rmtree(path, ignore_errors=True)
        else:
            path.unlink(missing_ok=True)

    return Step(label, f"rm {'-r ' if tree else ''}{path}", remove)


def _owned_link(path: Path, venv: Path) -> bool:
    """A symlink created by the installer: it points at ``<venv>/bin/<name>`` (the target may already be gone)."""
    try:
        return Path(os.readlink(path)) == venv / "bin" / path.name
    except OSError:
        return False


def _unwire(ctx: setup_cmd.Context) -> None:
    setup_cmd.run_setup(Namespace(harness=None, dry_run=False, uninstall=True, install_deps=False, ocr_lang=[]), ctx)


def _remove_widget() -> None:
    from kessel.adapters.omarchy import install as omarchy_install

    omarchy_install.main(["--uninstall"])


def plan(args, ctx: setup_cmd.Context) -> list[Step]:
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
        ocr = " ".join(p for p in setup_cmd.wanted_packages(ctx.env, []) if p.startswith("tesseract"))
        ctx.say("\nPurged: no Kessel files remain. OS packages were never touched; to also drop the optional OCR "
                f"packages (only if nothing else uses them):\n  omarchy pkg drop {ocr}")
    else:
        ctx.say("\nKept your data (~/.config/kessel, engram.db, brave-cdp-profile, src) and *.kessel.bak "
                "backups; run `kessel uninstall --purge` to remove everything.")
    return EXIT_OK
