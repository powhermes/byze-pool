#!/usr/bin/env bash
set -euo pipefail

if [[ $# -lt 1 ]]; then
  echo "usage: $0 <full_block_hex>" >&2
  exit 1
fi

BLOCK_HEX="$1"
PORT="${SIDECAR_PORT:-8085}"
API_KEY="${SIDECAR_API_KEY:-}"

if [[ -f "$(dirname "$0")/../.env" ]]; then
  # shellcheck disable=SC1091
  source "$(dirname "$0")/../.env"
  PORT="${SIDECAR_PORT:-8085}"
  API_KEY="${SIDECAR_API_KEY:-}"
fi

if [[ -z "${API_KEY}" ]]; then
  echo "SIDECAR_API_KEY is not set (in environment or .env)." >&2
  exit 1
fi

curl -fsS -X POST "http://127.0.0.1:${PORT}/submit-candidate" \
  -H "Content-Type: application/json" \
  -H "X-Pool-Api-Key: ${API_KEY}" \
  -d "{\"block_hex\":\"${BLOCK_HEX}\"}"
