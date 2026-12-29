"""Windows driver (Win32 + UI Automation). Importable everywhere; only usable on Windows."""

from .driver import WindowsUiaDriver

__all__ = ["WindowsUiaDriver"]
