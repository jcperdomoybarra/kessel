"""Interactive Session 1 command runner for Windows VM QA.

Runs inside the logged-in interactive Windows desktop session (WinSta0\\Default),
watching %USERPROFILE%\\Desktop\\Shared\\kessel-runner for JSON job requests
submitted from the Linux host's shared queue. Override the Windows directory
with KESSEL_WIN_RUNNER_DIR.
"""

from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import time
from pathlib import Path


def _runner_dir() -> Path:
    override = os.environ.get("KESSEL_WIN_RUNNER_DIR")
    if override:
        return Path(override)
    profile = os.environ.get("USERPROFILE") or str(Path.home())
    return Path(profile) / "Desktop" / "Shared" / "kessel-runner"


RUNNER_DIR = _runner_dir()
DEFAULT_CWD = r"C:\kessel"
DEFAULT_VENV_SCRIPTS = r"C:\kessel\.venv\Scripts"
POLL_S = 0.1
HEARTBEAT_S = 2.0


def _desktop_ok() -> bool:
    try:
        u = ctypes.WinDLL("user32", use_last_error=True)
        desk = u.OpenInputDesktop(0, False, 0x0001)
        if not desk:
            return False
        u.CloseDesktop(desk)
        return True
    except Exception:
        return False


def _session_id() -> int:
    try:
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        sid = ctypes.c_uint(0)
        if k.ProcessIdToSessionId(os.getpid(), ctypes.byref(sid)):
            return int(sid.value)
    except Exception:
        pass
    return -1


def _write_json_atomic(path: Path, data: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _heartbeat(pid: int) -> None:
    _write_json_atomic(
        RUNNER_DIR / "alive.json",
        {
            "pid": pid,
            "session_id": _session_id(),
            "desktop_ok": _desktop_ok(),
            "ts": time.time(),
            "python": sys.executable,
        },
    )


def _run_job(req: dict) -> dict:
    job_id = str(req["id"])
    cmd = req["cmd"]
    if cmd == "__PING__":
        return {
            "id": job_id,
            "returncode": 0,
            "stdout": json.dumps({"session_id": _session_id(), "desktop_ok": _desktop_ok()}),
            "stderr": "",
            "duration_s": 0.0,
        }
    cwd = req.get("cwd") or DEFAULT_CWD
    timeout = float(req.get("timeout") or 120)
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    if Path(DEFAULT_VENV_SCRIPTS).is_dir():
        env["PATH"] = DEFAULT_VENV_SCRIPTS + os.pathsep + env.get("PATH", "")
    for k, v in (req.get("env") or {}).items():
        if v is None:
            env.pop(k, None)
        else:
            env[str(k)] = str(v)

    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            cmd,
            cwd=cwd if Path(cwd).exists() else None,
            env=env,
            shell=isinstance(cmd, str),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return {
            "id": job_id,
            "returncode": proc.returncode,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
            "duration_s": round(time.monotonic() - t0, 3),
        }
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        err = exc.stderr.decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        return {
            "id": job_id,
            "returncode": 124,
            "stdout": out,
            "stderr": (err + f"\n[win_session_runner] Timed out after {timeout}s").strip(),
            "duration_s": round(time.monotonic() - t0, 3),
        }
    except Exception as exc:
        return {
            "id": job_id,
            "returncode": 1,
            "stdout": "",
            "stderr": f"[win_session_runner] {type(exc).__name__}: {exc}",
            "duration_s": round(time.monotonic() - t0, 3),
        }


def main() -> int:
    RUNNER_DIR.mkdir(parents=True, exist_ok=True)
    pid = os.getpid()
    lock_file = RUNNER_DIR / "runner.pid"
    lock_file.write_text(str(pid), encoding="utf-8")
    last_hb = 0.0

    while True:
        now = time.time()
        if now - last_hb >= HEARTBEAT_S:
            try:
                _heartbeat(pid)
            except OSError:
                pass
            last_hb = now

        # Stop if another instance took over
        try:
            if lock_file.read_text(encoding="utf-8").strip() != str(pid):
                return 0
        except OSError:
            pass

        for req_path in sorted(RUNNER_DIR.glob("req_*.json")):
            try:
                req = json.loads(req_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            job_id = str(req.get("id") or req_path.stem.removeprefix("req_"))
            req["id"] = job_id
            result = _run_job(req)
            _write_json_atomic(RUNNER_DIR / f"res_{job_id}.json", result)
            try:
                req_path.unlink()
            except OSError:
                pass
            last_hb = 0.0

        time.sleep(POLL_S)


if __name__ == "__main__":
    raise SystemExit(main())
