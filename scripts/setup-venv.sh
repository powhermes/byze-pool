#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
SIDECAR_DIR="${ROOT_DIR}/sidecar"
VENV_DIR="${ROOT_DIR}/.venv"

python3 -m venv "${VENV_DIR}"
# shellcheck disable=SC1091
source "${VENV_DIR}/bin/activate"
pip install --upgrade pip
pip install -r "${SIDECAR_DIR}/requirements.txt"
pip install -r "${ROOT_DIR}/stratum-adapter/requirements.txt"

echo "Python venv ready at ${VENV_DIR}"
