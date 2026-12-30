"""Add or remove the Kessel CDP button on xfce4-panel. Dry-run unless ``--apply`` is given.

    python3 -m kessel.adapters.xfce.install [--apply] [--uninstall] [--period-ms N] [--panel N]

xfce4-genmon-plugin 4.1.1 keeps its settings in ``<config>/xfce4/panel/genmon-<id>.rc``, not in
xfconf; xfconf only says which plugin id is a genmon and which panel shows it.

The target is the user's login session (``/run/user/<uid>/bus``, ``:0``, ``~/.config``), even when
this runs from a shell whose environment points at another desktop such as Hermes' Bot Screen.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .genmon import PYTHON, REPO_ROOT

CHANNEL = "xfce4-panel"
MARKER = "# Managed by kessel.adapters.xfce.install"
DEFAULT_PERIOD_MS = 3000
PLUGIN_GLOBS = ("lib/*/xfce4/panel/plugins/libgenmon.so", "lib/xfce4/panel/plugins/libgenmon.so")


class InstallError(Exception):
    """A precondition failed; nothing (further) is changed."""


@dataclass
class Step:
    kind: str  # "write" | "run" | "remove"
    path: Path | None = None
    content: str = ""
    mode: int = 0o644
    argv: tuple[str, ...] = ()

    def describe(self) -> str:
        if self.kind == "run":
            return f"$ {shlex.join(self.argv)}"
        if self.kind == "remove":
            return f"borrar {self.path}"
        body = "".join(f"    | {line}\n" for line in self.content.splitlines())
        return f"escribir {self.path} (modo {self.mode:o}):\n{body}".rstrip()


def genmon_installed(prefix: Path = Path("/usr")) -> bool:
    return any(any(prefix.glob(pattern)) for pattern in PLUGIN_GLOBS)


def session_env(display: str, bus: str) -> dict[str, str]:
    """Minimal environment for xfconf-query / xfce4-panel on the target session (C locale to parse)."""
    home = Path.home()
    env = {
        "HOME": str(home),
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "LC_ALL": "C.UTF-8",
        "DISPLAY": display,
        "DBUS_SESSION_BUS_ADDRESS": bus,
        "XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}",
    }
    xauthority = home / ".Xauthority"
    if xauthority.exists():
        env["XAUTHORITY"] = str(xauthority)
    return env


def default_bus() -> str:
    return f"unix:path=/run/user/{os.getuid()}/bus"


def xfconf_argv(prop: str, *args: str) -> tuple[str, ...]:
    return ("xfconf-query", "-c", CHANNEL, "-p", prop, *args)


def set_ids_argv(panel: int, ids: list[int]) -> tuple[str, ...]:
    values: list[str] = []
    for plugin_id in ids:
        values += ["-t", "int", "-s", str(plugin_id)]
    return xfconf_argv(f"/panels/panel-{panel}/plugin-ids", "--force-array", *values)


class Installer:
    def __init__(
        self,
        env: dict[str, str],
        *,
        config_home: Path | None = None,
        run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    ) -> None:
        home = Path.home()
        self.env = env
        self.run = run
        self.config_home = config_home or home / ".config"
        self.wrapper = home / ".local" / "bin" / "kessel-cdp-genmon"
        self.state_path = self.config_home / "kessel" / "xfce-genmon.json"

    # -- reading ----------------------------------------------------------

    def _query(self, argv: tuple[str, ...]) -> str:
        try:
            proc = self.run(list(argv), env=self.env, capture_output=True, text=True,
                            encoding="utf-8", errors="replace", timeout=15, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            raise InstallError(f"No se pudo ejecutar {argv[0]}: {exc}") from exc
        if proc.returncode != 0:
            raise InstallError(f"{shlex.join(argv)} falló: {(proc.stderr or '').strip()}")
        return proc.stdout

    def properties(self) -> set[str]:
        return set(self._query(("xfconf-query", "-c", CHANNEL, "-l")).split())

    def int_array(self, prop: str) -> list[int]:
        out = self._query(xfconf_argv(prop))
        return [int(line) for line in (raw.strip() for raw in out.splitlines()) if line.isdigit()]

    def panel_plugins(self, props: set[str]) -> dict[int, list[int]]:
        panels = self.int_array("/panels") if "/panels" in props else []
        if not panels:
            raise InstallError("No hay paneles en xfconf: ¿está xfce4-panel en esta sesión?")
        out = {}
        for panel in panels:
            prop = f"/panels/panel-{panel}/plugin-ids"
            out[panel] = self.int_array(prop) if prop in props else []
        return out

    def plugin_type(self, plugin_id: int, props: set[str]) -> str | None:
        prop = f"/plugins/plugin-{plugin_id}"
        return self._query(xfconf_argv(prop)).strip() if prop in props else None

    def rc_path(self, plugin_id: int) -> Path:
        return self.config_home / "xfce4" / "panel" / f"genmon-{plugin_id}.rc"

    def owns_rc(self, plugin_id: int) -> bool:
        try:
            text = self.rc_path(plugin_id).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return False
        return f"Command={shlex.quote(str(self.wrapper))}" in text.splitlines()

    def state(self) -> dict | None:
        try:
            raw = self.state_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        try:
            data = json.loads(raw)
            if not isinstance(data["plugin_id"], int) or data["plugin_id"] < 1:
                raise ValueError("plugin_id")
        except (ValueError, KeyError, TypeError) as exc:
            raise InstallError(f"Estado corrupto en {self.state_path}; revísalo a mano.") from exc
        return data

    def _wrapper_is_foreign(self) -> bool:
        if not self.wrapper.exists() and not self.wrapper.is_symlink():
            return False
        try:
            return MARKER not in self.wrapper.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return True

    def next_plugin_id(self, props: set[str], panels: dict[int, list[int]]) -> int:
        used = {i for ids in panels.values() for i in ids}
        for prop in props:
            match = re.match(r"/plugins/plugin-(\d+)(?:/|$)", prop)
            if match:
                used.add(int(match.group(1)))
        for rc in (self.config_home / "xfce4" / "panel").glob("*-*.rc"):
            match = re.search(r"-(\d+)\.rc$", rc.name)
            if match:
                used.add(int(match.group(1)))
        return max(used, default=0) + 1

    # -- planning ---------------------------------------------------------

    def wrapper_script(self) -> str:
        repo = shlex.quote(str(REPO_ROOT))
        return (
            f"#!/bin/sh\n{MARKER}\ncd {repo} || exit 1\n"
            f'PYTHONPATH={repo} exec {PYTHON} -m kessel.adapters.xfce.genmon "$@"\n'
        )

    def rc_content(self, period_ms: int) -> str:
        return (
            f"Command={shlex.quote(str(self.wrapper))}\nUseLabel=0\nText=(genmon)\n"
            f"UpdatePeriod={period_ms}\n"
        )

    def install_plan(self, period_ms: int = DEFAULT_PERIOD_MS, panel: int | None = None) -> list[Step]:
        props = self.properties()
        panels = self.panel_plugins(props)
        previous = self.state()
        if previous:
            old = previous["plugin_id"]
            if self.plugin_type(old, props) == "genmon" and self.owns_rc(old):
                raise InstallError(f"Ya está instalado (plugin-{old}). Usa --uninstall antes de reinstalar.")
        if self._wrapper_is_foreign():
            raise InstallError(f"{self.wrapper} existe y no es de Kessel; no se sobrescribe.")
        if panel is None:
            panel = next(iter(panels))
        if panel not in panels:
            raise InstallError(f"No existe panel-{panel}; paneles: {sorted(panels)}")
        plugin_id = self.next_plugin_id(props, panels)
        state = {"plugin_id": plugin_id, "panel": panel}
        # Files and state go first, so a failure half-way is still removable with --uninstall.
        return [
            Step("write", self.wrapper, self.wrapper_script(), mode=0o755),
            Step("write", self.rc_path(plugin_id), self.rc_content(period_ms)),
            Step("write", self.state_path, json.dumps(state) + "\n"),
            Step("run", argv=xfconf_argv(f"/plugins/plugin-{plugin_id}", "-n", "-t", "string", "-s", "genmon")),
            Step("run", argv=set_ids_argv(panel, panels[panel] + [plugin_id])),
            Step("run", argv=("xfce4-panel", "-r")),
        ]

    def uninstall_plan(self) -> tuple[list[Step], list[str]]:
        state = self.state()
        if state is None:
            return [], ["No hay nada instalado por Kessel."]
        plugin_id = state["plugin_id"]
        props = self.properties()
        panels = self.panel_plugins(props)
        kind = self.plugin_type(plugin_id, props)
        owned = self.owns_rc(plugin_id)
        steps: list[Step] = []
        notes: list[str] = []
        # A missing type means it was already removed or never fully added; "genmon" must also run our wrapper.
        if kind is None or (kind == "genmon" and owned):
            for panel, ids in panels.items():
                if plugin_id not in ids:
                    continue
                rest = [i for i in ids if i != plugin_id]
                argv = set_ids_argv(panel, rest) if rest else xfconf_argv(f"/panels/panel-{panel}/plugin-ids", "-r")
                steps.append(Step("run", argv=argv))
            if kind is not None:
                steps.append(Step("run", argv=xfconf_argv(f"/plugins/plugin-{plugin_id}", "-r", "-R")))
            if steps:
                steps.append(Step("run", argv=("xfce4-panel", "-r")))
            if owned:
                steps.append(Step("remove", self.rc_path(plugin_id)))
        else:
            notes.append(f"plugin-{plugin_id} ya no ejecuta el botón de Kessel: no se toca.")
        if self.wrapper.exists() and not self._wrapper_is_foreign():
            steps.append(Step("remove", self.wrapper))
        steps.append(Step("remove", self.state_path))
        return steps, notes

    # -- applying ---------------------------------------------------------

    def apply(self, steps: list[Step]) -> None:
        for step in steps:
            if step.kind == "run":
                self._query(step.argv)
            elif step.kind == "write":
                step.path.parent.mkdir(parents=True, exist_ok=True)
                step.path.write_text(step.content, encoding="utf-8")
                step.path.chmod(step.mode)
            else:
                step.path.unlink(missing_ok=True)


def _period(value: str) -> int:
    number = int(value)
    if not 500 <= number <= 3_600_000:
        raise argparse.ArgumentTypeError("debe estar entre 500 y 3600000")
    return number


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="kessel.adapters.xfce.install", description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="make the changes (restarts xfce4-panel)")
    mode.add_argument("--dry-run", action="store_true", help="only print the plan (default)")
    parser.add_argument("--uninstall", action="store_true", help="remove what a previous --apply added")
    parser.add_argument("--period-ms", type=_period, default=DEFAULT_PERIOD_MS, help="refresh period (default 3000)")
    parser.add_argument("--panel", type=int, help="panel number (default: the first one)")
    parser.add_argument("--display", default=":0", help="X display of the target desktop (default :0)")
    parser.add_argument("--bus-address", help="D-Bus session of the target desktop (default: the login bus)")
    parser.add_argument("--config-home", type=Path, help="XDG config dir of the target desktop (default ~/.config)")
    args = parser.parse_args(argv)

    installer = Installer(
        session_env(args.display, args.bus_address or default_bus()), config_home=args.config_home
    )
    applying = False
    try:
        missing = not args.uninstall and not genmon_installed()
        if missing and args.apply:
            raise InstallError("Falta xfce4-genmon-plugin (sudo apt install xfce4-genmon-plugin).")
        if args.uninstall:
            steps, notes = installer.uninstall_plan()
        else:
            steps, notes = installer.install_plan(args.period_ms, args.panel), []
            if missing:
                notes.append("AVISO: falta xfce4-genmon-plugin; --apply se negará hasta instalarlo.")
        for note in notes:
            print(note)
        if not args.apply:
            print("DRY-RUN (no se cambia nada). Con --apply se haría:")
        for step in steps:
            print(step.describe())
        if args.apply:
            applying = True
            installer.apply(steps)
            print("Hecho.")
    except (InstallError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        if applying and not args.uninstall:
            print("Si quedó a medias: repite con --uninstall --apply.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
