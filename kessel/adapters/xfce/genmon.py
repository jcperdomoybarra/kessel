"""XFCE panel button for Kessel's CDP bridge (the Omarchy bar widget, on xfce4-genmon-plugin).

``python3 -m kessel.adapters.xfce.genmon`` prints the genmon markup; ``--toggle`` is what a click runs.

Tags checked against xfce4-genmon-plugin 4.1.1 (panel-plugin/main.c): img, click, icon, iconclick,
txt, txtclick, bar, tool. ``<txt>`` and ``<tool>`` are Pango markup, so their content is escaped.
The ``*click`` tags hold a raw command line split by ``g_shell_parse_argv`` (no shell, no unescaping).
"""

from __future__ import annotations

import argparse
try:
    import fcntl
except ImportError:  # pragma: no cover - Windows has no fcntl (XFCE is Linux-only)
    fcntl = None  # type: ignore[assignment]
import html
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from kessel.core.cdp import CdpClient

REPO_ROOT = Path(__file__).resolve().parents[3]
PYTHON = "/usr/bin/python3"
ICON = "web-browser-symbolic"
TITLE = "Kessel CDP"
BUSY_TEXT = f"{TITLE}: actualizando…"


def escape(text: object) -> str:
    """Make arbitrary text safe inside Pango markup (and unable to forge a genmon tag)."""
    clean = "".join(c for c in str(text) if c == "\n" or c.isprintable())
    return html.escape(clean, quote=True)


def click_command() -> str:
    return shlex.join(
        ["/usr/bin/env", f"PYTHONPATH={REPO_ROOT}", PYTHON, "-m", "kessel.adapters.xfce.genmon", "--toggle"]
    )


def _browser_name(status: dict[str, Any]) -> str:
    name = str(status.get("browser") or "navegador")
    return name[:1].upper() + name[1:]


def render(status: dict[str, Any], *, busy: bool = False) -> str:
    """Genmon markup for one ``CdpClient.status()`` payload."""
    enabled = bool(status.get("enabled"))
    reachable = enabled and bool(status.get("reachable"))
    tabs = int(status.get("tabs") or 0) if reachable else 0
    browser = _browser_name(status)

    if busy:
        label, headline = "…", BUSY_TEXT
    elif not enabled:
        label = "off"
        headline = f"{TITLE}: apagado — Clic izquierdo para activar y abrir {browser} aislado"
    elif not reachable:
        label = "!"
        headline = (f"{TITLE}: activo (navegador cerrado) — Clic izquierdo para apagar; "
                    f"un segundo clic reactiva y abre {browser}")
    else:
        label = str(min(tabs, 999))
        noun = "pestaña" if tabs == 1 else "pestañas"
        headline = f"{TITLE}: activo ({label} {noun}) — Clic izquierdo para apagar"

    lines = [
        headline,
        f"{status.get('host', '?')}:{status.get('port', '?')} · navegador: {status.get('browser', '?')}"
        f" · pestañas: {tabs}",
    ]
    if status.get("error"):
        lines.append(f"Error de configuración: {status['error']}")

    command = click_command()
    return "\n".join(
        [
            f"<icon>{ICON}</icon>",
            f"<iconclick>{command}</iconclick>",
            f"<txt>{escape(label)}</txt>",
            f"<txtclick>{command}</txtclick>",
            f"<tool>{escape(chr(10).join(lines))}</tool>",
        ]
    )


def _lock_path() -> Path:
    base = os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()
    return Path(base) / "kessel-cdp-genmon.lock"


def _try_lock() -> int | None:
    """Exclusive toggle lock: the fd while we own it, None while another toggle is running."""
    fd = os.open(_lock_path(), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def _is_busy() -> bool:
    try:
        fd = _try_lock()
    except OSError:
        return False
    if fd is None:
        return True
    os.close(fd)
    return False


def notify(message: str) -> None:
    binary = shutil.which("notify-send")
    if not binary:
        return
    try:
        # notify-send bodies accept markup, so the text is escaped like the tooltip.
        subprocess.run([binary, "-a", "Kessel", "-i", ICON, TITLE, escape(message)], timeout=3, check=False)
    except (OSError, subprocess.SubprocessError):
        pass


def _summary(payload: dict[str, Any]) -> str:
    launch = payload.get("launch") or {}
    if not payload.get("ok"):
        reason = launch.get("message") or payload.get("message") or "fallo desconocido"
        return f"No se pudo completar: {reason}"
    if not payload.get("enabled"):
        return "Apagado"
    if launch.get("spawned"):
        return f"Activado: abriendo {_browser_name(payload)} aislado"
    return "Activado"


def toggle() -> int:
    """Run the CLI's ``cdp toggle --launch --json`` and report the outcome as a notification."""
    fd = _try_lock()
    if fd is None:
        return 0  # a toggle is already in flight: a double click must not undo it
    try:
        argv = [sys.executable or PYTHON, "-m", "kessel.cli.main", "cdp", "toggle", "--launch", "--json"]
        try:
            proc = subprocess.run(
                argv,
                cwd=str(REPO_ROOT),
                env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=20,
                check=False,
            )
            payload = json.loads(proc.stdout)
            if not isinstance(payload, dict):
                raise ValueError("unexpected CLI output")
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            notify(f"No se pudo cambiar el estado: {exc}")
            return 1
        notify(_summary(payload))
        return 0 if payload.get("ok") else 1
    finally:
        os.close(fd)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="kessel.adapters.xfce.genmon", description=__doc__.splitlines()[0])
    parser.add_argument("--toggle", action="store_true", help="toggle the CDP bridge (what a click runs)")
    args = parser.parse_args(argv)
    if args.toggle:
        return toggle()
    try:
        print(render(CdpClient().status(), busy=_is_busy()))
    except Exception as exc:  # the panel must show something readable, never a traceback
        print(f"<txt>CDP ?</txt>\n<tool>{escape(f'{TITLE}: {type(exc).__name__}: {exc}')}</tool>")
    return 0


if __name__ == "__main__":
    sys.exit(main())
