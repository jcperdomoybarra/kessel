"""Universal app launcher: resolves XDG ``.desktop`` entries / Windows apps or ``PATH`` binaries without
shell hacks.

Stdlib only. Spawns detached processes (``start_new_session=True`` on POSIX,
``DETACHED_PROCESS|CREATE_NEW_PROCESS_GROUP`` on Windows) so GUI apps survive the Kessel process
and work identically on Hyprland, X11, KDE Wayland, GNOME Wayland, Hermes Bot Screen and Windows.
"""

from __future__ import annotations

import json
import ntpath
import os
import re
import shlex
import shutil
import struct
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from kessel.core.cdp import _BROWSER_BINARIES
from kessel.core.winpath import (
    windows_cmd_unsafe_char,
    windows_is_direct_exe,
    windows_normalize_path,
)

DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
_CREATE_NO_WINDOW = 0x08000000

_FIELD_CODES = frozenset({"%f", "%F", "%u", "%U", "%d", "%D", "%n", "%N", "%i", "%c", "%k", "%v", "%m"})
_NORM_RE = re.compile(r"[^a-z0-9]+")


def normalize_app_key(text: str) -> str:
    """Lowercase alphanumeric key so ``'t3code'``, ``'T3 Code'`` and ``'com.t3tools.T3Code'`` align."""
    return _NORM_RE.sub("", (text or "").casefold())


def _is_windows() -> bool:
    return sys.platform == "win32" or os.name == "nt"


# Window classes (X11) / app ids (Wayland) and process names (Windows) of programs that ask for a password,
# UAC consent or a credential on behalf of others.
_SECRET_PROMPT_RE = re.compile(r"gcrprompter|(system|private|user)prompter|pinentry|askpass|kwalletd"
                               r"|(polkit|policykit).*agent|(lx|xfce)polkit"
                               r"|credentialuibroker|credentialdialoghost|logonui"
                               r"|windowssecurity|seguridad.*windows")
_WINDOWS_SECRET_EXACT = frozenset({"consent", "consentexe"})


def _is_secret_app(app_norm: str) -> bool:
    return app_norm in _WINDOWS_SECRET_EXACT or bool(_SECRET_PROMPT_RE.search(app_norm))


def is_secret_prompt(app: str, query: str) -> bool:
    """Is ``app`` a password prompt that ``query`` did not ask for? It is never the launched app: what is typed
    next would go into a password field."""
    app_norm, q_norm = normalize_app_key(app), normalize_app_key(os.path.basename(query.strip()))
    if not _is_secret_app(app_norm):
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


_ENV_PERCENT_RE = re.compile(r"%([^%]+)%")
_WINDOWS_PATHEXT_DEFAULT = ".COM;.EXE;.BAT;.CMD"
_START_APPS_CACHE: list["StartApp"] | None = None

# Bilingual aliases so an English query finds a Spanish-localized Windows app (and vice versa).
_WINDOWS_ALIAS_GROUPS: tuple[frozenset[str], ...] = tuple(
    frozenset(normalize_app_key(alias) for alias in group)
    for group in (
        ("notepad", "Notepad", "Bloc de notas", "Windows Notepad", "Microsoft.WindowsNotepad"),
        ("calculator", "calc", "Calculator", "Calculadora", "Windows Calculator",
         "Microsoft.WindowsCalculator"),
        ("paint", "Paint", "mspaint", "Microsoft Paint", "Microsoft.Paint", "Pintura"),
        ("explorer", "Explorer", "File Explorer", "fileexplorer", "Explorador de archivos",
         "Windows Explorer", "Microsoft.Windows.Explorer"),
        ("edge", "msedge", "Microsoft Edge", "MSEdge", "Microsoft.Edge"),
        ("code", "vscode", "VS Code", "Visual Studio Code", "Microsoft.VisualStudioCode"),
    )
)


def _alias_group(key: str) -> frozenset[str]:
    norm = normalize_app_key(key)
    if not norm:
        return frozenset()
    for group in _WINDOWS_ALIAS_GROUPS:
        if norm in group:
            return group
    return frozenset()


_TITLE_SEGMENT_RE = re.compile(r"\s+[-–—]\s+|:\s+")
_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)
_WIN_EXE_EXTS = (".exe", ".com", ".bat", ".cmd", ".lnk")


def _candidate_alias_keys(text: str) -> tuple[str, ...]:
    text = (text or "").strip()
    if not text:
        return ()
    keys = [normalize_app_key(text)]
    parts = [part for part in _TITLE_SEGMENT_RE.split(text) if part and part.strip()]
    if len(parts) > 1:
        keys.append(normalize_app_key(parts[-1]))
    return tuple(key for key in keys if key)


