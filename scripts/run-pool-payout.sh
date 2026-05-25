#!/usr/bin/env bash
# Production payout runner: executes sendmany via payouts.py.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck source=/dev/null
source "$ROOT/.env" 2>/dev/null || true
VENV="$ROOT/.venv/bin/python"
if [[ ! -x "$VENV" ]]; then
  VENV=python3
fi
cd "$ROOT/stratum-adapter"
exec "$VENV" payouts.py --sendmany --notes "scheduled payout"
