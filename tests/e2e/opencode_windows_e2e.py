"""Phase 5 smoke: the OpenCode installed on Windows drives ``kessel serve-mcp`` in the interactive session.

Run with ``scripts/win_exec.sh --timeout 600 "python tests/e2e/opencode_windows_e2e.py"`` after
``kessel setup --harness opencode``. The result is verified independently by reading the file from disk.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

OPENCODE = Path.home() / "bin" / "opencode.cmd"
MODEL = os.environ.get("KESSEL_E2E_MODEL", "opencode-go/deepseek-v4.1-flash")
EXPECTED = "Kessel E2E ñ € 56"
CONNECTION_CLOSED_MARKERS = (
    "Connection closed",
    "MCP server process exited",
    "MCP server closed",
    "UnicodeEncodeError",
)


def _clip(value: Any, limit: int = 400) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _tool_calls(stdout: str) -> list[dict[str, Any]]:
    """Every tool call in the JSON event stream, including Code Mode's nested toolCalls."""
    calls: list[dict[str, Any]] = []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("type") != "tool_use":
            continue
        part = event.get("part") or event.get("data") or {}
        if not isinstance(part, dict):
            continue
        state = part.get("state") if isinstance(part.get("state"), dict) else {}
        metadata = state.get("metadata") if isinstance(state.get("metadata"), dict) else {}
        meta = metadata.get("metadata") if isinstance(metadata.get("metadata"), dict) else {}
        nested = meta.get("toolCalls") if isinstance(meta.get("toolCalls"), list) else []
        output = state.get("output") or ""
        found = False
        for item in nested:
            if isinstance(item, dict) and item.get("tool"):
                found = True
                calls.append({
                    "tool": str(item.get("tool")),
                    "status": item.get("status"),
                    "input": item.get("input") if isinstance(item.get("input"), dict) else {},
                    "detail": _clip(output),
                })
        if not found:
            name = part.get("tool") or part.get("name")
            if name:
                calls.append({
                    "tool": str(name),
                    "status": state.get("status"),
                    "input": state.get("input") if isinstance(state.get("input"), dict) else {},
                    "detail": _clip(output),
                })
    return calls


def main() -> int:
    work = Path(tempfile.mkdtemp(prefix="kessel_e2e_"))
    target = work / "kessel_e2e.txt"
    target.write_text("", encoding="utf-8")
    prompt = (
        "Use ONLY the kessel_run tool (no shell, no file tools). Do this: "
        "1) launch calc, compute 7*8 and read the result; "
        f"2) launch notepad with args ['{target.as_posix()}'], type the text 'Kessel E2E ñ € ' followed by the "
        "result, save with ctrl+s (Spanish Notepad may use ctrl+g to save: check the file title), "
        "then close the Notepad tab and the calculator. "
        "Type ñ and € directly with kessel_run's type op: do NOT open Character Map (charmap) and do NOT "
        "use clipboard/paste workarounds for them. "
        "Finally answer with the single word DONE."
    )
    # Real user conditions: OpenCode and its MCP children inherit the normal Windows locale (cp1252),
    # without the UTF-8 environment overrides our test runner uses.
    env = {k: v for k, v in os.environ.items() if k.upper() not in ("PYTHONUTF8", "PYTHONIOENCODING")}
    started = time.monotonic()
    proc = subprocess.run(
        [str(OPENCODE), "run", "-m", MODEL, "--auto", "--format", "json", prompt],
        cwd=work, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=480, env=env,
    )
    elapsed = time.monotonic() - started
    calls = _tool_calls(proc.stdout)
    kessel_calls = [c for c in calls if "kessel" in c["tool"]]
    failed_calls = [c for c in kessel_calls if c.get("status") == "error"]
    charmap_used = any("charmap" in json.dumps(c["input"], ensure_ascii=False).casefold()
                       or "character map" in json.dumps(c["input"], ensure_ascii=False).casefold()
                       for c in kessel_calls)
    combined = proc.stdout + "\n" + proc.stderr
    server_closed = any(marker in combined for marker in CONNECTION_CLOSED_MARKERS)
    content = target.read_text(encoding="utf-8-sig", errors="replace").strip()
    ok = (
        proc.returncode == 0 and content == EXPECTED and bool(kessel_calls)
        and not charmap_used and not server_closed
    )
    log = Path(__file__).with_name("opencode_windows_e2e.log")
    log.write_text(proc.stdout + "\n--- stderr ---\n" + proc.stderr, encoding="utf-8")
    print(json.dumps({
        "ok": ok, "returncode": proc.returncode, "elapsed_s": round(elapsed, 1), "file_content": content,
        "expected": EXPECTED, "kessel_calls": len(kessel_calls),
        "tool_calls": [c["tool"] for c in calls],
        "failed_calls": [
            {"tool": c["tool"], "status": c["status"], "input": _clip(c["input"], 300),
             "detail": _clip(c.get("detail", ""), 300)}
            for c in failed_calls
        ],
        "charmap_used": charmap_used, "server_connection_closed": server_closed, "log": str(log),
    }, ensure_ascii=False, indent=2))
    if not ok:
        print(proc.stdout[-3000:], proc.stderr[-1500:], sep="\n")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