def windows_alias_match(query: str, candidate: str) -> bool:
    """Do ``query`` and an app name / window title name the same known Windows app across localized names?
    App/process names and the whole title (or its last separator-delimited app segment) must match an alias
    exactly; a mere substring such as ``OpenCode`` for ``code`` or ``Knowledge`` for ``edge`` never matches."""
    group = _alias_group(query)
    if not group or not (candidate or "").strip():
        return False
    return any(key in group for key in _candidate_alias_keys(candidate))


def _windows_candidate_keys(text: str) -> tuple[set[str], set[str]]:
    text = (text or "").strip()
    if not text:
        return set(), set()
    keys = {normalize_app_key(text)}
    low = text.casefold()
    for ext in _WIN_EXE_EXTS:
        if low.endswith(ext):
            keys.add(normalize_app_key(text[:-len(ext)]))
            break
    if "!" in text or "_" in text:  # AppUserModelID package family: Name_hash!App
        package = text.split("!", 1)[0].split("_", 1)[0]
        keys.add(normalize_app_key(package))
    tokens = {normalize_app_key(token) for token in _TOKEN_RE.findall(text)}
    keys.discard("")
    tokens.discard("")
    return keys, tokens


def _windows_match_score(query: str, *candidates: str) -> int:
    q_norm = normalize_app_key(query)
    if not q_norm:
        return 0
    group = _alias_group(query)
    best = 0
    for candidate in candidates:
        keys, tokens = _windows_candidate_keys(candidate)
        if not keys and not tokens:
            continue
        if normalize_app_key(candidate) == q_norm:
            best = max(best, 100)
        if group:
            if keys & group:
                best = max(best, 95)
        elif q_norm in tokens:
            best = max(best, 75)
    return best


@dataclass(frozen=True)
class StartApp:
    name: str
    app_id: str


@dataclass(frozen=True)
class Shortcut:
    name: str
    path: str = ""
    target: str = ""
    arguments: tuple[str, ...] = ()
    app_id: str = ""


def _as_start_app(item: Any) -> StartApp | None:
    if isinstance(item, StartApp):
        return item
    if isinstance(item, Mapping):
        name = item.get("name") or item.get("Name") or ""
        app_id = item.get("app_id") or item.get("appId") or item.get("AppID") or item.get("AppId") or ""
        return StartApp(str(name), str(app_id)) if name and app_id else None
    if isinstance(item, (tuple, list)) and len(item) >= 2:
        return StartApp(str(item[0]), str(item[1]))
    name = getattr(item, "name", None)
    app_id = getattr(item, "app_id", None) or getattr(item, "appId", None) or getattr(item, "AppID", None)
    return StartApp(str(name), str(app_id)) if name and app_id else None


def _as_shortcut(item: Any) -> Shortcut | None:
    if isinstance(item, Shortcut):
        return item
    if isinstance(item, Mapping):
        return Shortcut(
            str(item.get("name") or item.get("Name") or ""),
            str(item.get("path") or ""),
            str(item.get("target") or ""),
            tuple(item.get("arguments") or ()),
            str(item.get("app_id") or item.get("appId") or item.get("AppID") or ""),
        )
    return None


def _default_registry_app_path(name: str) -> str | None:
    try:
        import winreg  # lazy: only exists/needed on Windows
    except ImportError:
        return None
    subkey = rf"Software\Microsoft\Windows\CurrentVersion\App Paths\{name}"
    for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(root, subkey) as key:
                value, _ = winreg.QueryValueEx(key, "")
                if value:
                    return str(value).strip().strip('"')
        except OSError:
            continue
    return None


def _default_start_apps() -> list[StartApp]:
    global _START_APPS_CACHE
    if _START_APPS_CACHE is not None:
        return list(_START_APPS_CACHE)
    script = "[Console]::OutputEncoding=[Text.Encoding]::UTF8; Get-StartApps | ConvertTo-Json -Compress"
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20,
            creationflags=_CREATE_NO_WINDOW if _is_windows() else 0,
        )
    except (OSError, subprocess.SubprocessError):
        _START_APPS_CACHE = []
        return []
    apps: list[StartApp] = []
    if res.returncode == 0 and (res.stdout or "").strip():
        try:
            data = json.loads(res.stdout)
        except ValueError:
            data = None
        if isinstance(data, dict):
            data = [data]
        for item in data or ():
            if not isinstance(item, dict):
                continue
            name = item.get("Name") or item.get("name") or ""
            app_id = item.get("AppID") or item.get("AppId") or item.get("app_id") or ""
            if name and app_id:
                apps.append(StartApp(str(name), str(app_id)))
    _START_APPS_CACHE = apps
    return list(apps)


def _read_lnk_string(data: bytes, pos: int, unicode: bool) -> tuple[str, int]:
    if pos + 2 > len(data):
        return "", len(data)
    count = struct.unpack_from("<H", data, pos)[0]
    pos += 2
    if unicode:
        raw = data[pos:pos + count * 2]
        pos += count * 2
        text = raw.decode("utf-16-le", errors="replace")
    else:
        raw = data[pos:pos + count]
        pos += count
        text = raw.decode("mbcs" if sys.platform == "win32" else "cp1252", errors="replace")
    return text.rstrip("\x00"), min(pos, len(data))


