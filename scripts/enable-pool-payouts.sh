#!/usr/bin/env bash
# Install and enable scheduled pool payouts (systemd timer, default every 30 minutes).
#
#   bash scripts/enable-pool-payouts.sh           # dry-run first, then enable timer
#   bash scripts/enable-pool-payouts.sh --now     # enable timer + run one payout now
#   bash scripts/enable-pool-payouts.sh --dry-run  # dry-run only, do not enable timer
#
# Requires sudo to install units under /etc/systemd/system/.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck source=/dev/null
source "$ROOT/.env" 2>/dev/null || true

VENV="$ROOT/.venv/bin/python3"
DB="${POOL_SQLITE_PATH:-$ROOT/data/pool.db}"
DRY_ONLY=0
RUN_NOW=0
for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_ONLY=1 ;;
    --now) RUN_NOW=1 ;;
  esac
done

echo "==> Pool wallet liquidity"
"$VENV" "$ROOT/scripts/pool-wallet-liquidity.py"

echo "==> Payout dry-run (no broadcast)"
"$VENV" "$ROOT/stratum-adapter/payouts.py" --db "$DB" --sendmany --dry-run || true

if [[ "$DRY_ONLY" -eq 1 ]]; then
  echo "Dry-run only (--dry-run). Timer not installed."
  exit 0
fi

if [[ "$(id -u)" -ne 0 ]]; then
  echo "Installing systemd units (sudo required)…"
  exec sudo bash "$0" ${RUN_NOW:+--now}
fi

echo "==> Install byze-pool-payout.{service,timer}"
cp "$ROOT/systemd/byze-pool-payout.service" /etc/systemd/system/
cp "$ROOT/systemd/byze-pool-payout.timer" /etc/systemd/system/
systemctl daemon-reload

# Prefer system timer; disable user-scoped duplicate if present.
systemctl disable --now byze-pool-payout.timer 2>/dev/null || true
sudo -u byze systemctl --user disable --now byze-pool-payout.timer 2>/dev/null || true

systemctl enable byze-pool-payout.timer
systemctl start byze-pool-payout.timer

echo "==> Timer status"
systemctl status byze-pool-payout.timer --no-pager || true
systemctl list-timers byze-pool-payout.timer --no-pager || true

if [[ "$RUN_NOW" -eq 1 ]]; then
  echo "==> Run payout now"
  systemctl start byze-pool-payout.service
  tail -20 "${POOL_PAYOUT_LOG_PATH:-$ROOT/data/payout.log}" 2>/dev/null || true
fi

echo ""
echo "Scheduled payouts enabled (every 30 minutes)."
echo "  journal: journalctl -u byze-pool-payout.service -n 50"
echo "  log:     tail -f ${POOL_PAYOUT_LOG_PATH:-$ROOT/data/payout.log}"
