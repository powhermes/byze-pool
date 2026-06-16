#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
LOG_DIR="${ROOT_DIR}/logs"
PID_FILE="${ROOT_DIR}/stratum-adapter.pid"

cd "${ROOT_DIR}"

if [[ ! -f ".env" ]]; then
  echo "Missing .env. Create it from .env.example first." >&2
  exit 1
fi

if [[ -f "${PID_FILE}" ]] && kill -0 "$(cat "${PID_FILE}")" 2>/dev/null; then
  echo "Stratum adapter already running (PID $(cat "${PID_FILE}"))."
  exit 0
fi

# shellcheck disable=SC1091
set -a
source ".env"
set +a

mkdir -p "${LOG_DIR}"

PY="${ROOT_DIR}/.venv/bin/python3"
if [[ ! -x "${PY}" ]]; then
  echo "Missing venv python at ${PY}. Run ./scripts/setup-venv.sh" >&2
  exit 1
fi

nohup "${PY}" "${ROOT_DIR}/stratum-adapter/adapter.py" \
  > "${LOG_DIR}/stratum-adapter.log" 2>&1 &

echo $! > "${PID_FILE}"
echo "Stratum adapter started on ${STRATUM_BIND_HOST:-0.0.0.0}:${STRATUM_PORT:-3333} (PID $(cat "${PID_FILE}"))."