def _read_c_string(data: bytes, offset: int, *, unicode: bool = False) -> str:
    if offset <= 0 or offset >= len(data):
        return ""
    if unicode:
        end = offset
        while end + 1 < len(data):
            if data[end:end + 2] == b"\x00\x00":
                break
            end += 2
        return data[offset:end].decode("utf-16-le", errors="replace").rstrip("\x00")
    end = data.find(b"\x00", offset)
    if end < 0:
        end = len(data)
    return data[offset:end].decode("mbcs" if sys.platform == "win32" else "cp1252", errors="replace")


def parse_windows_lnk(data: bytes) -> tuple[str, list[str], str]:
    """Extract ``(target_path, arguments, app_id)`` from a Windows ``.lnk`` shortcut (best effort, stdlib only)."""
    target, arguments, app_id = "", "", ""
    if len(data) < 0x4C:
        return target, [], app_id
    flags = struct.unpack_from("<I", data, 0x14)[0]
    pos = 0x4C
    if flags & 0x1:  # LinkTargetIDList
        if pos + 2 <= len(data):
            idlist_size = struct.unpack_from("<H", data, pos)[0]
            pos += 2 + idlist_size
    if flags & 0x2 and pos + 8 <= len(data):  # LinkInfo
        info_size, header_size, info_flags = struct.unpack_from("<III", data, pos)
        if info_size >= 8:
            if header_size >= 0x1C and info_flags & 0x1:
                local_off, _network_off = struct.unpack_from("<II", data, pos + 16)
                suffix_off = struct.unpack_from("<I", data, pos + 24)[0]
                if header_size >= 0x24 and pos + 0x24 <= len(data):
                    local_u, suffix_u = struct.unpack_from("<II", data, pos + 28)
                    target = _read_c_string(data, pos + local_u if local_u else 0, unicode=True)
                    suffix = _read_c_string(data, pos + suffix_u if suffix_u else 0, unicode=True)
                else:
                    target = _read_c_string(data, pos + local_off)
                    suffix = _read_c_string(data, pos + suffix_off)
                if suffix:
                    target = ntpath.join(target, suffix) if target else suffix
            if info_size > 0:
                pos += info_size
    unicode_strings = bool(flags & 0x80)
    strings: list[str] = []
    for bit in (0x4, 0x8, 0x10, 0x20, 0x40):  # name, relative, working dir, arguments, icon
        if flags & bit and pos < len(data):
            text, pos = _read_lnk_string(data, pos, unicode_strings)
            strings.append(text)
        else:
            strings.append("")
    if flags & 0x20 and len(strings) > 3:
        arguments = strings[3]
    # EnvironmentVariableDataBlock (target stored as an environment-variable path)
    signature = struct.pack("<I", 0xA0000001)
    sig_pos = data.find(signature)
    if sig_pos >= 0 and sig_pos + 4 + 260 + 520 <= len(data):
        env_u = data[sig_pos + 4 + 260:sig_pos + 4 + 260 + 520].decode("utf-16-le", errors="replace")
        env_ansi = data[sig_pos + 4:sig_pos + 4 + 260].split(b"\x00", 1)[0].decode("latin-1", errors="replace")
        candidate = env_u.split("\x00", 1)[0] or env_ansi
        if candidate:
            target = candidate
    if not app_id and arguments:
        m = re.search(r"shell:AppsFolder\\([^\s\"']+)", arguments, re.IGNORECASE)
        if m:
            app_id = m.group(1)
    if not app_id:
        text_utf16 = data.decode("utf-16-le", errors="ignore")
        m = re.search(r"([A-Za-z0-9][A-Za-z0-9_.-]*_[A-Za-z0-9]+![A-Za-z0-9_.-]+)", text_utf16)
        if m:
            app_id = m.group(1)
    return target, _split_windows_args(arguments) if arguments else [], app_id


