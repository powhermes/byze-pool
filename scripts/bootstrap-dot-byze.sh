#!/usr/bin/env bash
# Fresh ~/.byze bootstrap after datadir wipe. Run: sudo bash scripts/bootstrap-dot-byze.sh
set -euo pipefail

BYZE_USER="${BYZE_USER:-byze}"
HOME_DIR="/home/${BYZE_USER}"
DOT="${HOME_DIR}/.byze"
BIN="${HOME_DIR}/byze/build/bin"
CLI="${BIN}/byze-cli -datadir=${DOT} -conf=${DOT}/byze.conf"

[[ "$(id -un)" == "root" ]] || { echo "Run with sudo." >&2; exit 1; }
[[ -f "${DOT}/byze.conf" ]] || { echo "Missing ${DOT}/byze.conf" >&2; exit 1; }

chmod 600 "${DOT}/byze.conf"
chown -R "${BYZE_USER}:${BYZE_USER}" "${DOT}"

for unit in \
  /etc/systemd/system/byzed.service \
  /etc/systemd/system/byze-explorer-api.service \
  /etc/systemd/system/byze-wallet-api.service; do
  if [[ -f "${unit}" ]]; then
    sed -i 's|/home/byze/.byze-v0.2|/home/byze/.byze|g' "${unit}"
  fi
done

if ! grep -q 'datadir=/home/byze/.byze ' /etc/systemd/system/byzed.service 2>/dev/null; then
  sed -i 's|datadir=/home/byze/[^ ]*|datadir=/home/byze/.byze|g' /etc/systemd/system/byzed.service
  sed -i 's|conf=/home/byze/[^ ]*|conf=/home/byze/.byze/byze.conf|g' /etc/systemd/system/byzed.service
fi

systemctl daemon-reload
systemctl enable byzed
systemctl restart byzed

echo "Waiting for RPC..."
for i in $(seq 1 24); do
  if sudo -u "${BYZE_USER}" ${CLI} getblockchaininfo >/dev/null 2>&1; then
    break
  fi
  sleep 5
done

sudo -u "${BYZE_USER}" ${CLI} createwallet "poolwallet" false false "" false true true 2>/dev/null || \
  sudo -u "${BYZE_USER}" ${CLI} loadwallet poolwallet 2>/dev/null || true

FEE="$(${CLI} -rpcwallet=poolwallet getnewaddress "pool-fee" "bech32m" 2>/dev/null || true)"
echo "poolwallet ready. FEE_ADDR=${FEE:-<create manually>}"
${CLI} getblockchaininfo | head -12
systemctl restart byze-sidecar byze-stratum-adapter 2>/dev/null || true
systemctl restart byze-explorer-api byze-wallet-api 2>/dev/null || true
echo "Bootstrap complete. Datadir: ${DOT}"
