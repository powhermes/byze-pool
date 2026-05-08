#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
PID_FILE="${ROOT_DIR}/stratum-adapter.pid"

if [[ -f "${ROOT_DIR}/.env" ]]; then
  # shellcheck disable=SC1091
  source "${ROOT_DIR}/.env"
fi

echo "== stratum adapter =="
if [[ -f "${PID_FILE}" ]] && kill -0 "$(cat "${PID_FILE}")" 2>/dev/null; then
  echo "running: PID $(cat "${PID_FILE}")"
else
  echo "not running"
fi

echo
echo "== listen probe =="
python3 - <<'PY'
import os, socket
host=os.environ.get("STRATUM_BIND_HOST","127.0.0.1")
if host=="0.0.0.0":
    host="127.0.0.1"
port=int(os.environ.get("STRATUM_PORT","3333"))
s=socket.socket()
s.settimeout(2)
try:
    s.connect((host, port))
    print(f"ok: tcp://{host}:{port}")
except Exception as e:
    print(f"fail: tcp://{host}:{port} -> {e}")
finally:
    s.close()
PY