class WindowsSources:
    """Injectable Windows sources (environment, filesystem, App Paths registry, Start menu, Start apps)."""

    def __init__(
        self,
        env: Mapping[str, str] | None = None,
        *,
        isfile: Callable[[str], bool] | None = None,
        isdir: Callable[[str], bool] | None = None,
        exists: Callable[[str], bool] | None = None,
        listdir: Callable[[str], list[str]] | None = None,
        read_bytes: Callable[[str], bytes] | None = None,
        registry: Any = None,
        start_apps: Any = None,
        shortcuts: Any = None,
    ) -> None:
        self.env = dict(os.environ if env is None else env)
        self._isfile = isfile or os.path.isfile
        self._isdir = isdir or os.path.isdir
        self._exists = exists or os.path.exists
        self._listdir = listdir or os.listdir
        self._read_bytes = read_bytes
        self._registry = registry
        self._start_apps_source = start_apps
        self._shortcuts_source = shortcuts
        self._start_apps_cache: list[StartApp] | None = None
        self._shortcuts_cache: list[Shortcut] | None = None

    def env_value(self, name: str, default: str = "") -> str:
        if name in self.env:
            return self.env[name]
        low = name.casefold()
        for key, value in self.env.items():
            if key.casefold() == low:
                return value
        return default

    def expand(self, text: str) -> str:
        value = (text or "").strip()
        if not value:
            return value
        value = _ENV_PERCENT_RE.sub(lambda m: self.env_value(m.group(1), m.group(0)), value)
        if value.startswith("~") and (len(value) == 1 or value[1] in "\\/"):
            home = self.env_value("USERPROFILE") or self.env_value("HOME")
            if home:
                value = home + value[1:]
        return value

    def isfile(self, path: str) -> bool:
        try:
            return bool(path) and bool(self._isfile(path))
        except OSError:
            return False

    def isdir(self, path: str) -> bool:
        try:
            return bool(path) and bool(self._isdir(path))
        except OSError:
            return False

    def exists(self, path: str) -> bool:
        try:
            return bool(path) and bool(self._exists(path))
        except OSError:
            return False

    def listdir(self, path: str) -> list[str]:
        return list(self._listdir(path))

    def read_bytes(self, path: str) -> bytes:
        if self._read_bytes is not None:
            return self._read_bytes(path)
        with open(path, "rb") as fh:
            return fh.read()

    def app_path(self, name: str) -> str | None:
        source = self._registry
        if source is None:
            return _default_registry_app_path(name)
        if callable(source) and not hasattr(source, "get"):
            return source(name)
        lookup = getattr(source, "app_path", None) or getattr(source, "lookup", None)
        if callable(lookup):
            return lookup(name)
        if hasattr(source, "get"):
            value = source.get(name)
            if value is None:
                low = name.casefold()
                for key, candidate in getattr(source, "items", lambda: ())():
                    if str(key).casefold() == low:
                        value = candidate
                        break
            return value
        return None

    def start_apps(self) -> list[StartApp]:
        source = self._start_apps_source
        if source is None:
            if self._start_apps_cache is None:
                self._start_apps_cache = _default_start_apps()
            return list(self._start_apps_cache)
        items = source() if callable(source) else source
        return [app for item in items if (app := _as_start_app(item)) is not None]

    def shortcuts(self) -> list[Shortcut]:
        source = self._shortcuts_source
        if source is not None:
            items = source() if callable(source) else source
            return [sc for item in items if (sc := _as_shortcut(item)) is not None]
        if self._shortcuts_cache is not None:
            return list(self._shortcuts_cache)
        found: list[Shortcut] = []
        roots = []
        appdata = self.env_value("APPDATA")
        programdata = self.env_value("ProgramData")
        if appdata:
            roots.append(ntpath.join(appdata, "Microsoft", "Windows", "Start Menu", "Programs"))
        if programdata:
            roots.append(ntpath.join(programdata, "Microsoft", "Windows", "Start Menu", "Programs"))

        def walk(directory: str, depth: int) -> None:
            if depth > 5 or not self.isdir(directory):
                return
            try:
                entries = sorted(self.listdir(directory), key=str.casefold)
            except OSError:
                return
            for entry in entries:
                path = ntpath.join(directory, entry)
                if self.isdir(path):
                    walk(path, depth + 1)
                elif entry.casefold().endswith(".lnk") and self.isfile(path):
                    try:
                        data = self.read_bytes(path)
                    except OSError:
                        continue
                    target, args, app_id = parse_windows_lnk(data)
                    found.append(Shortcut(name=ntpath.splitext(entry)[0], path=path, target=target,
                                          arguments=tuple(args), app_id=app_id))

        for root in roots:
            walk(root, 0)
        self._shortcuts_cache = found
        return list(found)


def _split_windows_args(text: str) -> list[str]:
    """Split a Windows command line into tokens without POSIX shlex backslash/quote processing."""
    tokens: list[str] = []
    buf: list[str] = []
    in_quotes = False
    has_token = False
    for ch in text or "":
        if ch == '"':
            in_quotes = not in_quotes
            has_token = True
        elif ch.isspace() and not in_quotes:
            if has_token:
                tokens.append("".join(buf))
                buf, has_token = [], False
        else:
            buf.append(ch)
            has_token = True
    if has_token:
        tokens.append("".join(buf))
    return tokens


