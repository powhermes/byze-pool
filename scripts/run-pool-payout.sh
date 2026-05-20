#!/usr/bin/env bash
# Operator payout runner. Default dry-run; set POOL_PAYOUT_AUTO_SEND=1 to execute sendmany.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck source=/dev/null
source "$ROOT/.env" 2>/dev/null || true
VENV="$ROOT/.venv/bin/python"
if [[ ! -x "$VENV" ]]; then
  VENV=python3
fi
cd "$ROOT/stratum-adapter"
if [[ "${POOL_PAYOUT_AUTO_SEND:-0}" == "1" ]]; then
  exec "$VENV" payouts.py --sendmany --notes "scheduled payout"
fi
exec "$VENV" payouts.py --dry-run
