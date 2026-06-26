#!/usr/bin/env bash
# v0.2 mainnet cutover — requires sudo once. Does NOT touch ~/.byze or pool.db.
set -euo pipefail

BYZE_BIN=/home/byze/byze/build/bin
V02=/home/byze/.byze-v0.2
CLI="${BYZE_BIN}/byze-cli -datadir=${V02} -conf=${V02}/byze.conf"

echo "== 1. Archive marker (v0.1 untouched) =="
touch /home/byze/.byze/ARCHIVED_V01_DO_NOT_RESUME_FOR_PRODUCTION

echo "== 2. Stop dummy peer =="
"${BYZE_BIN}/byze-cli" -datadir=/home/byze/.byze-v0.2-dummypeer \
  -conf=/home/byze/.byze-v0.2-dummypeer/byze.conf stop 2>/dev/null || true

echo "== 3. Backup + patch byzed.service (v0.2) =="
cp /etc/systemd/system/byzed.service /etc/systemd/system/byzed.service.v0.1.bak
tee /etc/systemd/system/byzed.service >/dev/null <<'EOF'
[Unit]
Description=Byze daemon (v0.2 mainnet)
After=network-online.target
Wants=network-online.target

[Service]
User=byze
Group=byze
Type=forking

ExecStart=/home/byze/byze/build/bin/byzed -datadir=/home/byze/.byze-v0.2 -conf=/home/byze/.byze-v0.2/byze.conf -daemon
ExecStop=/home/byze/byze/build/bin/byze-cli -datadir=/home/byze/.byze-v0.2 -conf=/home/byze/.byze-v0.2/byze.conf stop

Restart=on-failure
RestartSec=10
TimeoutStopSec=120

[Install]
WantedBy=multi-user.target
EOF

echo "== 4. Stop manual byzed / pool processes =="
${CLI} stop 2>/dev/null || true
pkill -f 'uvicorn sidecar.app' 2>/dev/null || true
pkill -f 'stratum-adapter/adapter.py' 2>/dev/null || true
rm -f /home/byze/byze-pool/sidecar.pid /home/byze/byze-pool/stratum-adapter.pid

echo "== 5. Stop user API units (system units will own ports) =="
sudo -u byze XDG_RUNTIME_DIR=/run/user/$(id -u byze) \
  systemctl --user stop byze-explorer-api.service byze-wallet-api.service 2>/dev/null || true

echo "== 6. systemd daemon-reload + byzed =="
systemctl daemon-reload
systemctl enable --now byzed.service
sleep 3
${CLI} getblockchaininfo | python3 -c "import sys,json; d=json.load(sys.stdin); print('blocks', d['blocks'], 'chain', d.get('chain'))"

echo "== 7. Pool sidecar + stratum =="
systemctl enable --now byze-sidecar.service byze-stratum-adapter.service
sleep 2

echo "== 8. Explorer + wallet deploy =="
cd /home/byze/byze-web
export BYZE_CONF=/home/byze/.byze-v0.2/byze.conf
./scripts/deploy.sh

echo "== 9. Health checks =="
curl -fsS http://127.0.0.1:8085/healthz | python3 -m json.tool
curl -fsS http://127.0.0.1:3001/health
curl -fsS http://127.0.0.1:3001/status | python3 -m json.tool
systemctl is-active byzed byze-sidecar byze-stratum-adapter byze-explorer-api byze-wallet-api
systemctl is-active byze-pool-payout.timer || echo "payout timer: inactive (expected)"

echo "Cutover complete. Payout timer left OFF — enable manually when ready."
