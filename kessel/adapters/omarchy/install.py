"""Install or remove the Kessel CDP plugin of the Omarchy shell. Installs by default; ``--dry-run`` only prints.

    python3 -m kessel.adapters.omarchy.install [--dry-run] [--uninstall] [--target-dir DIR] [--no-restart]

The plugin (``plugin/``: manifest, ``BarWidget.qml`` with its layer-shell overlay, ``i18n/``) holds no
user paths: the widget resolves ``$HOME``, ``$XDG_RUNTIME_DIR`` and ``$XDG_CONFIG_HOME`` at run time.
Re-installing is idempotent, and a directory that is not this plugin is never overwritten or removed.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

PLUGIN_ID = "jcperdomoybarra.kessel-cdp"
PLUGIN_DIR = Path(__file__).resolve().parent / "plugin"


class InstallError(Exception):
    """A precondition failed; nothing (further) is changed."""


def default_target() -> Path:
    config = os.environ.get("XDG_CONFIG_HOME")
    return (Path(config) if config else Path.home() / ".config") / "omarchy" / "plugins" / PLUGIN_ID


def plugin_files() -> list[Path]:
    """Paths relative to ``plugin/`` of every asset to ship."""
    files = sorted(p.relative_to(PLUGIN_DIR) for p in PLUGIN_DIR.rglob("*") if p.is_file())
    if Path("manifest.json") not in files:
        raise InstallError(f"Falta manifest.json en {PLUGIN_DIR}.")
    return files


def is_ours(target: Path) -> bool:
    try:
        return json.loads((target / "manifest.json").read_text(encoding="utf-8")).get("id") == PLUGIN_ID
    except (OSError, ValueError, AttributeError):
        return False


def check_target(target: Path) -> None:
    if (target.exists() or target.is_symlink()) and not is_ours(target):
        raise InstallError(f"{target} existe y no es el plugin {PLUGIN_ID}; no se toca.")


def install_plan(target: Path) -> list[str]:
    """Human-readable actions; empty when the target is already up to date."""
    check_target(target)
    actions = []
    for rel in plugin_files():
        dest = target / rel
        if not dest.is_file() or dest.read_bytes() != (PLUGIN_DIR / rel).read_bytes():
            actions.append(f"{'actualizar' if dest.exists() else 'escribir'} {dest}")
    return actions


def apply_install(target: Path) -> None:
    for rel in plugin_files():
        dest = target / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write((PLUGIN_DIR / rel).read_bytes())
            os.chmod(tmp, 0o644)
            os.replace(tmp, dest)  # atomic: a reader never sees a half-written file
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise


def restart_shell(*, which=shutil.which, run=subprocess.run) -> str:
    """Reload omarchy-shell so it drops the cached QML widget; returns a one-line status for the user."""
    exe = which("omarchy-restart-shell")
    if exe is None:
        return "omarchy-restart-shell no está disponible: reinicia el shell de Omarchy para ver el widget."
    try:
        res = run([exe], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                  timeout=30, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"no se pudo reiniciar el shell de Omarchy ({exc}); reinícialo a mano."
    if res.returncode != 0:
        return f"omarchy-restart-shell falló (código {res.returncode}); reinícialo a mano."
    return "Shell de Omarchy reiniciado."


def uninstall_plan(target: Path) -> list[Path]:
    """Only the files this package ships are removed; anything the user added stays."""
    if not (target.exists() or target.is_symlink()):
        return []
    check_target(target)
    return [target / rel for rel in plugin_files() if (target / rel).is_file()]


def apply_uninstall(target: Path, files: list[Path]) -> None:
    for path in files:
        path.unlink(missing_ok=True)
    for folder in sorted({p.parent for p in files} | {target}, key=lambda p: len(p.parts), reverse=True):
        try:
            folder.rmdir()  # only when empty
        except OSError:
            pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="kessel.adapters.omarchy.install", description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="only print the plan, change nothing")
    parser.add_argument("--uninstall", action="store_true", help="remove the plugin files")
    parser.add_argument("--no-restart", action="store_true", help="do not run omarchy-restart-shell afterwards")
    parser.add_argument("--target-dir", type=Path, help=f"plugin directory (default ~/.config/omarchy/plugins/{PLUGIN_ID})")
    args = parser.parse_args(argv)

    target = (args.target_dir or default_target()).expanduser()
    # a custom --target-dir is not the live plugin directory: nothing to reload
    reload_shell = not args.dry_run and not args.no_restart and args.target_dir is None
    prefix = "DRY-RUN (no se cambia nada). " if args.dry_run else ""
    try:
        if args.uninstall:
            files = uninstall_plan(target)
            if not files:
                print("No hay nada instalado por Kessel.")
                return 0
            print(f"{prefix}Se borraría:" if args.dry_run else "Borrando:")
            for path in files:
                print(f"borrar {path}")
            if not args.dry_run:
                apply_uninstall(target, files)
                print("Hecho.")
                if reload_shell:
                    print(restart_shell())
        else:
            actions = install_plan(target)
            if not actions:
                print(f"Ya está al día: {target}")
                return 0
            print(f"{prefix}Se haría:" if args.dry_run else "Instalando:")
            for action in actions:
                print(action)
            if not args.dry_run:
                apply_install(target)
                print("Hecho. Añade «Kessel CDP» a la barra desde la configuración de Omarchy.")
                if reload_shell:
                    print(restart_shell())
    except (InstallError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
