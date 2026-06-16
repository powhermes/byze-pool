#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
VENV_DIR="${ROOT_DIR}/.venv"
LOG_DIR="${ROOT_DIR}/logs"
PID_FILE="${ROOT_DIR}/sidecar.pid"

cd "${ROOT_DIR}"

if [[ ! -f ".env" ]]; then
  echo "Missing .env. Create it from .env.example first." >&2
  exit 1
fi

# shellcheck disable=SC1091
set -a
source ".env"
set +a

mkdir -p "${LOG_DIR}"

if [[ -f "${PID_FILE}" ]] && kill -0 "$(cat "${PID_FILE}")" 2>/dev/null; then
  echo "Sidecar already running (PID $(cat "${PID_FILE}"))."
  exit 0
fi

UVICORN_BIN="${VENV_DIR}/bin/uvicorn"
if [[ ! -x "${UVICORN_BIN}" ]]; then
  UVICORN_BIN="$(command -v uvicorn || true)"
fi
if [[ -z "${UVICORN_BIN}" ]]; then
  echo "uvicorn not found. Run ./scripts/setup-venv.sh first." >&2
  exit 1
fi

nohup "${UVICORN_BIN}" sidecar.app:app \
  --app-dir "${ROOT_DIR}" \
  --host 127.0.0.1 \
  --port "${SIDECAR_PORT:-8085}" \
  --workers "${SIDECAR_WORKERS:-1}" \
  --limit-concurrency "${SIDECAR_LIMIT_CONCURRENCY:-64}" \
  --limit-max-requests "${SIDECAR_LIMIT_MAX_REQUESTS:-2000}" \
  > "${LOG_DIR}/sidecar.log" 2>&1 &

echo $! > "${PID_FILE}"
echo "Sidecar started on 127.0.0.1:${SIDECAR_PORT:-8085} (PID $(cat "${PID_FILE}"))."
