"""Windows/common modules must import without pulling in Linux-only code."""

from __future__ import annotations

import subprocess
import sys
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FORBIDDEN = ("kessel.drivers.linux_common", "kessel.drivers.hyprland_atspi", "gi", "fcntl")
TARGETS = (
    "kessel.drivers.windows_uia.driver",
    "kessel.perception",
    "kessel.cli.main",
    "kessel.adapters.mcp.server",
)

_SCRIPT = textwrap.dedent("""
    import importlib
    import sys

    forbidden = {forbidden!r}
    attempts = []

    class BlockLinuxOnly:
        def find_spec(self, fullname, path=None, target=None):
            if any(fullname == f or fullname.startswith(f + ".") for f in forbidden):
                frame = sys._getframe(1)
                origin = ""
                while frame is not None:
                    name = frame.f_globals.get("__name__", "")
                    if name and not name.startswith(("importlib", "_frozen_importlib")):
                        origin = name
                        break
                    frame = frame.f_back
                if origin.startswith("kessel"):
                    attempts.append((fullname, origin))
                raise ModuleNotFoundError("blocked Linux-only module: " + fullname, name=fullname)
            return None

    sys.meta_path.insert(0, BlockLinuxOnly())
    importlib.import_module(sys.argv[1])
    loaded = sorted(m for m in sys.modules
                    if any(m == f or m.startswith(f + ".") for f in forbidden))
    bad = sorted(set(loaded) | {{name for name, _ in attempts}})
    if bad:
        raise SystemExit("Linux-only modules imported: " + ", ".join(bad))
""").format(forbidden=FORBIDDEN)


class PlatformImportTests(unittest.TestCase):
    def test_common_modules_do_not_import_linux_only_code(self):
        for target in TARGETS:
            with self.subTest(target=target):
                result = subprocess.run(
                    [sys.executable, "-c", _SCRIPT, target],
                    cwd=ROOT,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(
                    result.returncode, 0,
                    f"importing {target} failed or loaded Linux-only modules:\n{result.stderr}",
                )


if __name__ == "__main__":
    unittest.main()
