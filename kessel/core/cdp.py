"""Chrome DevTools Protocol bridge for Chromium-family browsers and Electron apps.

Stdlib-only and OS-agnostic. A dedicated, opt-in browser instance (never the
user's personal profile) is launched with a loopback-only remote debugging
port; Kessel then reads the DOM and acts on it over a minimal RFC 6455
WebSocket client. The whole feature sits behind a tiny JSON toggle file so it
costs zero network calls while disabled.
"""

from __future__ import annotations

import base64
import difflib
import hashlib
import http.client
import json
import ntpath
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .types import ActionResult, Element, Rect, Snapshot, Window
from .winpath import windows_cmd_unsafe_char, windows_is_direct_exe

ENV_CONFIG = "KESSEL_CDP_CONFIG"
ENV_PINNED = "KESSEL_PINNED_DISPLAY"  # set when this process may only touch the screen it names
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")
MIN_PORT = 1024
MAX_PORT = 65535
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_MESSAGE_BYTES = 64 * 1024 * 1024
MAX_HANDSHAKE_BYTES = 64 * 1024
PAGE_TEXT_TIMEOUT_S = 1.0  # a page blocked by alert() never answers
MAX_PAGE_BLOCKS = 1500
MAX_PAGE_CHARS = 100_000

_OP_CONT, _OP_TEXT, _OP_BINARY = 0x0, 0x1, 0x2
_OP_CLOSE, _OP_PING, _OP_PONG = 0x8, 0x9, 0xA

_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_BROWSER_TOKENS = ("chromium", "brave", "chrome", "vivaldi", "edge", "electron")
_TITLE_SUFFIX = re.compile(
    r"\s+[-–—]\s+(?:brave(?: browser)?|chromium|google chrome|chrome|"
    r"vivaldi|microsoft edge|electron)(?:\s*\(.*\))?\s*$",
    re.IGNORECASE,
)
_BROWSER_BINARIES = {
    "brave": ("brave", "brave-browser", "brave-origin"),
    "chromium": ("chromium", "chromium-browser"),
    "chrome": ("google-chrome", "google-chrome-stable", "chrome"),
    "edge": ("msedge", "msedge.exe", "microsoft-edge", "microsoft-edge-stable"),
    "vivaldi": ("vivaldi", "vivaldi-stable", "vivaldi.exe"),
}
_WINDOWS_BROWSER_RELPATHS = {
    "brave": (("BraveSoftware", "Brave-Browser", "Application", "brave.exe"),),
    "chrome": (("Google", "Chrome", "Application", "chrome.exe"),),
    "chromium": (
        ("Chromium", "Application", "chrome.exe"),
        ("Chromium", "Application", "chromium.exe"),
    ),
    "edge": (("Microsoft", "Edge", "Application", "msedge.exe"),),
    "vivaldi": (("Vivaldi", "Application", "vivaldi.exe"),),
}
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
_CREATE_NO_WINDOW = 0x08000000


class CdpError(Exception):
    """Any CDP transport, protocol, or configuration failure."""


class CdpSecurityError(CdpError):
    """A request violated the loopback-only or dedicated-profile guarantees."""


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


def _is_windows(platform: str | None = None) -> bool:
    if platform is not None:
        plat = str(platform).lower()
        return plat in ("win32", "nt", "windows") or plat.startswith("win")
    return os.name == "nt" or sys.platform.lower() in ("win32", "nt", "windows")


def _env_value(env: Mapping[str, str] | None, key: str) -> str:
    source = os.environ if env is None else env
    if key in source:
        return source.get(key) or ""
    wanted = key.casefold()
    for name, value in source.items():
        if str(name).casefold() == wanted:
            return str(value or "")
    return ""


def _home_dir(env: Mapping[str, str] | None) -> Path:
    raw = _env_value(env, "USERPROFILE") or _env_value(env, "HOME")
    if raw:
        return Path(raw)
    return Path.home()


def _join_path(base: str | Path, *parts: str) -> Path:
    text = str(base)
    if os.name == "nt" or "\\" in text or (len(text) > 1 and text[1] == ":"):
        return Path(ntpath.normpath(ntpath.join(text, *parts)))
    return Path(text).joinpath(*parts)


def _local_appdata_dir(env: Mapping[str, str] | None = None) -> str:
    raw = _env_value(env, "LOCALAPPDATA")
    if raw:
        return raw
    return str(_home_dir(env) / "AppData" / "Local")


def _appdata_dir(env: Mapping[str, str] | None = None) -> str:
    raw = _env_value(env, "APPDATA")
    if raw:
        return raw
    return str(_home_dir(env) / "AppData" / "Roaming")


def _default_profile_dir(
    env: Mapping[str, str] | None = None, platform: str | None = None
) -> str:
    if _is_windows(platform):
        return str(_join_path(_local_appdata_dir(env), "kessel", "brave-cdp-profile"))
    base = _env_value(env, "XDG_DATA_HOME") or str(_home_dir(env) / ".local/share")
    return str(_join_path(base, "kessel", "brave-cdp-profile"))


def default_config_path(
    env: Mapping[str, str] | None = None, platform: str | None = None
) -> Path:
    override = _env_value(env, ENV_CONFIG)
    if override:
        return Path(override).expanduser()
    if _is_windows(platform):
        return _join_path(_appdata_dir(env), "kessel", "cdp.json")
    base = _env_value(env, "XDG_CONFIG_HOME") or str(_home_dir(env) / ".config")
    return _join_path(base, "kessel", "cdp.json")


def _default_browser(
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
    *,
    which: Callable[[str], str | None] | None = None,
    isfile: Callable[[str], bool] | None = None,
) -> str:
    if not _is_windows(platform):
        return "brave"
    for name in ("brave", "edge", "chrome", "chromium", "vivaldi"):
        if env is None and platform is None and which is None and isfile is None:
            found = resolve_browser_binary(name)
        else:
            found = resolve_browser_binary(
                name, env=env, platform=platform, which=which, isfile=isfile
            )
        if found:
            return name
    return "edge"


@dataclass
class CdpConfig:
    enabled: bool = False
    host: str = "127.0.0.1"
    port: int = 9222
    profile_dir: str = field(default_factory=_default_profile_dir)
    browser: str = field(default_factory=_default_browser)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def validate_loopback_host(host: str) -> str:
    if not isinstance(host, str) or host.strip().lower() not in LOOPBACK_HOSTS:
        raise CdpSecurityError(
            f"CDP host {host!r} is not loopback; only {', '.join(LOOPBACK_HOSTS)} are allowed."
        )
    return host.strip().lower()


def validate_http_url(url: str) -> str:
    """Allow only plain http(s) URLs; reject option-like strings and file:/javascript:/data: schemes."""
    if not isinstance(url, str) or not url.strip():
        raise CdpSecurityError("URL must be a non-empty string.")
    text = url.strip()
    if text.startswith("-"):
        raise CdpSecurityError(f"Refusing URL {url!r}: looks like a command-line option.")
    parsed = urlparse(text)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise CdpSecurityError(f"Refusing URL {url!r}: only http:// and https:// URLs are allowed.")
    return text


def _validate_port(port: Any) -> int:
    if isinstance(port, bool) or not isinstance(port, int) or not MIN_PORT <= port <= MAX_PORT:
        raise CdpError(f"CDP port {port!r} must be an integer in {MIN_PORT}..{MAX_PORT}.")
    return port