def _find_file_ci(sources: WindowsSources, path: str) -> str | None:
    if not path:
        return None
    path = windows_normalize_path(path)
    parent, base = ntpath.dirname(path), ntpath.basename(path)
    direct = sources.isfile(path)
    if parent and base:
        try:
            if sources.isdir(parent):
                for entry in sources.listdir(parent):
                    if entry.casefold() == base.casefold():
                        candidate = ntpath.join(parent, entry)
                        if sources.isfile(candidate):
                            return candidate
        except OSError:
            pass
    return path if direct else None


def _file_exists(sources: WindowsSources, path: str) -> bool:
    return _find_file_ci(sources, path) is not None


# Only these known graphical launchers may have their .cmd/.bat shim substituted by a same-named .exe.
# Everything else (py, python, perl, bash, node, ...) runs through cmd.exe untouched: fail closed so a
# script is never discarded and agent data reinterpreted as the arbitrary .exe's code.
_WINDOWS_GRAPHICAL_LAUNCHER_STEMS = frozenset({
    "code", "code-insiders", "codium", "cursor", "windsurf",
})


def _resolve_windows_script(script: str, sources: WindowsSources) -> str | None:
    """Resolve a known graphical launcher's ``.cmd``/``.bat`` shim (e.g. VS Code's bin\\code.cmd) to the
    real same-named ``.exe`` if possible. Any other script is left for cmd.exe."""
    script = windows_normalize_path(script)
    script_dir = ntpath.dirname(script)
    stem = ntpath.splitext(ntpath.basename(script))[0]
    if stem.casefold() not in _WINDOWS_GRAPHICAL_LAUNCHER_STEMS:
        return None
    parent = ntpath.dirname(script_dir)
    dirs: list[str] = []
    seen: set[str] = set()
    for base in (script_dir, parent):
        if base and base.casefold() not in seen:
            seen.add(base.casefold())
            dirs.append(base)
        if base and sources.isdir(base):
            try:
                for entry in sources.listdir(base):
                    path = ntpath.join(base, entry)
                    if sources.isdir(path) and path.casefold() not in seen:
                        seen.add(path.casefold())
                        dirs.append(path)
            except OSError:
                pass
    for directory in dirs:
        exe = _find_file_ci(sources, ntpath.join(directory, stem + ".exe"))
        if exe:
            return exe
    try:
        text = sources.read_bytes(script).decode("utf-8", errors="replace")
    except OSError:
        text = ""
    for match in re.finditer(r'"([^"\r\n]*?\.exe)"', text, re.IGNORECASE):
        raw = match.group(1).strip()
        if not raw:
            continue
        offset = raw.replace("%~dp0", script_dir + ("\\" if not script_dir.endswith("\\") else ""))
        candidate = ntpath.normpath(sources.expand(offset))
        if ntpath.splitext(ntpath.basename(candidate))[0].casefold() != stem.casefold():
            continue
        if found := _find_file_ci(sources, candidate):
            return found
    return None


def _windows_cmd_unsafe_reason(script: str, value: str) -> str:
    if ch := windows_cmd_unsafe_char(value):
        return (f"Refusing to launch {script!r} through cmd.exe: {value!r} contains shell "
                f"metacharacter {ch!r}. Rename it or launch the real .exe directly.")
    return ""


def _check_windows_cmd_safe(script: str, args: Sequence[str]) -> None:
    for value in (script, *args):
        if reason := _windows_cmd_unsafe_reason(script, str(value)):
            raise ValueError(reason)


def _windows_script_argv(script: str, args: Sequence[str], sources: WindowsSources) -> list[str]:
    script = windows_normalize_path(script)
    if exe := _resolve_windows_script(script, sources):
        return [exe, *args]
    _check_windows_cmd_safe(script, args)
    comspec = sources.env_value("COMSPEC") or ntpath.join(
        sources.env_value("SystemRoot", r"C:\Windows"), "System32", "cmd.exe")
    # No shell=True: run the cmd.exe interpreter explicitly with /d (no AutoRun), as a list argv.
    return [comspec, "/d", "/c", script, *args]


def _uwp_argv(app_id: str, sources: WindowsSources, extra_args: Sequence[str] = ()) -> list[str]:
    explorer = ntpath.join(sources.env_value("SystemRoot", r"C:\Windows"), "explorer.exe")
    return [explorer, f"shell:AppsFolder\\{app_id}", *extra_args]


def _pathext_order(sources: WindowsSources) -> list[str]:
    raw = sources.env_value("PATHEXT", _WINDOWS_PATHEXT_DEFAULT)
    exts: list[str] = []
    for part in (raw or _WINDOWS_PATHEXT_DEFAULT).split(";"):
        ext = part.strip()
        if not ext:
            continue
        if not ext.startswith("."):
            ext = "." + ext
        if ext.casefold() not in {e.casefold() for e in exts}:
            exts.append(ext)
    # .exe is always tried before launcher scripts (.cmd/.bat), regardless of PATHEXT order.
    exe = next((e for e in exts if e.casefold() == ".exe"), ".exe")
    return [exe, *(e for e in exts if e.casefold() != ".exe")]


