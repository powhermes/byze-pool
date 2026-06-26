#!/usr/bin/env bash
# Put pool.byze.org in maintenance mode (static page, no stratum/API proxy).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WEB="/var/www/byze-pool-web"
MAINT="$ROOT/web/maintenance.html"

echo "==> Stop pool services"
sudo systemctl stop byze-stratum-adapter.service byze-sidecar.service byze-pool-payout.timer byze-pool-payout.service 2>/dev/null || true
sudo systemctl disable byze-stratum-adapter.service byze-pool-payout.timer 2>/dev/null || true
systemctl --user stop byze-pool-payout.timer 2>/dev/null || true
systemctl --user disable byze-pool-payout.timer 2>/dev/null || true

echo "==> Deploy maintenance page"
cp "$MAINT" "$WEB/index.html"
cp "$MAINT" "$WEB/maintenance.html"

echo "==> Install nginx maintenance vhost (sudo)"
sudo cp "$ROOT/nginx/pool.byze.org.maintenance" /etc/nginx/sites-available/pool.byze.org
sudo nginx -t
sudo systemctl reload nginx

echo "==> Done. Verify: curl -sI https://pool.byze.org/ | head -3"