def _forbidden_profile_roots(
    env: Mapping[str, str] | None = None, platform: str | None = None
) -> tuple[list[Path], list[Path]]:
    """Return (exact-match paths, paths that also forbid ancestors and descendants)."""
    home = Path.home()
    cfg = home / ".config"
    exact = [Path(home.anchor or "/"), home]
    guarded = [
        cfg / "BraveSoftware" / "Brave-Browser",
        cfg / "chromium",
        cfg / "vivaldi",
        cfg / "microsoft-edge",
        home / "Library" / "Application Support" / "BraveSoftware",
        home / "Library" / "Application Support" / "Google" / "Chrome",
        home / "Library" / "Application Support" / "Chromium",
        home / "AppData" / "Local" / "BraveSoftware",
        home / "AppData" / "Local" / "Chromium",
        home / "AppData" / "Local" / "Google" / "Chrome",
        home / "AppData" / "Local" / "Microsoft" / "Edge",
        home / "AppData" / "Local" / "Vivaldi",
        home / "AppData" / "Roaming" / "BraveSoftware",
        home / "AppData" / "Roaming" / "Chromium",
        home / "AppData" / "Roaming" / "Google" / "Chrome",
        home / "AppData" / "Roaming" / "Microsoft" / "Edge",
        home / "AppData" / "Roaming" / "Vivaldi",
    ]
    local = _env_value(env, "LOCALAPPDATA")
    if local:
        local_root = Path(local)
        guarded.extend([
            local_root / "BraveSoftware",
            local_root / "Chromium",
            local_root / "Google" / "Chrome",
            local_root / "Google" / "Chrome Beta",
            local_root / "Microsoft" / "Edge",
            local_root / "Vivaldi",
        ])
    roaming = _env_value(env, "APPDATA")
    if roaming:
        roaming_root = Path(roaming)
        guarded.extend([
            roaming_root / "BraveSoftware",
            roaming_root / "Chromium",
            roaming_root / "Google" / "Chrome",
            roaming_root / "Microsoft" / "Edge",
            roaming_root / "Vivaldi",
        ])
    try:
        guarded.extend(p for p in cfg.iterdir() if p.name.startswith("google-chrome"))
    except OSError:
        pass
    guarded.append(cfg / "google-chrome")
    return exact, guarded


def _resolve(path: Path) -> Path:
    try:
        return path.expanduser().resolve()
    except (OSError, RuntimeError):
        return path.expanduser().absolute()