def _windows_path_lookup(name: str, sources: WindowsSources) -> str | None:
    if not name or any(sep in name for sep in ("\\", "/")):
        return None
    name = windows_normalize_path(name)
    exts = _pathext_order(sources)
    stem, ext = ntpath.splitext(name)
    if ext and ext.casefold() in {e.casefold() for e in exts} | {".exe", ".cmd", ".bat", ".com"}:
        candidates = [name]
    else:
        candidates = [name + e for e in exts]
    for entry in sources.env_value("PATH", "").split(";"):
        directory = sources.expand(entry.strip().strip('"'))
        if not directory:
            continue
        for filename in candidates:
            found = _find_file_ci(sources, ntpath.join(directory, filename))
            if found:
                return found
    return None


def _windows_registry_names(name: str) -> list[str]:
    base = ntpath.basename(windows_normalize_path(name.strip().strip('"')))
    stem = base[:-4] if base.casefold().endswith(".exe") else base
    out: list[str] = []
    seen: set[str] = set()

    def add(value: str) -> None:
        value = value.strip()
        if not value:
            return
        if not value.casefold().endswith(".exe"):
            value += ".exe"
        low = value.casefold()
        if low not in seen:
            seen.add(low)
            out.append(value)

    add(stem)
    if group := _alias_group(stem):
        for alias in sorted(group, key=len):
            add(alias)
    return out


def _shortcut_target_argv(sc: Shortcut, args: Sequence[str], sources: WindowsSources) -> list[str] | None:
    target = sources.expand(sc.target) if sc.target else ""
    target_base = ntpath.basename(target).casefold() if target else ""
    if sc.app_id and (not target or target_base == "explorer.exe"):
        return _uwp_argv(sc.app_id, sources, args)
    if target:
        found = _find_file_ci(sources, target)
        if found:
            shortcut_args = [*sc.arguments, *args]
            return _windows_argv_for_file(found, shortcut_args, sources)
    if sc.app_id:
        return _uwp_argv(sc.app_id, sources, args)
    return None


def _windows_argv_for_file(path: str, args: Sequence[str], sources: WindowsSources) -> list[str]:
    path = windows_normalize_path(path)
    ext = ntpath.splitext(path)[1].casefold()
    if ext in (".cmd", ".bat"):
        return _windows_script_argv(path, args, sources)
    if ext == ".lnk":
        try:
            target, shortcut_args, app_id = parse_windows_lnk(sources.read_bytes(path))
        except OSError:
            return [path, *args]
        sc = Shortcut(name=ntpath.splitext(ntpath.basename(path))[0], path=path, target=target,
                      arguments=tuple(shortcut_args), app_id=app_id)
        if argv := _shortcut_target_argv(sc, args, sources):
            return argv
    return [path, *args]


def _windows_direct_target(raw: str, sources: WindowsSources) -> tuple[str, list[str]] | None:
    text = raw.strip()
    if not text:
        return None
    if text.startswith('"'):
        end = text.find('"', 1)
        if end > 1:
            path = sources.expand(text[1:end])
            rest = text[end + 1:].strip()
            found = _find_file_ci(sources, path)
            if found:
                return found, _split_windows_args(rest)
    whole = sources.expand(text)
    if found := _find_file_ci(sources, whole):
        return found, []

    def looks_like_path(candidate: str) -> bool:
        normalized = windows_normalize_path(candidate)
        ext = ntpath.splitext(normalized)[1].casefold()
        return ("\\" in candidate or "/" in candidate or ":" in candidate
                or ext in (".exe", ".cmd", ".bat", ".com", ".lnk"))

    spaces = [i for i, ch in enumerate(text) if ch.isspace()]
    for pos in sorted(spaces, reverse=True):
        candidate = text[:pos].strip().strip('"')
        if not candidate or not looks_like_path(candidate):
            continue
        found = _find_file_ci(sources, sources.expand(candidate))
        if found:
            rest = text[pos:].strip()
            return found, _split_windows_args(rest)
    return None


