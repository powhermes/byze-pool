#!/usr/bin/env bash
# Stop pool mining + payouts. Keeps byzed (node/explorer) running.
# Requires sudo once (systemd units under /etc/systemd/system/).
set -euo pipefail

echo "==> Stopping pool services (sudo)…"
sudo systemctl stop byze-stratum-adapter.service byze-sidecar.service byze-pool-payout.timer byze-pool-payout.service

echo "==> Disabling auto-start until you re-enable…"
sudo systemctl disable byze-stratum-adapter.service byze-pool-payout.timer

echo "==> Stopping user-scoped payout timer (if any)…"
systemctl --user stop byze-pool-payout.timer 2>/dev/null || true
systemctl --user disable byze-pool-payout.timer 2>/dev/null || true

echo "==> Status"
systemctl is-active byze-stratum-adapter byze-sidecar byze-pool-payout.timer 2>&1 || true
ss -tlnp 2>/dev/null | grep -E ':3333|:8085' || echo "ports 3333/8085 closed (pool down)"
echo ""
echo "Node (byzed) left running. To bring pool back later:"
echo "  sudo systemctl enable --now byze-stratum-adapter"
echo "  # load poolwallet first, then: bash scripts/enable-pool-payouts.sh"
