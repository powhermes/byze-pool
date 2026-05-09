#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

cd "${ROOT_DIR}"

PORT="${SIDECAR_PORT:-8085}"
if [[ -f ".env" ]]; then
  # shellcheck disable=SC1091
  source ".env"
  PORT="${SIDECAR_PORT:-8085}"
fi

echo "== docker compose ps =="
if command -v docker >/dev/null 2>&1; then
  docker compose ps || true
else
  echo "docker not installed; skipping compose status."
fi
echo
echo "== sidecar healthz =="
curl -fsS "http://127.0.0.1:${PORT}/healthz" | python3 -m json.tool
