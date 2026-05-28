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
DB="${POOL_SQLITE_PATH:-$ROOT/data/pool.db}"
exec "$VENV" "$ROOT/stratum-adapter/payouts.py" \
  --db "$DB" \
  --sendmany \
  --notes "scheduled payout"