def validate_profile_dir(
    profile_dir: str | Path,
    *,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> Path:
    if not str(profile_dir).strip():
        raise CdpSecurityError("CDP profile_dir must not be empty.")
    target = _resolve(Path(profile_dir))
    exact, guarded = _forbidden_profile_roots(env=env, platform=platform)
    for bad in exact:
        if target == _resolve(bad):
            raise CdpSecurityError(f"Refusing CDP profile_dir {str(target)!r}: too broad.")
    for bad in guarded:
        bad = _resolve(bad)
        if target == bad or bad in target.parents or target in bad.parents:
            raise CdpSecurityError(
                f"Refusing CDP profile_dir {str(target)!r}: overlaps personal browser profile {str(bad)!r}."
            )
    return target


def load_cdp_config(
    path: str | Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> CdpConfig:
    """Load the toggle file; missing/corrupt files yield the disabled default.

    A parseable file with a non-loopback host or invalid port raises, so a
    tampered config can never silently widen the attack surface.
    """
    cfg_path = (
        Path(path).expanduser()
        if path
        else default_config_path(env=env, platform=platform)
    )
    base = CdpConfig(
        profile_dir=_default_profile_dir(env=env, platform=platform),
        browser=_default_browser(env=env, platform=platform),
    )
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return base
    if not isinstance(raw, dict):
        return base
    host = raw.get("host", base.host)
    port = raw.get("port", base.port)
    profile = raw.get("profile_dir", base.profile_dir)
    browser = raw.get("browser", base.browser)
    cfg = CdpConfig(
        enabled=raw.get("enabled") is True,
        host=validate_loopback_host(host),
        port=_validate_port(port),
        profile_dir=str(Path(profile).expanduser()) if isinstance(profile, str) and profile else base.profile_dir,
        browser=browser if isinstance(browser, str) and browser.strip() else base.browser,
    )
    return cfg


def save_cdp_config(
    cfg: CdpConfig,
    path: str | Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> Path:
    validate_loopback_host(cfg.host)
    _validate_port(cfg.port)
    target = (
        Path(path).expanduser()
        if path
        else default_config_path(env=env, platform=platform)
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".cdp-", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(cfg.to_dict(), fh, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return target


def _load_or_default(path: str | Path | None) -> CdpConfig:
    try:
        return load_cdp_config(path)
    except CdpError:
        return CdpConfig()


def set_cdp_enabled(enabled: bool, path: str | Path | None = None) -> CdpConfig:
    cfg = _load_or_default(path)
    cfg.enabled = bool(enabled)
    save_cdp_config(cfg, path)
    return cfg


def toggle_cdp(path: str | Path | None = None) -> CdpConfig:
    return set_cdp_enabled(not _load_or_default(path).enabled, path)


# ---------------------------------------------------------------------------
# Browser launch
# ---------------------------------------------------------------------------


def _browser_family(name: str) -> str | None:
    key = name.strip().lower()
    if key in _BROWSER_BINARIES:
        return key
    for family, aliases in _BROWSER_BINARIES.items():
        if key in {alias.lower() for alias in aliases}:
            return family
    return None


def _windows_browser_roots(env: Mapping[str, str] | None) -> list[str]:
    drive = (_env_value(env, "SystemDrive") or "C:").rstrip("\\/")
    program_files = (
        _env_value(env, "PROGRAMFILES")
        or _env_value(env, "PROGRAMW6432")
        or f"{drive}\\Program Files"
    )
    program_files_x86 = (
        _env_value(env, "PROGRAMFILES(X86)")
        or f"{drive}\\Program Files (x86)"
    )
    local = _local_appdata_dir(env)
    return [program_files, program_files_x86, local]


def resolve_browser_binary(
    browser: str,
    *,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
    which: Callable[[str], str | None] | None = None,
    isfile: Callable[[str], bool] | None = None,
) -> str | None:
    name = (browser or "").strip()
    candidates = _BROWSER_BINARIES.get(name.lower(), (name,) if name else ())
    for cand in candidates:
        if which is not None:
            found = which(cand)
        elif env is None:
            found = shutil.which(cand)
        else:
            env_path = _env_value(env, "PATH")
            if not env_path:
                found = None
            else:
                try:
                    found = shutil.which(cand, path=env_path)
                except TypeError:
                    found = shutil.which(cand)
        if found:
            return found
    if not name or not _is_windows(platform):
        return None
    family = _browser_family(name)
    relpaths = _WINDOWS_BROWSER_RELPATHS.get(family or "")
    if not relpaths:
        return None
    isfile_fn = os.path.isfile if isfile is None else isfile
    for root in _windows_browser_roots(env):
        for rel in relpaths:
            candidate = _join_path(root, *rel)
            if isfile_fn(str(candidate)):
                return str(candidate)
    return None


def _http_get_json(host: str, port: int, path: str, timeout: float) -> Any:
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request("GET", path, headers={"Host": f"{host}:{port}"})
        resp = conn.getresponse()
        body = resp.read()
        if resp.status != 200:
            raise CdpError(f"GET {path} returned HTTP {resp.status}")
        return json.loads(body.decode("utf-8"))
    except (OSError, http.client.HTTPException, ValueError) as exc:
        raise CdpError(f"GET {path} failed: {exc}") from exc
    finally:
        conn.close()


def _is_reachable(host: str, port: int, timeout: float) -> bool:
    try:
        _http_get_json(host, port, "/json/version", timeout)
        return True
    except CdpError:
        return False


def needs_basic_password_store(env: Any = None) -> bool:
    """True on a private D-Bus session (``dbus-run-session``, e.g. Hermes' Bot Screen): no Secret Service
    answers there and Chromium blocks every page load waiting for its OSCrypt key ("Cargando..." forever).
    The user's login bus (``/run/user/<uid>/bus``) keeps the keyring, so saved cookies stay readable."""
    source = os.environ if env is None else env
    addr = source.get("DBUS_SESSION_BUS_ADDRESS") or ""
    if not addr or not hasattr(os, "getuid"):
        return False
    return f"unix:path=/run/user/{os.getuid()}/bus" not in addr


def launch_cdp_browser(
    cfg: CdpConfig | None = None,
    *,
    config_path: str | Path | None = None,
    url: str | None = None,
    spawn: bool = True,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> dict[str, Any]:
    is_win = _is_windows(platform)
    cfg = cfg or load_cdp_config(config_path, env=env, platform=platform)
    host = validate_loopback_host(cfg.host)
    port = _validate_port(cfg.port)
    profile = validate_profile_dir(cfg.profile_dir, env=env, platform=platform)
    info: dict[str, Any] = {
        "host": host,
        "port": port,
        "profile_dir": str(profile),
        "browser": cfg.browser,
    }
    if _is_reachable(host, port, 0.3):
        return {"ok": True, "already_running": True, **info}
    clean_url = url.strip() if url is not None else None
    if clean_url is not None and (
        clean_url.startswith("-") or (is_win and clean_url.startswith("/"))
    ):
        raise CdpError(f"Refusing URL {url!r}: looks like a command-line option.")
    if env is None and platform is None:
        binary = resolve_browser_binary(cfg.browser)
    else:
        binary = resolve_browser_binary(cfg.browser, env=env, platform=platform)
    if binary is None:
        return {
            "ok": False,
            "already_running": False,
            "code": "browser_not_found",
            "message": f"Could not find a {cfg.browser!r} executable on PATH.",
            **info,
        }
    argv = [
        binary,
        f"--remote-debugging-address={host}",
        f"--remote-debugging-port={port}",
        f"--user-data-dir={profile}",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    if needs_basic_password_store(env):
        argv.append("--password-store=basic")
    if clean_url:
        argv.append(clean_url)
    result = {"ok": True, "already_running": False, "spawned": False, "argv": argv, **info}
    if is_win and not windows_is_direct_exe(str(binary)):
        for value in (binary, *argv[1:]):
            if ch := windows_cmd_unsafe_char(str(value)):
                message = (
                    f"Refusing to launch {binary!r} through cmd.exe: {str(value)!r} contains shell "
                    f"metacharacter {ch!r}. Launch the real .exe directly or remove the metacharacter."
                )
                return {**result, "ok": False, "code": "spawn_failed", "message": message}
    if not spawn:
        return result
    profile.mkdir(parents=True, exist_ok=True)
    kwargs: dict[str, Any] = {}
    if is_win:
        kwargs["creationflags"] = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            **kwargs,
        )
    except OSError as exc:
        return {**result, "ok": False, "code": "spawn_failed", "message": str(exc)}
    return {**result, "spawned": True, "pid": proc.pid}


def _argv_has_profile(raw: bytes, needle: bytes, profile_bytes: bytes) -> bool:
    tokens = [t for t in raw.split(b"\0") if t]
    if len(tokens) > 1:  # standard NUL-separated argv
        if needle in tokens:
            return True
        return any(t == b"--user-data-dir" and nxt == profile_bytes for t, nxt in zip(tokens, tokens[1:]))
    if len(tokens) == 1:  # Chromium rewrites its cmdline as one space-joined string
        line, start = tokens[0], 0
        while (i := line.find(needle, start)) != -1:
            end = i + len(needle)
            if (i == 0 or line[i - 1 : i] == b" ") and (end == len(line) or line[end : end + 1] == b" "):
                return True
            start = i + 1
    return False


def _windows_process_list() -> list[tuple[int, str]]:
    """``(pid, command line)`` for running processes via CIM (stdlib-only, no extra packages)."""
    script = (
        "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
        "Get-CimInstance Win32_Process | Select-Object ProcessId,CommandLine | "
        "ConvertTo-Json -Compress"
    )
    kwargs: dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = _CREATE_NO_WINDOW
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            **kwargs,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if res.returncode != 0 or not (res.stdout or "").strip():
        return []
    try:
        data = json.loads(res.stdout)
    except ValueError:
        return []
    if isinstance(data, dict):
        data = [data]
    out: list[tuple[int, str]] = []
    for item in data or ():
        if not isinstance(item, dict):
            continue
        pid, cmdline = item.get("ProcessId"), item.get("CommandLine")
        if isinstance(pid, int) and isinstance(cmdline, str):
            out.append((pid, cmdline))
    return out


def _windows_cmdline_has_profile(cmdline: str, profile: str) -> bool:
    target = ntpath.normcase(ntpath.normpath(profile))
    pattern = (
        r'"--user-data-dir=([^"]*)"'
        r'|--user-data-dir="([^"]*)"'
        r'|--user-data-dir=([^\s"]+)'
        r'|"--user-data-dir\s+([^"]*)"'
        r'|--user-data-dir\s+"([^"]*)"'
        r'|--user-data-dir\s+([^\s"]+)'
    )
    for match in re.finditer(pattern, cmdline, re.IGNORECASE):
        value = next((g for g in match.groups() if g is not None), None)
        if value is not None and ntpath.normcase(ntpath.normpath(value)) == target:
            return True
    return False


def isolated_browser_pids(
    profile: str | Path,
    proc_root: str | Path = "/proc",
    *,
    platform: str | None = None,
    processes: Callable[[], Iterable[tuple[int, str]]] | Iterable[tuple[int, str]] | None = None,
) -> list[int]:
    """PIDs whose argv holds exactly ``--user-data-dir=<profile>``: only Kessel's isolated browser matches."""
    self_pid = os.getpid()
    pids: list[int] = []
    use_windows = _is_windows(platform) and (
        processes is not None or str(proc_root) == "/proc"
    )
    if use_windows:
        if processes is None:
            entries = _windows_process_list()
        elif callable(processes):
            entries = processes()
        else:
            entries = processes
        for pid, cmdline in entries:
            if int(pid) != self_pid and _windows_cmdline_has_profile(cmdline, str(profile)):
                pids.append(int(pid))
        return sorted(pids)
    profile_bytes = str(profile).encode()
    needle = b"--user-data-dir=" + profile_bytes
    try:
        entries = list(Path(proc_root).iterdir())
    except OSError:
        return pids
    for entry in entries:
        if not entry.name.isdigit() or int(entry.name) == self_pid:
            continue
        try:
            raw = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        if _argv_has_profile(raw, needle, profile_bytes):
            pids.append(int(entry.name))
    return sorted(pids)


def _browser_cdp_pid(host: str, port: int, timeout: float) -> int | None:
    """PID of the browser process behind ``host:port`` as it reports it itself, ``None`` when unknown."""
    info = _http_get_json(host, port, "/json/version", timeout)
    ws_url = str(info.get("webSocketDebuggerUrl") or "") if isinstance(info, dict) else ""
    if not ws_url:
        return None
    with CdpWebSocket(ws_url, timeout=timeout) as ws:
        procs = ws.send_command("SystemInfo.getProcessInfo", timeout=timeout)
        for p in procs.get("processInfo") or ():
            if p.get("type") == "browser" and isinstance(p.get("id"), int):
                return p["id"]
    return None


def _browser_close_via_cdp(host: str, port: int, timeout: float) -> None:
    info = _http_get_json(host, port, "/json/version", timeout)
    ws_url = str(info.get("webSocketDebuggerUrl") or "") if isinstance(info, dict) else ""
    if not ws_url:
        raise CdpError("No browser WebSocket URL in /json/version.")
    with CdpWebSocket(ws_url, timeout=timeout) as ws:
        try:
            ws.send_command("Browser.close", timeout=timeout)
        except CdpError:
            pass  # the exiting browser may drop the socket before answering; survivors get SIGTERM


def close_cdp_browser(
    cfg: CdpConfig | None = None,
    *,
    config_path: str | Path | None = None,
    timeout: float = 5.0,
    proc_root: str | Path = "/proc",
    kill: Callable[[int, int], None] = os.kill,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> dict[str, Any]:
    """Close Kessel's isolated browser (never a personal one) and report what happened.

    Only processes whose argv carries exactly ``--user-data-dir=<validated cfg.profile_dir>`` are ever
    touched. ``Browser.close`` goes first, and only when the endpoint's browser PID is such a process;
    survivors get SIGTERM. Never SIGKILL.
    """
    import signal

    cfg = cfg or load_cdp_config(config_path, env=env, platform=platform)
    host = validate_loopback_host(cfg.host)
    port = _validate_port(cfg.port)
    profile = validate_profile_dir(cfg.profile_dir, env=env, platform=platform)
    info: dict[str, Any] = {"host": host, "port": port, "profile_dir": str(profile)}
    pids = isolated_browser_pids(profile, proc_root, platform=platform)
    if not pids:
        return {"ok": True, "closed": False, "reason": "not_running", **info}
    method = None
    if _is_reachable(host, port, 0.3):
        try:
            if _browser_cdp_pid(host, port, timeout) in pids:
                _browser_close_via_cdp(host, port, timeout)
                method = "Browser.close"
        except (CdpError, OSError):
            method = None
    deadline = time.monotonic() + timeout

    def _wait() -> list[int]:
        left = isolated_browser_pids(profile, proc_root, platform=platform)
        while left and time.monotonic() < deadline:
            time.sleep(0.1)
            left = isolated_browser_pids(profile, proc_root, platform=platform)
        return left

    left = _wait() if method else pids
    if left:
        for pid in left:
            try:
                kill(pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError, OSError):
                pass
        deadline = time.monotonic() + timeout
        method = f"{method}+SIGTERM" if method else "SIGTERM"
        left = _wait()
    return {"ok": not left, "closed": not left, "method": method, "pids": pids, "remaining": left, **info}


# ---------------------------------------------------------------------------
# RFC 6455 WebSocket client
# ---------------------------------------------------------------------------


def _mask(payload: bytes, key: bytes) -> bytes:
    n = len(payload)
    if not n:
        return payload
    stream = (key * (n // 4 + 1))[:n]
    return (int.from_bytes(payload, "big") ^ int.from_bytes(stream, "big")).to_bytes(n, "big")


class CdpWebSocket:
    """Minimal loopback-only WebSocket client speaking CDP JSON messages."""

    def __init__(self, url: str, *, timeout: float = 5.0) -> None:
        self.url = url
        self.timeout = timeout
        self._sock: socket.socket | None = None
        self._buf = b""
        self._next_id = 0

    def __enter__(self) -> "CdpWebSocket":
        return self.connect()

    def __exit__(self, *exc: object) -> None:
        self.close()

    def connect(self) -> "CdpWebSocket":
        parsed = urlparse(self.url)
        if parsed.scheme != "ws":
            raise CdpError(f"Unsupported WebSocket scheme {parsed.scheme!r}; only ws:// is allowed.")
        host = validate_loopback_host(parsed.hostname or "")
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        try:
            sock = socket.create_connection((host, port), timeout=self.timeout)
        except OSError as exc:
            raise CdpError(f"Cannot connect to {host}:{port}: {exc}") from exc
        self._sock = sock
        try:
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            netloc = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
            request = (
                f"GET {path} HTTP/1.1\r\nHost: {netloc}\r\nUpgrade: websocket\r\n"
                f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                "Sec-WebSocket-Version: 13\r\n\r\n"
            )
            sock.sendall(request.encode("ascii"))
            self._finish_handshake(key)
        except BaseException:
            self.close()
            raise
        return self

    def _finish_handshake(self, key: str) -> None:
        deadline = self.timeout
        assert self._sock is not None
        self._sock.settimeout(deadline)
        data = b""
        try:
            while b"\r\n\r\n" not in data:
                chunk = self._sock.recv(4096)
                if not chunk:
                    raise CdpError("Connection closed during WebSocket handshake.")
                data += chunk
                if len(data) > MAX_HANDSHAKE_BYTES:
                    raise CdpError("WebSocket handshake response too large.")
        except OSError as exc:
            raise CdpError(f"WebSocket handshake failed: {exc}") from exc
        head, _, rest = data.partition(b"\r\n\r\n")
        self._buf = rest
        lines = head.decode("latin-1").split("\r\n")
        parts = lines[0].split(" ", 2)
        if len(parts) < 2 or parts[1] != "101":
            raise CdpError(f"WebSocket upgrade refused: {lines[0]!r}")
        headers = {}
        for line in lines[1:]:
            name, _, value = line.partition(":")
            headers[name.strip().lower()] = value.strip()
        expected = base64.b64encode(hashlib.sha1((key + WS_GUID).encode("ascii")).digest()).decode("ascii")
        if headers.get("sec-websocket-accept") != expected:
            raise CdpError("Sec-WebSocket-Accept mismatch in handshake.")

    def close(self) -> None:
        sock, self._sock = self._sock, None
        if sock is None:
            return
        try:
            sock.sendall(self._frame(_OP_CLOSE, struct.pack(">H", 1000)))
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass

    # -- framing ----------------------------------------------------------

    @staticmethod
    def _frame(opcode: int, payload: bytes) -> bytes:
        n = len(payload)
        head = bytes([0x80 | opcode])
        if n < 126:
            head += bytes([0x80 | n])
        elif n <= 0xFFFF:
            head += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            head += bytes([0x80 | 127]) + struct.pack(">Q", n)
        key = os.urandom(4)
        return head + key + _mask(payload, key)

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        if self._sock is None:
            raise CdpError("WebSocket is not connected.")
        try:
            self._sock.sendall(self._frame(opcode, payload))
        except OSError as exc:
            raise CdpError(f"WebSocket send failed: {exc}") from exc

    def _recv_exact(self, n: int, deadline: float) -> bytes:
        import time

        sock = self._sock
        if sock is None:
            raise CdpError("WebSocket is not connected.")
        while len(self._buf) < n:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CdpError("Timed out waiting for CDP response.")
            sock.settimeout(remaining)
            try:
                chunk = sock.recv(max(65536, n - len(self._buf)))
            except socket.timeout as exc:
                raise CdpError("Timed out waiting for CDP response.") from exc
            except OSError as exc:
                raise CdpError(f"WebSocket receive failed: {exc}") from exc
            if not chunk:
                raise CdpError("WebSocket closed by peer.")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def _read_frame(self, deadline: float) -> tuple[bool, int, bytes]:
        b0, b1 = self._recv_exact(2, deadline)
        fin, opcode = bool(b0 & 0x80), b0 & 0x0F
        length = b1 & 0x7F
        if length == 126:
            (length,) = struct.unpack(">H", self._recv_exact(2, deadline))
        elif length == 127:
            (length,) = struct.unpack(">Q", self._recv_exact(8, deadline))
        if length > MAX_MESSAGE_BYTES:
            raise CdpError("WebSocket frame exceeds size limit.")
        key = self._recv_exact(4, deadline) if b1 & 0x80 else b""
        payload = self._recv_exact(length, deadline)
        if key:
            payload = _mask(payload, key)
        return fin, opcode, payload

    def recv_text(self, deadline: float) -> str:
        """Read one complete data message, answering pings and honoring close."""
        chunks: list[bytes] = []
        total = 0
        while True:
            fin, opcode, payload = self._read_frame(deadline)
            if opcode == _OP_PING:
                self._send_frame(_OP_PONG, payload)
                continue
            if opcode == _OP_PONG:
                continue
            if opcode == _OP_CLOSE:
                try:
                    self._send_frame(_OP_CLOSE, payload[:2])
                except CdpError:
                    pass
                raise CdpError("WebSocket closed by peer.")
            if opcode in (_OP_TEXT, _OP_BINARY, _OP_CONT):
                chunks.append(payload)
                total += len(payload)
                if total > MAX_MESSAGE_BYTES:
                    raise CdpError("WebSocket message exceeds size limit.")
                if fin:
                    break
            else:
                raise CdpError(f"Unsupported WebSocket opcode {opcode}.")
        try:
            return b"".join(chunks).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise CdpError("WebSocket message is not valid UTF-8.") from exc

    # -- CDP --------------------------------------------------------------

    def send_command(
        self, method: str, params: dict[str, Any] | None = None, timeout: float = 5.0
    ) -> dict[str, Any]:
        import time

        self._next_id += 1
        msg_id = self._next_id
        self._send_frame(
            _OP_TEXT,
            json.dumps({"id": msg_id, "method": method, "params": params or {}}).encode("utf-8"),
        )
        deadline = time.monotonic() + timeout
        while True:
            try:
                msg = json.loads(self.recv_text(deadline))
            except ValueError:
                continue
            if not isinstance(msg, dict) or msg.get("id") != msg_id:
                continue  # async event or foreign response
            err = msg.get("error")
            if err:
                detail = err.get("message", err) if isinstance(err, dict) else err
                raise CdpError(f"{method} failed: {detail}")
            result = msg.get("result")
            return result if isinstance(result, dict) else {}


# ---------------------------------------------------------------------------
# DOM scripts (the marker comments make each script identifiable in logs/tests)
# ---------------------------------------------------------------------------

_LOOKUP_JS = (
    "function kfind(id){var el=document.querySelector('[data-kessel-id=\"'+id+'\"]');"
    "return el&&el.isConnected?el:null;}"
)

# Label priority: aria-label > aria-labelledby > visible text > visually-hidden / display:none text (the
# ``<span>Search</span>`` of a collapsed responsive toggle) > <svg><title> / <img alt> > title (minus the
# MediaWiki ``[alt-shift-f]`` accesskey hint) > placeholder.
_LABEL_JS = (
    "function labelOf(el){"
    "function nt(x){return String(x||'').replace(/\\s+/g,' ').trim();}"
    "var t=el.tagName.toLowerCase(),s=nt(el.getAttribute('aria-label'));"
    "if(!s){var lb=el.getAttribute('aria-labelledby');"
    "if(lb)s=nt(lb.split(/\\s+/).map(function(i){var n=document.getElementById(i);return n?n.textContent:'';}).join(' '));}"
    "if(!s&&el.labels&&el.labels.length)s=nt(el.labels[0].textContent);"
    "if(!s&&t==='input'&&['button','submit','reset'].indexOf((el.type||'').toLowerCase())>=0)s=nt(el.value);"
    "var ttl=nt(el.getAttribute('title')).replace(/\\s*\\x5b[^\\x5d]*\\x5d\\s*$/,'');"
    "if(!s){if(t==='input'||t==='textarea'||t==='select')"
    "s=nt(el.getAttribute('placeholder'))||ttl||nt(el.getAttribute('name'));"
    "else{s=nt(el.innerText)||nt(el.textContent);"
    "if(!s&&el.querySelector){var g=el.querySelector('svg title,img[alt]:not([alt=\"\"])');"
    "if(g)s=nt(g.tagName.toLowerCase()==='img'?g.getAttribute('alt'):g.textContent);}"
    "if(!s)s=ttl||nt(el.getAttribute('alt'));}}"
    "return s.slice(0,120);}"
)

_COLLECT_JS = (
    r"""/*kessel:collect*/(function(seenOnly,maxElements){
var SEL='a[href],button,input:not([type=hidden]),textarea,select,[role=button],[role=link],'+
'[role=checkbox],[role=radio],[role=switch],[role=tab],[role=menuitem],[role=menuitemcheckbox],'+
'[role=menuitemradio],[role=option],[role=combobox],[role=textbox],[role=searchbox],[role=slider],'+
'[role=spinbutton],[contenteditable=""],[contenteditable="true"],[tabindex]:not([tabindex^="-"])';
var vw=window.innerWidth||document.documentElement.clientWidth;
var vh=window.innerHeight||document.documentElement.clientHeight;
var seq=window.__kesselSeq||0,out=[],truncated=false;
function roleOf(el){
 var ar=el.getAttribute('role');if(ar)return ar.split(' ')[0].toLowerCase();
 var t=el.tagName.toLowerCase();
 if(t==='a')return 'link';if(t==='button')return 'button';
 if(t==='select')return 'combobox';if(t==='textarea')return 'textbox';
 if(t==='input'){var ty=(el.getAttribute('type')||'text').toLowerCase();
  if(ty==='checkbox')return 'checkbox';if(ty==='radio')return 'radio';
  if(['button','submit','reset','image'].indexOf(ty)>=0)return 'button';
  if(ty==='range')return 'slider';if(ty==='search')return 'searchbox';return 'textbox';}
 if(el.isContentEditable)return 'textbox';return 'generic';}
"""
    + _LABEL_JS
    + r"""
function valueOf(el){
 var t=el.tagName.toLowerCase();
 if(t==='input'){var ty=(el.type||'').toLowerCase();if(ty==='password')return '';
  if(ty==='checkbox'||ty==='radio')return el.checked?'true':'false';return String(el.value).slice(0,500);}
 if(t==='textarea'||t==='select')return String(el.value).slice(0,500);
 if(el.isContentEditable)return String(el.textContent||'').slice(0,500);return '';}
function visibleLabelToggle(el,r){
 /* CSS-only toggles (Vector 2022, Tailwind, Bootstrap): opacity:0 checkbox/radio laid over a visible label */
 if(el.tagName!=='INPUT'||(el.type!=='checkbox'&&el.type!=='radio')||r.width<12||r.height<12||!el.labels)return false;
 for(var j=0;j<el.labels.length;j++){
  var l=el.labels[j],lr=l.getBoundingClientRect(),ls=window.getComputedStyle(l);
  if(ls.display!=='none'&&ls.visibility!=='hidden'&&parseFloat(ls.opacity)>0&&lr.width>0&&lr.height>0)return true;}
 return false;}
var nodes=document.querySelectorAll(SEL);
for(var i=0;i<nodes.length;i++){
 var el=nodes[i],r=el.getBoundingClientRect();
 if(r.width<=0||r.height<=0)continue;
 var cs=window.getComputedStyle(el);
 if(cs.visibility==='hidden'||cs.display==='none')continue;
 if(parseFloat(cs.opacity)===0&&!visibleLabelToggle(el,r))continue;
 if(seenOnly&&!(r.bottom>0&&r.right>0&&r.top<vh&&r.left<vw))continue;
 if(out.length>=maxElements){truncated=true;break;}
 var id=el.getAttribute('data-kessel-id');
 if(!id){seq++;id='k'+seq;el.setAttribute('data-kessel-id',id);}
 out.push({id:id,role:roleOf(el),label:labelOf(el),value:valueOf(el),tag:el.tagName.toLowerCase(),
  disabled:!!el.disabled,x:r.left,y:r.top,w:r.width,h:r.height});}
window.__kesselSeq=seq;
return {w:vw,h:vh,truncated:truncated,elements:out};})"""
)

_VERIFY_JS = (
    "/*kessel:verify*/(function(id){" + _LOOKUP_JS + _LABEL_JS
    + "var el=kfind(id);if(!el)return {found:false};"
    "var r=el.getBoundingClientRect();"
    "return {found:true,label:labelOf(el),visible:r.width>0&&r.height>0};})"
)

_PRESS_JS = (
    "/*kessel:press*/(function(id){" + _LOOKUP_JS
    + "var el=kfind(id);if(!el)return {found:false};"
    "if(el.disabled)return {found:true,disabled:true,x:0,y:0,w:0,h:0};"
    "el.scrollIntoView({block:'center',inline:'center'});var r=el.getBoundingClientRect();"
    "if(r.width<=0||r.height<=0)return {found:true,disabled:false,x:0,y:0,w:r.width,h:r.height};"
    "if(typeof el.focus==='function')el.focus();"
    "el.click();"
    "return {found:true,clicked:true,disabled:false,x:r.left+r.width/2,y:r.top+r.height/2,w:r.width,h:r.height};})"
)

_FILL_JS = (
    "/*kessel:fill-prepare*/(function(id){" + _LOOKUP_JS + "var el=kfind(id);if(!el)return {found:false};"
    "el.scrollIntoView({block:'center'});el.focus();var t=el.tagName.toLowerCase();"
    "if(t==='input'||t==='textarea'){"
    "var ty=(el.type||'text').toLowerCase();"
    "if(['checkbox','radio','button','submit','reset','image','file','range','color'].indexOf(ty)>=0)"
    "return {found:true,editable:false};"
    "var proto=t==='input'?HTMLInputElement.prototype:HTMLTextAreaElement.prototype;"
    "var d=Object.getOwnPropertyDescriptor(proto,'value');"
    "if(d&&d.set)d.set.call(el,'');else el.value='';"
    "el.dispatchEvent(new Event('input',{bubbles:true}));"
    "try{el.select();}catch(e){}}"
    "else if(el.isContentEditable){var sel=window.getSelection(),rg=document.createRange();"
    "rg.selectNodeContents(el);sel.removeAllRanges();sel.addRange(rg);document.execCommand('delete');}"
    "else return {found:true,editable:false};"
    "return {found:true,editable:true,focused:document.activeElement===el};})"
)

_READBACK_JS = (
    "/*kessel:readback*/(function(id){" + _LOOKUP_JS + "var el=kfind(id);if(!el)return null;"
    "var t=el.tagName.toLowerCase();if(t==='input'||t==='textarea')return String(el.value);"
    "return el.isContentEditable?String(el.innerText||el.textContent||''):null;})"
)

# One string per block element with something in the viewport: the whole paragraph, so it can be copied.
_PAGE_TEXT_JS = r"""/*kessel:page-text*/(function(maxBlocks,maxChars){
var out=[],total=0,buf='',seen=false;
var SKIP=/^(script|style|noscript|template|input|textarea|select|svg|canvas|video|audio|object)$/i;
var LEAF=/^(P|LI|PRE|TABLE|BLOCKQUOTE|H[1-6])$/;
function full(){return out.length>=maxBlocks||total>=maxChars;}
function flush(){var t=buf.replace(/\s+/g,' ').trim();
 if(t&&seen&&!full()){t=t.slice(0,maxChars-total);out.push(t);total+=t.length;}buf='';seen=false;}
function inView(rects,v){for(var i=0;i<rects.length;i++){var r=rects[i];
  if(r.width>1&&r.height>1&&r.bottom>0&&r.right>0&&r.top<v.h&&r.left<v.w)return true;}return false;}
function walk(node,view,shown){
 if(full())return;
 if(node.nodeType===3){if(!shown)return;buf+=node.nodeValue;
  if(!seen&&/\S/.test(node.nodeValue)){var rg=node.ownerDocument.createRange();rg.selectNodeContents(node);
   seen=inView(rg.getClientRects(),view);}return;}
 if(node.nodeType!==1||SKIP.test(node.tagName))return;
 if(node.tagName==='BR'){buf+=' ';return;}
 var cs=node.ownerDocument.defaultView.getComputedStyle(node),d=cs.display;
 if(d==='none'||parseFloat(cs.opacity)===0)return;
 if(d!=='contents'&&cs.overflow!=='visible'){var box=node.getBoundingClientRect();
  if(box.width<=1||box.height<=1)return;} /* screen-reader-only text */
 if(node.tagName==='IFRAME'){var doc=null;try{doc=node.contentDocument;}catch(e){}
  if(doc&&doc.body&&inView([node.getBoundingClientRect()],view)){
   flush();walk(doc.body,{w:node.clientWidth,h:node.clientHeight},true);flush();}
  return;}
 var inline=/^(inline|contents|ruby)/.test(d),pad=d.indexOf('inline-')===0;
 if(!inline&&LEAF.test(node.tagName)){var lr=node.getBoundingClientRect(); /* off screen: not walked, for speed */
  if(lr.height>0&&(lr.bottom<=0||lr.top>=view.h)&&node.scrollHeight<=lr.height+1){flush();return;}}
 if(!inline)flush();else if(pad)buf+=' ';
 var kids=node.shadowRoot?node.shadowRoot.childNodes:node.childNodes;
 if(node.tagName==='SLOT'&&node.assignedNodes().length)kids=node.assignedNodes();
 for(var i=0;i<kids.length;i++)walk(kids[i],view,cs.visibility==='visible');
 if(!inline)flush();else if(pad)buf+=' ';}
if(document.body){walk(document.body,{w:window.innerWidth,h:window.innerHeight},true);flush();}
return {hidden:document.visibilityState==='hidden',texts:out};})"""


def _norm(text: str) -> str:
    return " ".join(text.lower().split())


def _strip_browser_suffix(title: str) -> str:
    return _TITLE_SUFFIX.sub("", title or "").strip()


class CdpClient:
    """High-level, enable-gated CDP operations for browser windows."""

    def __init__(
        self,
        config_path: str | Path | None = None,
        config: CdpConfig | None = None,
        probe_timeout: float = 0.15,
        command_timeout: float = 4.0,
    ) -> None:
        self._config_path = config_path
        self._config = config
        self.probe_timeout = probe_timeout
        self.command_timeout = command_timeout
        # The debugging port says nothing about which screen its browser is on. When set, only a browser
        # whose process owns one of these windows (PIDs) is ever read or driven.
        self.screen_pids: Callable[[], set[int]] | None = None
        self._screen_ok = ""  # browser id already matched to this screen

    # -- config / status --------------------------------------------------

    def _cfg(self) -> CdpConfig:
        return self._config if self._config is not None else load_cdp_config(self._config_path)

    def is_enabled(self) -> bool:
        try:
            return self._cfg().enabled
        except CdpError:
            return False

    def status(self, probe_when_disabled: bool = False) -> dict[str, Any]:
        error = ""
        try:
            cfg = self._cfg()
        except CdpError as exc:
            cfg, error = CdpConfig(), str(exc)
        out: dict[str, Any] = {
            "enabled": cfg.enabled,
            "reachable": False,
            "host": cfg.host,
            "port": cfg.port,
            "tabs": 0,
            "profile_dir": cfg.profile_dir,
            "browser": cfg.browser,
        }
        if error:
            out["error"] = error
        if (cfg.enabled or probe_when_disabled) and not error:
            try:
                out["tabs"] = len(self._targets(cfg, timeout=max(self.probe_timeout, 0.5)))
                out["reachable"] = True
            except CdpError:
                pass
        return out

    # -- targets ----------------------------------------------------------

    def _http_timeout(self, timeout: float | None) -> float:
        # A closed loopback port refuses instantly, so a realistic timeout only matters
        # for a busy browser, whose /json endpoints can exceed the short probe timeout.
        if timeout is not None:
            return timeout
        return max(self.probe_timeout, min(self.command_timeout, 1.5))

    def _on_screen(self, cfg: CdpConfig, *, timeout: float | None = None) -> bool:
        if self.screen_pids is None:
            return True
        info = _http_get_json(validate_loopback_host(cfg.host), cfg.port, "/json/version", self._http_timeout(timeout))
        ws_url = str(info.get("webSocketDebuggerUrl") or "") if isinstance(info, dict) else ""
        if not ws_url:
            return False
        if ws_url != self._screen_ok:
            with CdpWebSocket(ws_url, timeout=self.command_timeout) as ws:
                procs = ws.send_command("SystemInfo.getProcessInfo", timeout=self.command_timeout)
            pids = {p.get("id") for p in procs.get("processInfo") or () if p.get("type") == "browser"}
            if not pids & self.screen_pids():
                return False
            self._screen_ok = ws_url
        return True

    def is_foreign(self) -> bool:
        """A browser answers on the port but none of its windows is on this process's screen."""
        cfg = self._cfg()
        if self.screen_pids is None or not _is_reachable(cfg.host, cfg.port, self.probe_timeout):
            return False
        try:
            return not self._on_screen(cfg)
        except (CdpError, OSError):
            return True

    def _targets(self, cfg: CdpConfig, *, timeout: float | None = None) -> list[dict[str, Any]]:
        if not self._on_screen(cfg, timeout=timeout):
            raise CdpError("The CDP browser is open on another screen.")
        raw = _http_get_json(validate_loopback_host(cfg.host), cfg.port, "/json/list", self._http_timeout(timeout))
        if not isinstance(raw, list):
            raise CdpError("Unexpected /json/list payload.")
        out = []
        for item in raw:
            if not isinstance(item, dict) or item.get("type") != "page":
                continue
            url = str(item.get("url", ""))
            if url.startswith(("devtools://", "chrome-extension://")):
                continue
            out.append(item)
        return out

    def list_targets(self) -> list[dict[str, Any]]:
        try:
            return self._targets(self._cfg())
        except CdpError:
            return []

    @staticmethod
    def is_browser_window(window: Window) -> bool:
        app = (window.app or "").lower()
        return any(tok in app for tok in _BROWSER_TOKENS)

    @staticmethod
    def match_target(window: Window, targets: list[dict[str, Any]]) -> dict[str, Any] | None:
        want = _norm(_strip_browser_suffix(window.title))
        if not want or not targets:
            return None
        titled = [(_norm(str(t.get("title", ""))), t) for t in targets]
        for title, target in titled:
            if title == want:
                return target
        best: tuple[float, dict[str, Any]] | None = None
        for title, target in titled:
            if not title:
                continue
            if want in title or title in want:
                score = 0.8 + 0.2 * min(len(want), len(title)) / max(len(want), len(title))
            else:
                score = difflib.SequenceMatcher(None, want, title).ratio()
            if best is None or score > best[0]:
                best = (score, target)
        return best[1] if best and best[0] >= 0.75 else None

    def _pick_target(self, cfg: CdpConfig, target_id: str | None) -> dict[str, Any]:
        targets = self._targets(cfg)
        if target_id:
            targets = [t for t in targets if t.get("id") == target_id]
        if not targets:
            raise CdpError(f"No CDP page target found{f' for {target_id!r}' if target_id else ''}.")
        return targets[0]

    # -- DOM access -------------------------------------------------------

    def _ws_url(self, target: dict[str, Any], cfg: CdpConfig) -> str:
        url = target.get("webSocketDebuggerUrl")
        if isinstance(url, str) and url:
            return url
        return f"ws://{cfg.host}:{cfg.port}/devtools/page/{target.get('id', '')}"

    def _eval(
        self, ws: CdpWebSocket, expression: str, *, user_gesture: bool = False, timeout: float | None = None
    ) -> Any:
        params: dict[str, Any] = {
            "expression": expression,
            "returnByValue": True,
            "awaitPromise": False,
        }
        if user_gesture:
            params["userGesture"] = True
        res = ws.send_command("Runtime.evaluate", params, timeout=timeout or self.command_timeout)
        if res.get("exceptionDetails"):
            detail = res["exceptionDetails"]
            text = detail.get("text", "") if isinstance(detail, dict) else str(detail)
            raise CdpError(f"JavaScript exception: {text}")
        inner = res.get("result")
        return inner.get("value") if isinstance(inner, dict) else None

    def _window_targets(self, cfg: CdpConfig, window: Window) -> list[dict[str, Any]]:
        """Tabs that may be the one ``window`` shows, best first (several can share its title)."""
        targets = self._targets(cfg)
        target = self.match_target(window, targets)
        if target is None:
            # The compositor title can lag a fresh navigation; one tab in our own isolated browser is unambiguous.
            lone = len(targets) == 1 and window.pid and window.pid in isolated_browser_pids(cfg.profile_dir)
            return targets if lone else []
        title = _norm(str(target.get("title", "")))
        return [target, *(t for t in targets if t is not target and _norm(str(t.get("title", ""))) == title)]

    def page_texts(self, window: Window) -> list[str] | None:
        """Headings and paragraphs on screen in the tab ``window`` shows, read without touching the page;
        None when CDP cannot read it (``[]``: it was read and shows no text)."""
        if not self.is_enabled() or not self.is_browser_window(window):
            return None
        timeout = min(self.command_timeout, PAGE_TEXT_TIMEOUT_S)
        expr = f"{_PAGE_TEXT_JS}({MAX_PAGE_BLOCKS},{MAX_PAGE_CHARS})"
        found: list[str] | None = None
        try:
            cfg = self._cfg()
            for target in self._window_targets(cfg, window):
                with CdpWebSocket(self._ws_url(target, cfg), timeout=timeout) as ws:
                    data = self._eval(ws, expr, timeout=timeout)
                if not isinstance(data, dict) or not isinstance(data.get("texts"), list):
                    continue
                texts = [t for t in data["texts"] if isinstance(t, str) and t]
                if not data.get("hidden"):
                    return texts
                found = texts if found is None else found  # e.g. the window is on another workspace
        except (CdpError, OSError):
            return None
        return found

    def inspect_window(
        self, window: Window, *, seen_only: bool = True, max_elements: int = 200
    ) -> Snapshot | None:
        if not self.is_enabled() or not self.is_browser_window(window):
            return None
        try:
            cfg = self._cfg()
            targets = self._window_targets(cfg, window)
            if not targets:
                return None
            target = targets[0]
            ws_url = self._ws_url(target, cfg)
            with CdpWebSocket(ws_url, timeout=self.command_timeout) as ws:
                expr = f"{_COLLECT_JS}({json.dumps(bool(seen_only))},{int(max_elements)})"
                data = self._eval(ws, expr)
        except (CdpError, OSError):
            return None
        if not isinstance(data, dict) or not data.get("elements"):
            return None
        vw = int(data.get("w", 0) or 0)
        vh = int(data.get("h", 0) or 0)
        win_g = window.rect.global_rect if window and window.rect else None
        scale = (float(win_g[2]) / float(vw)) if (win_g and vw > 0) else 1.0
        chrome_top = max(0.0, float(win_g[3]) - float(vh) * scale) if (win_g and vh > 0) else 0.0
        elements = []
        for i, raw in enumerate(data["elements"]):
            ex, ey = float(raw.get("x", 0)), float(raw.get("y", 0))
            ew, eh = float(raw.get("w", 0)), float(raw.get("h", 0))
            grect = (
                (float(win_g[0]) + ex * scale, float(win_g[1]) + chrome_top + ey * scale, ew * scale, eh * scale)
                if win_g
                else None
            )
            elements.append(
                Element(
                    index=i,
                    role=str(raw.get("role", "generic")),
                    label=str(raw.get("label", "")),
                    value=str(raw.get("value", "")),
                    rect=Rect(x=ex, y=ey, w=ew, h=eh, global_rect=grect),
                    attributes={
                        "backend": "cdp",
                        "cdp_ws_url": ws_url,
                        "cdp_target_id": str(target.get("id", "")),
                        "cdp_kessel_id": str(raw.get("id", "")),
                        "tag": str(raw.get("tag", "")),
                        "disabled": bool(raw.get("disabled", False)),
                    },
                )
            )
        return Snapshot(
            snapshot_id=uuid.uuid4().hex[:12],
            window=window,
            elements=elements,
            width=int(data.get("w", 0) or 0),
            height=int(data.get("h", 0) or 0),
            mode="cdp",
            note=f"cdp: {len(elements)} interactive DOM elements",
            truncated=bool(data.get("truncated", False)),
        )

    def navigate(
        self, url: str, *, target_id: str | None = None, wait_ready: bool = True, timeout: float = 8.0
    ) -> dict[str, Any]:
        """Navigate a page target to an http(s) URL; optionally poll until ``readyState == complete``."""
        url = validate_http_url(url)
        cfg = self._cfg()
        target = self._pick_target(cfg, target_id)
        deadline = time.monotonic() + timeout
        ready = False
        with CdpWebSocket(self._ws_url(target, cfg), timeout=self.command_timeout) as ws:
            ws.send_command("Page.navigate", {"url": url}, timeout=self.command_timeout)
            while wait_ready:
                try:
                    ready = self._eval(ws, "document.readyState") == "complete"
                except CdpError:
                    ready = False  # context may be swapping mid-navigation
                if ready or time.monotonic() >= deadline:
                    break
                time.sleep(0.08)
        return {"ok": True, "url": url, "target_id": str(target.get("id", "")), "ready": ready}

    def wait_dom_settled(
        self, target_id: str | None = None, *, stable_ms: int = 250, timeout_s: float = 8.0
    ) -> dict[str, Any]:
        """Poll one WebSocket until the DOM signature is unchanged for ``stable_ms`` on a complete page."""
        expr = ("document.readyState+'|'+(document.body?document.body.childElementCount:0)"
                "+'|'+(document.title||'')")
        try:
            cfg = self._cfg()
            target = self._pick_target(cfg, target_id)
            deadline = time.monotonic() + timeout_s
            last_sig, since = None, 0.0
            with CdpWebSocket(self._ws_url(target, cfg), timeout=self.command_timeout) as ws:
                while True:
                    now = time.monotonic()
                    try:
                        sig = self._eval(ws, expr)
                    except CdpError:
                        sig = None
                    if sig != last_sig:
                        last_sig, since = sig, now
                    if (isinstance(sig, str) and sig.startswith("complete|")
                            and (now - since) * 1000 >= stable_ms):
                        return {"settled": True, "ready_state": "complete"}
                    if now >= deadline:
                        return {"settled": False}
                    time.sleep(0.08)
        except (CdpError, OSError):
            return {"settled": False}

    @staticmethod
    def _element_ref(element: Element) -> tuple[str, str]:
        attrs = element.attributes
        ws_url, kid = attrs.get("cdp_ws_url"), attrs.get("cdp_kessel_id")
        if attrs.get("backend") != "cdp" or not ws_url or not kid:
            raise CdpError("Element has no CDP handle.")
        if not _ID_RE.match(str(kid)):
            raise CdpSecurityError("Invalid CDP element id.")
        return str(ws_url), json.dumps(str(kid))

    def verify_element_fresh(self, element: Element) -> tuple[bool, str]:
        try:
            ws_url, kid = self._element_ref(element)
            with CdpWebSocket(ws_url, timeout=self.command_timeout) as ws:
                state = self._eval(ws, f"{_VERIFY_JS}({kid})")
        except (CdpError, OSError) as exc:
            return False, f"CDP verification failed: {exc}"
        if not isinstance(state, dict) or not state.get("found"):
            return False, "element no longer present in the page"
        if not state.get("visible", True):
            return False, "element is no longer visible"
        old, new = _norm(element.label), _norm(str(state.get("label", "")))
        if old and new and old not in new and new not in old:
            return False, f"element label changed from {element.label!r} to {state.get('label')!r}"
        return True, ""

    # -- actions ----------------------------------------------------------

    @staticmethod
    def _fail(action: str, code: str, message: str, delivery_mode: str) -> ActionResult:
        return ActionResult(
            ok=False, action=action, code=code, message=message, delivery_mode=delivery_mode, path="cdp"
        )

    def press(self, element: Element, *, delivery_mode: str = "background") -> ActionResult:
        try:
            ws_url, kid = self._element_ref(element)
            with CdpWebSocket(ws_url, timeout=self.command_timeout) as ws:
                pos = self._eval(ws, f"{_PRESS_JS}({kid})", user_gesture=True)
                if not isinstance(pos, dict) or not pos.get("found"):
                    return self._fail("press", "stale_element", "Element is no longer in the page.", delivery_mode)
                if pos.get("disabled"):
                    return self._fail("press", "disabled", "Element is disabled.", delivery_mode)
                if float(pos.get("w", 0)) <= 0 or float(pos.get("h", 0)) <= 0:
                    return self._fail("press", "not_visible", "Element has no visible area.", delivery_mode)
                x, y = float(pos["x"]), float(pos["y"])
        except (CdpError, OSError) as exc:
            return self._fail("press", "cdp_error", str(exc), delivery_mode)
        return ActionResult(
            ok=True,
            action="press",
            message=f"Clicked {element.label or element.role!r} via CDP.",
            effect="clicked",
            delivery_mode=delivery_mode,
            path="cdp",
            data={"x": x, "y": y},
        )

    def fill(
        self,
        element: Element,
        text: str,
        *,
        submit: bool = False,
        delivery_mode: str = "background",
    ) -> ActionResult:
        try:
            ws_url, kid = self._element_ref(element)
            with CdpWebSocket(ws_url, timeout=self.command_timeout) as ws:
                prep = self._eval(ws, f"{_FILL_JS}({kid})")
                if not isinstance(prep, dict) or not prep.get("found"):
                    return self._fail("fill", "stale_element", "Element is no longer in the page.", delivery_mode)
                if not prep.get("editable"):
                    return self._fail("fill", "not_editable", "Element is not a text field.", delivery_mode)
                if text:
                    ws.send_command("Input.insertText", {"text": text}, timeout=self.command_timeout)
                # Read back before submitting: Enter may navigate or reset the field.
                readback = self._eval(ws, f"{_READBACK_JS}({kid})")
                if submit:
                    key = {"key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13,
                           "nativeVirtualKeyCode": 13}
                    ws.send_command("Input.dispatchKeyEvent", {**key, "type": "keyDown", "text": "\r"},
                                    timeout=self.command_timeout)
                    ws.send_command("Input.dispatchKeyEvent", {**key, "type": "keyUp"},
                                    timeout=self.command_timeout)
        except (CdpError, OSError) as exc:
            return self._fail("fill", "cdp_error", str(exc), delivery_mode)
        readback = readback if isinstance(readback, str) else None
        verified = readback == text if readback is not None else None
        return ActionResult(
            ok=True,
            action="fill",
            message=f"Filled {element.label or element.role!r} via CDP.",
            verified=verified,
            effect="text_entered",
            delivery_mode=delivery_mode,
            path="cdp",
            readback=readback,
            data={"submitted": submit},
        )
