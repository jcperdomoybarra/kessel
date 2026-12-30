#!/usr/bin/env bash
# Sync this repository to C:\kessel on the Windows host and execute a command
# inside Windows interactive Session 1 (WinSta0\Default) via the shared runner queue.
#
# Environment:
#   KESSEL_WIN_HOST       Required SSH host alias/address of the Windows machine.
#   KESSEL_WIN_SHARE_DIR  Host-side shared queue directory (default: ~/Windows/kessel-runner).
#
# Usage:
#   scripts/win_exec.sh [--no-sync] [--timeout 120] "<command>"
set -euo pipefail

if [[ -z "${KESSEL_WIN_HOST:-}" ]]; then
  echo "[win_exec] ERROR: KESSEL_WIN_HOST is required; set it to the Windows SSH host." >&2
  exit 2
fi
WIN_HOST="$KESSEL_WIN_HOST"

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUNNER_DIR="${KESSEL_WIN_SHARE_DIR:-$HOME/Windows/kessel-runner}"
SYNC=1
TIMEOUT=120

while [[ $# -gt 0 ]]; do
  case "$1" in
    --no-sync) SYNC=0; shift ;;
    --timeout) TIMEOUT="$2"; shift 2 ;;
    --) shift; break ;;
    *) break ;;
  esac
done

if [[ $# -lt 1 ]]; then
  echo "Usage: $0 [--no-sync] [--timeout SEC] \"<windows command>\"" >&2
  exit 2
fi
CMD="$*"

mkdir -p "$RUNNER_DIR"

if [[ $SYNC -eq 1 ]]; then
  # Fast one-way sync of code + tests + repo files tests reference (excludes .git, .venv, caches)
  tar -C "$REPO_ROOT" \
    --exclude='.git' --exclude='.venv' --exclude='__pycache__' \
    --exclude='.pytest_cache' --exclude='*.pyc' --exclude='build' \
    -cf - kessel tests pyproject.toml scripts install.py install.ps1 docs README.md LICENSE \
    | ssh -o BatchMode=yes -o ConnectTimeout=5 "$WIN_HOST" \
      'powershell -NoProfile -Command "New-Item -ItemType Directory -Force -Path C:\kessel | Out-Null; tar -xf - -C C:\kessel"'
fi

# Ensure Session 1 runner is alive (fresh heartbeat < 10s)
runner_alive() {
  python3 - "$RUNNER_DIR/alive.json" <<'PY'
import json, sys, time
from pathlib import Path
p = Path(sys.argv[1])
if not p.exists():
    sys.exit(1)
try:
    d = json.loads(p.read_text(encoding="utf-8"))
    age = time.time() - float(d.get("ts", 0))
    sys.exit(0 if age < 10.0 and d.get("desktop_ok") else 1)
except Exception:
    sys.exit(1)
PY
}

if ! runner_alive; then
  scp -q -o BatchMode=yes -o ConnectTimeout=5 "$REPO_ROOT/scripts/win_session_runner.py" "${WIN_HOST}:C:/kessel/win_runner.py" 2>/dev/null || true
  ssh -o BatchMode=yes -o ConnectTimeout=5 "$WIN_HOST" 'schtasks /Run /TN KesselSession1Runner' >/dev/null 2>&1 || true
  for _ in $(seq 1 20); do
    sleep 0.5
    if runner_alive; then
      break
    fi
  done
  if ! runner_alive; then
    echo "[win_exec] ERROR: Session 1 runner is not alive or desktop_ok=false." >&2
    echo "[win_exec] Make sure RDP is open & unlocked, and KesselSession1Runner is running in Session 1." >&2
    [[ -f "$RUNNER_DIR/alive.json" ]] && cat "$RUNNER_DIR/alive.json" >&2
    exit 3
  fi
fi

JOB_ID="$(python3 -c 'import uuid; print(uuid.uuid4().hex[:12])')"
REQ_TMP="$RUNNER_DIR/req_${JOB_ID}.json.tmp"
REQ_FILE="$RUNNER_DIR/req_${JOB_ID}.json"
RES_FILE="$RUNNER_DIR/res_${JOB_ID}.json"

python3 - "$REQ_TMP" "$JOB_ID" "$CMD" "$TIMEOUT" <<'PY'
import json, sys
from pathlib import Path
Path(sys.argv[1]).write_text(json.dumps({
    "id": sys.argv[2],
    "cmd": sys.argv[3],
    "cwd": r"C:\kessel",
    "timeout": float(sys.argv[4]),
}), encoding="utf-8")
PY
mv -f "$REQ_TMP" "$REQ_FILE"

DEADLINE=$(( $(date +%s) + TIMEOUT + 15 ))
while [[ ! -f "$RES_FILE" ]]; do
  if [[ $(date +%s) -ge $DEADLINE ]]; then
    rm -f "$REQ_FILE"
    echo "[win_exec] ERROR: Timed out waiting for result of job $JOB_ID" >&2
    exit 124
  fi
  sleep 0.15
done

python3 - "$RES_FILE" <<'PY'
import json, sys
from pathlib import Path
p = Path(sys.argv[1])
res = json.loads(p.read_text(encoding="utf-8"))
p.unlink(missing_ok=True)
if res.get("stdout"):
    sys.stdout.write(res["stdout"])
    if not res["stdout"].endswith("\n"):
        sys.stdout.write("\n")
if res.get("stderr"):
    sys.stderr.write(res["stderr"])
    if not res["stderr"].endswith("\n"):
        sys.stderr.write("\n")
sys.exit(int(res.get("returncode", 1)))
PY
