#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
SERVICE_TEMPLATE="${ROOT_DIR}/systemd/byze-stratum-adapter.service"
SERVICE_NAME="byze-stratum-adapter.service"
SYSTEMD_DIR="/etc/systemd/system"
TARGET_SERVICE_PATH="${SYSTEMD_DIR}/${SERVICE_NAME}"

if [[ ! -f "${SERVICE_TEMPLATE}" ]]; then
  echo "Missing service template: ${SERVICE_TEMPLATE}" >&2
  exit 1
fi

if [[ ! -f "${ROOT_DIR}/.env" ]]; then
  echo "Missing ${ROOT_DIR}/.env. Create it from .env.example first." >&2
  exit 1
fi

if [[ ! -x "${ROOT_DIR}/.venv/bin/python3" ]]; then
  echo "Missing ${ROOT_DIR}/.venv/bin/python3. Run ./scripts/setup-venv.sh first." >&2
  exit 1
fi

if [[ "${EUID}" -ne 0 ]]; then
  echo "Run as root (e.g. sudo ./scripts/install-stratum-adapter-systemd.sh)." >&2
  exit 1
fi

mkdir -p "${SYSTEMD_DIR}"
cp "${SERVICE_TEMPLATE}" "${TARGET_SERVICE_PATH}"
systemctl daemon-reload
systemctl enable "${SERVICE_NAME}"

echo "Installed ${SERVICE_NAME} -> ${TARGET_SERVICE_PATH}"
echo
echo "Next commands:"
echo "  sudo systemctl restart ${SERVICE_NAME}"
echo "  sudo systemctl status ${SERVICE_NAME} --no-pager"
echo "  sudo journalctl -u ${SERVICE_NAME} -f"