def _resolve_launch_command_windows(
    raw: str,
    *,
    extra_args: Sequence[str],
    sources: WindowsSources,
) -> tuple[list[str], dict[str, str], str]:
    extra = list(extra_args)

    # 1. Direct path (backslashes, spaces, quoted or unquoted with args)
    if direct := _windows_direct_target(raw, sources):
        path, query_args = direct
        return _windows_argv_for_file(path, [*query_args, *extra], sources), {}, f"path:{path}"

    tokens = _split_windows_args(raw)
    if not tokens:
        raise ValueError("App name or command is required.")
    name = sources.expand(tokens[0])
    query_args = tokens[1:]
    full_query = sources.expand(raw.strip().strip('"'))

    # 2. PATH lookup with PATHEXT (.exe preferred; .cmd/.bat resolved to their real .exe when possible)
    if found := _windows_path_lookup(name, sources):
        argv = _windows_argv_for_file(found, [*query_args, *extra], sources)
        return argv, {}, f"bin:{ntpath.basename(name)}"

    # 3. App Paths registry (HKCU and HKLM)
    for reg_name in _windows_registry_names(name):
        value = sources.app_path(reg_name)
        if value:
            path = sources.expand(str(value).strip().strip('"'))
            if path:
                found = _find_file_ci(sources, path) or path
                argv = _windows_argv_for_file(found, [*query_args, *extra], sources)
                return argv, {}, f"app_paths:{reg_name}"

    # 4. Start Menu .lnk shortcuts (%APPDATA% and %ProgramData%)
    shortcut_list = sources.shortcuts()

    def best_shortcut_for(q: str) -> tuple[int, Shortcut] | None:
        best: tuple[int, Shortcut] | None = None
        for sc in shortcut_list:
            score = _windows_match_score(q, sc.name, ntpath.basename(sc.target), sc.app_id)
            if score > 0 and (best is None or score > best[0]):
                best = (score, sc)
        return best

    best_shortcut = best_shortcut_for(name)
    shortcut_args: Sequence[str] = [*query_args, *extra]
    if full_query and full_query.casefold() != name.casefold():
        full_match = best_shortcut_for(full_query)
        if full_match is not None and (best_shortcut is None or full_match[0] >= best_shortcut[0]):
            best_shortcut, shortcut_args = full_match, list(extra)
    if best_shortcut is not None:
        sc = best_shortcut[1]
        if argv := _shortcut_target_argv(sc, list(shortcut_args), sources):
            return argv, {}, f"shortcut:{sc.name}"

    # 5. UWP / Store apps (Start apps with AppUserModelID, launched via explorer shell:AppsFolder)
    start_list = sources.start_apps()

    def best_start_app_for(q: str) -> tuple[int, StartApp] | None:
        best: tuple[int, StartApp] | None = None
        for app in start_list:
            if not app.app_id or app.app_id.casefold().startswith(("http://", "https://")):
                continue
            score = _windows_match_score(q, app.name, app.app_id)
            if score > 0 and (best is None or score > best[0]):
                best = (score, app)
        return best

    best_app = best_start_app_for(name)
    app_args: Sequence[str] = [*query_args, *extra]
    if full_query and full_query.casefold() != name.casefold():
        full_match = best_start_app_for(full_query)
        if full_match is not None and (best_app is None or full_match[0] >= best_app[0]):
            best_app, app_args = full_match, list(extra)
    if best_app is not None:
        app = best_app[1]
        return _uwp_argv(app.app_id, sources, app_args), {}, f"startapp:{app.app_id}"

    raise FileNotFoundError(f"Could not find an installed desktop app or executable matching '{raw}'.")


def resolve_launch_command(
    query: str,
    *,
    extra_args: Sequence[str] = (),
    dirs: Iterable[Path] | None = None,
    which_fn=shutil.which,
    windows_sources: WindowsSources | None = None,
) -> tuple[list[str], dict[str, str], str]:
    """Resolve an app name, ``.desktop`` entry, Windows app/executable or binary into
    ``(argv, extra_env, source_label)``."""
    raw = (query or "").strip()
    if not raw:
        raise ValueError("App name or command is required.")

    if _is_windows() and dirs is None:
        return _resolve_launch_command_windows(
            raw, extra_args=extra_args, sources=windows_sources or WindowsSources())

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


def _find_exe_casefold(directory: str, filename: str) -> str | None:
    if not directory:
        return None
    direct = os.path.join(directory, filename)
    if os.path.isfile(direct):
        return direct
    try:
        for entry in os.listdir(directory):
            if entry.casefold() == filename.casefold():
                path = os.path.join(directory, entry)
                if os.path.isfile(path):
                    return path
    except OSError:
        pass
    return None


def _resolve_script_exe_os(script: str) -> str | None:
    """Resolve a known graphical launcher's .cmd/.bat shim to its real same-named .exe using the current
    OS's path conventions. Any other script is left for cmd.exe."""
    script = windows_normalize_path(script)
    script_dir = os.path.dirname(script)
    stem = os.path.splitext(os.path.basename(script))[0]
    if stem.casefold() not in _WINDOWS_GRAPHICAL_LAUNCHER_STEMS:
        return None
    parent = os.path.dirname(script_dir)
    dirs = [script_dir, parent]
    for base in (script_dir, parent):
        try:
            for entry in os.listdir(base):
                path = os.path.join(base, entry)
                if os.path.isdir(path) and path not in dirs:
                    dirs.append(path)
        except OSError:
            pass
    for directory in dirs:
        if found := _find_exe_casefold(directory, stem + ".exe"):
            return found
    try:
        with open(script, "rb") as fh:
            text = fh.read().decode("utf-8", errors="replace")
    except OSError:
        text = ""
    for match in re.finditer(r'"([^"\r\n]*?\.exe)"', text, re.IGNORECASE):
        raw = match.group(1).strip()
        if not raw:
            continue
        candidate = ntpath.normpath(raw.replace("%~dp0", script_dir + os.path.sep))
        if ntpath.splitext(ntpath.basename(candidate))[0].casefold() != stem.casefold():
            continue
        if os.path.isfile(candidate):
            return candidate
        if found := _find_exe_casefold(os.path.dirname(candidate), os.path.basename(candidate)):
            return found
    return None


