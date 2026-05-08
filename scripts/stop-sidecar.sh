#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
PID_FILE="${ROOT_DIR}/sidecar.pid"

if [[ ! -f "${PID_FILE}" ]]; then
  echo "No PID file found; sidecar may not be running."
  exit 0
fi

PID="$(cat "${PID_FILE}")"
if kill -0 "${PID}" 2>/dev/null; then
  kill "${PID}"
  echo "Stopped sidecar PID ${PID}."
else
  echo "Process ${PID} not running."
fi

rm -f "${PID_FILE}"
