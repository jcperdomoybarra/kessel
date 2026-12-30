"""Windows path normalization shared by the adapters and core (stdlib only)."""

from __future__ import annotations

import re

WINDOWS_CMD_META = frozenset('&|<>^%!"\r\n')
_SEP_RE = re.compile(r"([\\/])")
_COMPONENT_RE = re.compile(r"[\\/]")


def windows_cmd_unsafe_char(value: str) -> str:
    """First cmd.exe metacharacter in ``value``, or ``""`` when it is safe as a cmd.exe argument."""
    return next((ch for ch in str(value) if ch in WINDOWS_CMD_META), "")


def windows_is_direct_exe(path: str) -> bool:
    """True only when ``path`` is unambiguously a directly executed .exe/.com.

    Trailing dots and spaces are ignored, as Win32 does. Anything else (batch
    launchers, shell shims, path tricks ending in a separator or dot component,
    stream colons in the leaf name) is not trusted as a direct executable.
    """
    text = str(path).rstrip(" .")
    if not text or not text.casefold().endswith((".exe", ".com")):
        return False
    leaf = _COMPONENT_RE.split(text)[-1]
    if ":" in leaf:
        if _COMPONENT_RE.search(text):
            return False
        allowed_drive = len(leaf) >= 2 and leaf[0].isalpha() and leaf[1] == ":"
        if not allowed_drive or ":" in leaf[2:]:
            return False
    return True


def windows_normalize_path(path: str) -> str:
    """Normalize a path the way Win32 resolves it before matching names or extensions.

    Win32 ignores trailing dots and spaces in every path component, and an NTFS
    ``:stream`` suffix still refers to the base file. A leading drive prefix
    (``X:``) is never a stream. All prefix forms (including ``\\\\?\\`` and
    ``\\\\.\\``) are normalized conservatively so batch/cmd detection cannot be
    bypassed by a device or extended-length prefix.
    """
    text = str(path)
    if not text:
        return text
    parts = _SEP_RE.split(text)
    last = len(parts) - 1
    for index in range(0, len(parts), 2):
        component = parts[index]
        if not component or component in (".", ".."):
            continue
        drive_len = (
            2 if len(component) >= 2 and component[0].isalpha() and component[1] == ":" else 0
        )
        if drive_len and component[drive_len:] in (".", ".."):
            parts[index] = component
            continue
        if index == last:
            colon = component.find(":", drive_len)
            if colon != -1 and len(component) > colon + 1:
                component = component[:colon]
        parts[index] = component.rstrip(" .")
    return "".join(parts)
