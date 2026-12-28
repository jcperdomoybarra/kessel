"""Universal Linux app launcher: resolves XDG ``.desktop`` entries or ``PATH`` binaries without shell hacks.

Stdlib only. Spawns detached processes (``start_new_session=True``) so GUI apps survive the Kessel process
and work identically on Hyprland, X11, KDE Wayland, GNOME Wayland and Hermes Bot Screen.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Mapping, Sequence

from kessel.core.cdp import _BROWSER_BINARIES

_FIELD_CODES = frozenset({"%f", "%F", "%u", "%U", "%d", "%D", "%n", "%N", "%i", "%c", "%k", "%v", "%m"})
_NORM_RE = re.compile(r"[^a-z0-9]+")


def normalize_app_key(text: str) -> str:
    """Lowercase alphanumeric key so ``'t3code'``, ``'T3 Code'`` and ``'com.t3tools.T3Code'`` align."""
    return _NORM_RE.sub("", (text or "").casefold())


# Window classes (X11) / app ids (Wayland) of the programs that ask for a password on behalf of others.
_SECRET_PROMPT_RE = re.compile(r"gcrprompter|(system|private|user)prompter|pinentry|askpass|kwalletd"
                               r"|(polkit|policykit).*agent|(lx|xfce)polkit")


def is_secret_prompt(app: str, query: str) -> bool:
    """Is ``app`` a password prompt that ``query`` did not ask for? It is never the launched app: what is typed
    next would go into a password field."""
    app_norm, q_norm = normalize_app_key(app), normalize_app_key(os.path.basename(query.strip()))
    if not _SECRET_PROMPT_RE.search(app_norm):
        return False
    return not q_norm or (q_norm not in app_norm and app_norm not in q_norm)


def find_secret_prompt(windows: Iterable, query: str):
    """The first of ``windows`` that is on screen and asks for a password ``query`` did not name, else None."""
    return next((w for w in windows if w.on_screen and is_secret_prompt(w.app, query)), None)


def prompt_note(win) -> str:
    """Suffix for the result of a launch that bound the app while the password prompt ``win`` is also open."""
    if win is None:
        return ""
    return (f"; warning: a password prompt ({win.app}, {win.id}) is also open: keystrokes are refused until it "
            "closes, ask the user to answer it")


def prompt_only_message(prompt, source: str, pid: int, wait_seconds: float) -> str:
    return (f"Launched {source} (pid={pid}) but its window did not appear within {wait_seconds:g}s, and a password "
            f"prompt ({prompt.app}, {prompt.id}) is open. It was not taken as the app and nothing was typed into it: "
            "ask the user to answer it, then launch again.")


def opened_since(before: Mapping[str, int], window_id: str, pid: int) -> bool:
    """Whether the window was not there ``before`` (``{id: pid}``): a new id, or another process under an old one.
    X hands the ids of a client that left to the next one, so closing an app and launching another repeats them."""
    old = before.get(window_id)
    return old is None or (old > 0 and pid > 0 and old != pid)


@dataclass(frozen=True)
class DesktopEntry:
    desktop_id: str
    path: Path
    name: str
    exec_line: str
    wm_class: str = ""
    try_exec: str = ""
    no_display: bool = False
    is_url_handler: bool = False


def xdg_app_dirs(env: Mapping[str, str] | None = None) -> list[Path]:
    env = os.environ if env is None else env
    dirs: list[Path] = []
    data_home = Path(env.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
    dirs.append(data_home / "applications")
    raw_dirs = env.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share"
    for entry in raw_dirs.split(os.pathsep):
        if entry:
            dirs.append(Path(entry) / "applications")
    for extra in (
        Path.home() / ".local" / "share" / "flatpak" / "exports" / "share" / "applications",
        Path("/var/lib/flatpak/exports/share/applications"),
    ):
        if extra not in dirs:
            dirs.append(extra)
    seen: set[Path] = set()
    out: list[Path] = []
    for d in dirs:
        if d not in seen and d.is_dir():
            seen.add(d)
            out.append(d)
    return out


def parse_desktop_file(path: Path) -> DesktopEntry | None:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    in_entry = False
    fields: dict[str, str] = {}
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("["):
            if in_entry:
                break
            in_entry = s == "[Desktop Entry]"
            continue
        if in_entry and "=" in s:
            k, v = s.split("=", 1)
            fields.setdefault(k.strip(), v.strip())
    if not fields or fields.get("Hidden", "").lower() == "true":
        return None
    if fields.get("Type", "Application") != "Application":
        return None
    exec_line = fields.get("Exec", "").strip()
    if not exec_line:
        return None
    no_display = fields.get("NoDisplay", "").lower() == "true"
    mime = fields.get("MimeType", "")
    is_url_handler = (
        ("x-scheme-handler/" in mime and no_display)
        or "open-url" in exec_line.casefold()
    )
    return DesktopEntry(
        desktop_id=path.stem,
        path=path,
        name=fields.get("Name", path.stem),
        exec_line=exec_line,
        wm_class=fields.get("StartupWMClass", ""),
        try_exec=fields.get("TryExec", ""),
        no_display=no_display,
        is_url_handler=is_url_handler,
    )


_FILE_FIELD_CODES = frozenset({"%f", "%F", "%u", "%U"})
_FLATPAK_MARKERS = frozenset({"@@", "@@u"})


def _exec_argv_and_env(exec_line: str, extra_args: Sequence[str] = ()) -> tuple[list[str], dict[str, str]]:
    """Split a freedesktop ``Exec=`` line into ``(argv, extra_env)``, handling ``%U``/``@@u %U @@`` cleanly."""
    raw_tokens = shlex.split(exec_line)
    tokens: list[str] = []
    inserted = False
    for t in raw_tokens:
        if t in _FILE_FIELD_CODES:
            if extra_args and not inserted:
                tokens.extend(extra_args)
                inserted = True
            continue
        if t in _FIELD_CODES:
            continue
        if not extra_args and t in _FLATPAK_MARKERS:
            continue
        tokens.append(t)
    if extra_args and not inserted:
        tokens.extend(extra_args)
    extra_env: dict[str, str] = {}
    if tokens and os.path.basename(tokens[0]) == "env":
        idx = 1
        while idx < len(tokens) and "=" in tokens[idx] and not tokens[idx].startswith("-"):
            k, v = tokens[idx].split("=", 1)
            extra_env[k] = v
            idx += 1
        tokens = tokens[idx:]
    return tokens, extra_env


def _score_entry(query: str, entry: DesktopEntry) -> int:
    q_low = query.strip().casefold()
    q_norm = normalize_app_key(query)
    if not q_norm:
        return 0
    stem_low = entry.desktop_id.casefold()
    name_low = entry.name.casefold()
    wm_low = entry.wm_class.casefold()
    stem_norm = normalize_app_key(entry.desktop_id)
    name_norm = normalize_app_key(entry.name)
    wm_norm = normalize_app_key(entry.wm_class)
    argv, _ = _exec_argv_and_env(entry.exec_line)
    bin_norm = normalize_app_key(Path(argv[0]).stem) if argv else ""

    score = 0
    if q_low in (stem_low, name_low, wm_low):
        score = 100
    elif q_norm in (stem_norm, name_norm, wm_norm, bin_norm):
        score = 90
    elif stem_norm.endswith(q_norm) or wm_norm.endswith(q_norm):
        score = 80
    elif q_norm in name_norm or q_norm in stem_norm or q_norm in wm_norm:
        score = 60
    elif q_norm in bin_norm:
        score = 50
    else:
        return 0

    if entry.is_url_handler:
        score -= 40
    if entry.no_display:
        score -= 15
    if entry.try_exec and not (os.path.exists(entry.try_exec) or shutil.which(entry.try_exec)):
        score -= 50
    return max(0, score)


def _names(query: str, entry: DesktopEntry) -> bool:
    """Is ``query`` what the entry calls itself (id, last part of a reverse-DNS id, name or window class)?"""
    ids = (entry.desktop_id, entry.desktop_id.rsplit(".", 1)[-1], entry.name, entry.wm_class)
    return normalize_app_key(query) in map(normalize_app_key, ids)


def find_desktop_entry(query: str, dirs: Iterable[Path] | None = None, *,
                       by_name: bool = False) -> DesktopEntry | None:
    """Best scored entry for ``query``; ``by_name`` leaves out those that only resemble it or run it."""
    best: tuple[int, DesktopEntry] | None = None
    for d in (xdg_app_dirs() if dirs is None else dirs):
        try:
            files = sorted(d.glob("*.desktop"))
        except OSError:
            continue
        for f in files:
            entry = parse_desktop_file(f)
            if entry is None or (by_name and not _names(query, entry)):
                continue
            sc = _score_entry(query, entry)
            if sc > 0 and (best is None or sc > best[0]):
                best = (sc, entry)
    return best[1] if best else None


def resolve_launch_command(
    query: str,
    *,
    extra_args: Sequence[str] = (),
    dirs: Iterable[Path] | None = None,
    which_fn=shutil.which,
) -> tuple[list[str], dict[str, str], str]:
    """Resolve an app name, ``.desktop`` entry or executable into ``(argv, extra_env, source_label)``."""
    raw = (query or "").strip()
    if not raw:
        raise ValueError("App name or command is required.")

    # Direct executable path (e.g. /usr/bin/foo or ~/app.AppImage)
    expanded = os.path.expanduser(raw)
    if os.path.sep in expanded and os.access(expanded, os.X_OK) and os.path.isfile(expanded):
        return [expanded, *extra_args], {}, f"path:{expanded}"

    # 1. XDG .desktop entry (preserves privacy env vars, AppImage paths, Flatpak wrappers, etc.)
    # An exact executable gives way only to an entry of that name: "flatpak" must not start an app run by it.
    if entry := find_desktop_entry(raw, dirs=dirs, by_name=which_fn(raw) is not None):
        argv, extra_env = _exec_argv_and_env(entry.exec_line, extra_args=extra_args)
        if argv:
            return argv, extra_env, f"desktop:{entry.desktop_id}"

    # 2. Binary on PATH (supports simple command + args like "brave --new-window")
    parts = shlex.split(raw)
    if parts and (exe := which_fn(parts[0])):
        return [exe, *parts[1:], *extra_args], {}, f"bin:{parts[0]}"

    raise FileNotFoundError(f"Could not find an installed desktop app or executable matching '{raw}'.")


APP_ENV_PREFIX = "KESSEL_APP_"  # KESSEL_APP_XDG_CONFIG_HOME=... reaches launched apps as XDG_CONFIG_HOME
CHROMIUM_BINARIES = frozenset(b for names in _BROWSER_BINARIES.values() for b in names)
# In the Bot Screen's own profile: no welcome dialog over the page, and no wait for a keyring it does not have.
FRESH_PROFILE_FLAGS = ("--no-first-run", "--no-default-browser-check", "--password-store=basic")
# Chromium builds no accessibility tree until asked (no value: the complete one).
A11Y_FLAG = "--force-renderer-accessibility"


def is_electron(exe: str, path: str | None = None) -> bool:
    """An Electron app: an executable (or its launcher script) beside Chromium's resources. Not a browser,
    which draws changing pages up to 29 % slower with its accessibility tree on, and which CDP reads."""
    real = os.path.realpath(shutil.which(exe, path=path) or exe)
    if {os.path.basename(exe), os.path.basename(real)} & (CHROMIUM_BINARIES | {"chrome"}):
        return False
    return os.path.isfile(os.path.join(os.path.dirname(real), "resources.pak"))


def spawn_detached(
    argv: Sequence[str],
    *,
    extra_env: Mapping[str, str] | None = None,
    base_env: Mapping[str, str] | None = None,
    popen_fn=subprocess.Popen,
) -> int:
    """Launch ``argv`` detached from Kessel's stdio and session; returns child PID."""
    env = dict(os.environ if base_env is None else base_env)
    app_keys = [k for k in env if k.startswith(APP_ENV_PREFIX)]
    for key in app_keys:
        env[key.removeprefix(APP_ENV_PREFIX)] = env.pop(key)
    if app_keys and argv and os.path.basename(argv[0]) in CHROMIUM_BINARIES:
        argv = [argv[0], *FRESH_PROFILE_FLAGS, *argv[1:]]
    if extra_env:
        env.update(extra_env)
    if argv and is_electron(argv[0], env.get("PATH")):
        env.setdefault("ACCESSIBILITY_ENABLED", "1")  # else the flag does nothing where the desktop's switch is off
        if not any(a.startswith(A11Y_FLAG) for a in argv):
            argv = [argv[0], A11Y_FLAG, *argv[1:]]
    proc = popen_fn(
        list(argv),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        env=env,
    )
    return int(proc.pid)
