"""Optional Talaria pizarra overlay bridge for Kessel MCP (100 % stdlib).

The annotate tool is advertised only while the pizarra UNIX socket exists; when the add-on is not
running Kessel's tool list stays byte-for-byte unchanged.
"""

from __future__ import annotations

import json
import os
import socket
import stat
import tempfile
from typing import Any, Mapping

ENV_ANNOTATE_SOCKET = "KESSEL_ANNOTATE_SOCKET"


def _tool(name: str, description: str, properties: dict[str, Any] | None = None,
          required: tuple[str, ...] = ()) -> dict[str, Any]:
    schema: dict[str, Any] = {"$schema": "http://json-schema.org/draft-07/schema#", "type": "object",
                              "properties": properties or {}, "additionalProperties": False}
    if required:
        schema["required"] = list(required)
    return {"name": name, "description": description, "inputSchema": schema}


ANNOTATE_TOOL_DEF: dict[str, Any] = _tool(
    "kessel_annotate",
    ("Draw or clear temporary highlights (box, circle, arrow, label, spotlight) on the screen through "
     "the click-through pizarra overlay. Only available while the add-on overlay is active."),
    {
        "action": {"type": "string", "enum": ["draw", "clear"], "default": "draw",
                   "description": "draw adds an annotation; clear removes all current annotations."},
        "kind": {"type": "string", "enum": ["box", "circle", "arrow", "label", "spotlight"], "default": "box",
                 "description": "Shape to draw."},
        "x": {"type": "number",
              "description": "Global logical-pixel X coordinate of the annotation (required for action='draw')."},
        "y": {"type": "number",
              "description": "Global logical-pixel Y coordinate of the annotation (required for action='draw')."},
        "w": {"type": "number", "default": 120,
              "description": "Width in logical pixels for box/circle/spotlight (default 120)."},
        "h": {"type": "number", "default": 40,
              "description": "Height in logical pixels for box/circle/spotlight (default 40)."},
        "text": {"type": "string", "description": "Optional label text for labels/annotations."},
        "color": {"type": "string", "description": "Optional hex color, e.g. '#ff5555'."},
        "ttl": {"type": "number", "minimum": 0.5, "maximum": 30.0, "default": 4.0,
                "description": "Seconds until the annotation auto-clears (0.5..30.0, default 4.0)."},
    },
    (),
)


def resolve_annotate_socket(env: Mapping[str, str] | None = None) -> str:
    """Resolve the pizarra socket path from KESSEL_ANNOTATE_SOCKET or XDG_RUNTIME_DIR."""
    environ = os.environ if env is None else env
    explicit = environ.get(ENV_ANNOTATE_SOCKET)
    if explicit:
        return explicit
    runtime_dir = environ.get("XDG_RUNTIME_DIR")
    if not runtime_dir:
        runtime_dir = f"/run/user/{os.getuid()}" if hasattr(os, "getuid") else tempfile.gettempdir()
    return f"{runtime_dir}/talaria/pizarra.sock"


def is_annotate_available(sock_path: str | None = None) -> bool:
    """True only when ``sock_path`` exists and is a UNIX domain socket."""
    path = resolve_annotate_socket() if sock_path is None else sock_path
    try:
        return stat.S_ISSOCK(os.stat(path).st_mode)
    except OSError:
        return False


def _wire_payload(payload: dict[str, Any]) -> dict[str, Any]:
    action = payload.get("action", "draw")
    if action == "clear":
        return {"op": "clear"}
    wire: dict[str, Any] = {"op": "draw"}
    kind = payload.get("kind")
    wire["kind"] = kind if kind is not None else "box"
    for key, default in (("x", None), ("y", None), ("w", 120), ("h", 40)):
        value = payload.get(key)
        if value is None:
            value = default
        if value is not None:
            wire[key] = value
    for key in ("text", "color"):
        value = payload.get(key)
        if value:
            wire[key] = value
    ttl = payload.get("ttl")
    wire["ttl"] = 4.0 if ttl is None else ttl
    return wire


def send_annotate(payload: dict[str, Any], sock_path: str | None = None, timeout: float = 2.0) -> dict[str, Any]:
    """Send one annotation command over the pizarra UNIX socket and return its JSON response."""
    path = resolve_annotate_socket() if sock_path is None else sock_path
    wire = _wire_payload(payload)
    data = (json.dumps(wire, ensure_ascii=False) + "\n").encode("utf-8")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(path)
        sock.sendall(data)
        sock.shutdown(socket.SHUT_WR)
        chunks: list[bytes] = []
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
    raw = b"".join(chunks).decode("utf-8").strip()
    if not raw:
        return {"ok": True}
    return json.loads(raw)
