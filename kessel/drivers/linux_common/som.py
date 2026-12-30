"""Compatibility re-exports for :mod:`kessel.common.som`; the implementation lives there."""

from __future__ import annotations

import sys
import types

from ...common import som as _impl


class _ReExport(types.ModuleType):
    def __getattr__(self, name: str):
        return getattr(_impl, name)

    def __setattr__(self, name: str, value) -> None:
        if name in ("Image", "ImageDraw"):
            setattr(_impl, name, value)
        else:
            super().__setattr__(name, value)

    def __delattr__(self, name: str) -> None:
        if name in ("Image", "ImageDraw"):
            delattr(_impl, name)
        else:
            super().__delattr__(name)


sys.modules[__name__].__class__ = _ReExport