def _is_electron_windows(exe: str, path: str | None = None) -> bool:
    found = exe if os.path.isfile(exe) else (shutil.which(exe, path=path) or exe)
    real = os.path.realpath(found)
    if windows_normalize_path(real).casefold().endswith((".cmd", ".bat")):
        if resolved := _resolve_script_exe_os(real):
            real = resolved
    names = {os.path.basename(exe).casefold(), os.path.basename(real).casefold(),
             os.path.splitext(os.path.basename(exe))[0].casefold(),
             os.path.splitext(os.path.basename(real))[0].casefold()}
    exclude = set(CHROMIUM_BINARIES) | {"chrome", "msedge", "microsoft-edge", "edge"}
    if names & exclude:
        return False
    directory = os.path.dirname(real)
    if os.path.isfile(os.path.join(directory, "resources.pak")):
        return True
    # Newer VS Code / Electron installs keep resources.pak in a versioned subfolder next to the .exe
    # (e.g. Microsoft VS Code\5333c1dd67\resources.pak). Do not scan subfolders of Windows' own system
    # directories: System32\Microsoft-Edge-WebView has resources.pak but no arbitrary System32 exe is Electron.
    system_root = os.environ.get("SystemRoot") or os.environ.get("WINDIR") or ""
    directory_real = os.path.realpath(directory)
    system_dirs = set()
    if system_root:
        root_real = os.path.realpath(system_root)
        system_dirs = {root_real.casefold(), os.path.join(root_real, "System32").casefold(),
                       os.path.join(root_real, "SysWOW64").casefold()}
    if directory_real.casefold() not in system_dirs:
        try:
            for entry in os.listdir(directory):
                subdir = os.path.join(directory, entry)
                if os.path.isdir(subdir) and os.path.isfile(os.path.join(subdir, "resources.pak")):
                    return True
        except OSError:
            pass
    return False


def is_electron(exe: str, path: str | None = None) -> bool:
    """An Electron app: an executable (or its launcher script) beside Chromium's resources. Not a browser,
    which draws changing pages up to 29 % slower with its accessibility tree on, and which CDP reads."""
    if _is_windows():
        return _is_electron_windows(exe, path)
    real = os.path.realpath(shutil.which(exe, path=path) or exe)
    if {os.path.basename(exe), os.path.basename(real)} & (CHROMIUM_BINARIES | {"chrome"}):
        return False
    return os.path.isfile(os.path.join(os.path.dirname(real), "resources.pak"))


def _windows_basename(path: str) -> str:
    normalized = windows_normalize_path(str(path).replace("/", "\\"))
    return ntpath.basename(normalized)


def _check_windows_cmd_exe_argv(argv: Sequence[str]) -> None:
    if not argv or _windows_basename(str(argv[0])).casefold() not in ("cmd.exe", "cmd"):
        return
    tokens = [str(token) for token in argv]
    for index in range(1, len(tokens)):
        if tokens[index].casefold() not in ("/c", "/k") or index + 1 >= len(tokens):
            continue
        try:
            _check_windows_cmd_safe(tokens[index + 1], tokens[index + 2:])
        except ValueError as e:
            raise OSError(str(e)) from None
        return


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
    if _is_windows() and argv:
        normalized = windows_normalize_path(str(argv[0]))
        if normalized.casefold().endswith((".cmd", ".bat")):
            if resolved := _resolve_script_exe_os(normalized):
                argv = [resolved, *argv[1:]]
        if windows_is_direct_exe(str(argv[0])):
            _check_windows_cmd_exe_argv(argv)
        else:
            try:
                _check_windows_cmd_safe(str(argv[0]), argv[1:])
            except ValueError as e:
                raise OSError(str(e)) from None
    if argv and is_electron(argv[0], env.get("PATH")):
        env.setdefault("ACCESSIBILITY_ENABLED", "1")  # else the flag does nothing where the desktop's switch is off
        if not any(a.startswith(A11Y_FLAG) for a in argv):
            argv = [argv[0], A11Y_FLAG, *argv[1:]]
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "env": env,
    }
    if _is_windows():
        kwargs["creationflags"] = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    proc = popen_fn(list(argv), **kwargs)
    return int(proc.pid)
