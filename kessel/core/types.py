"""Plain data types shared by every driver and adapter."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any


@dataclass
class Rect:
    x: float
    y: float
    w: float
    h: float
    monitor: str = ""
    global_rect: tuple[float, float, float, float] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "x": self.x,
            "y": self.y,
            "w": self.w,
            "h": self.h,
            "monitor": self.monitor,
            "global_rect": list(self.global_rect) if self.global_rect else None,
        }


@dataclass
class Window:
    id: str
    pid: int
    app: str
    title: str
    workspace: str = ""
    focused: bool = False
    on_screen: bool = True
    rect: Rect | None = None
    modal: bool = False  # only filled by drivers with ``reports_modal``
    transient_for: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out = {
            "id": self.id,
            "pid": self.pid,
            "app": self.app,
            "title": self.title,
            "workspace": self.workspace,
            "focused": self.focused,
            "on_screen": self.on_screen,
            "rect": self.rect.to_dict() if self.rect else None,
        }
        if self.modal:
            out["modal"] = True
        if self.transient_for:
            out["transient_for"] = self.transient_for
        return out


@dataclass
class Element:
    index: int
    role: str
    label: str = ""
    value: str = ""
    rect: Rect | None = None
    token: str = ""
    native_ref: Any = None
    attributes: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        # native_ref is a driver-private handle: never serialized.
        return {
            "index": self.index,
            "role": self.role,
            "label": self.label,
            "value": self.value,
            "rect": self.rect.to_dict() if self.rect else None,
            "token": self.token,
            "attributes": dict(self.attributes),
        }


@dataclass
class Snapshot:
    snapshot_id: str
    window: Window | None
    elements: list[Element] = field(default_factory=list)
    width: int = 0
    height: int = 0
    mode: str = "ax"
    image_b64: str | None = None
    image_mime: str | None = None
    note: str = ""
    truncated: bool = False
    created_at: float = field(default_factory=time.time)
    truncated_hint: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "snapshot_id": self.snapshot_id,
            "window": self.window.to_dict() if self.window else None,
            "elements": [e.to_dict() for e in self.elements],
            "width": self.width,
            "height": self.height,
            "mode": self.mode,
            "image_b64": self.image_b64,
            "image_mime": self.image_mime,
            "note": self.note,
            "truncated": self.truncated,
            "created_at": self.created_at,
        }


@dataclass
class MediaState:
    player: str
    status: str
    position_us: int = 0
    title: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "player": self.player,
            "status": self.status,
            "position_us": self.position_us,
            "title": self.title,
        }


@dataclass
class ActionResult:
    ok: bool
    action: str
    message: str = ""
    code: str | None = None
    verified: bool | None = None
    effect: str | None = None
    delivery_mode: str = "background"
    path: str | None = None
    readback: str | None = None
    data: dict[str, Any] = field(default_factory=dict)
    snapshot: Snapshot | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "action": self.action,
            "message": self.message,
            "code": self.code,
            "verified": self.verified,
            "effect": self.effect,
            "delivery_mode": self.delivery_mode,
            "path": self.path,
            "readback": self.readback,
            "data": dict(self.data),
            "snapshot": self.snapshot.to_dict() if self.snapshot else None,
        }


@dataclass
class DoctorCheck:
    name: str
    ok: bool
    detail: str
    required: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "ok": self.ok,
            "detail": self.detail,
            "required": self.required,
        }
