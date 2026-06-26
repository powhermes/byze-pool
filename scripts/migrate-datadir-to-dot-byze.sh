#!/usr/bin/env bash
# Standardize on ~/.byze: delete old archives/disposable datadirs, promote v0.2.
# Run: sudo bash /home/byze/byze-pool/scripts/migrate-datadir-to-dot-byze.sh
set -euo pipefail

BYZE_USER="${BYZE_USER:-byze}"
HOME_DIR="/home/${BYZE_USER}"
V02="${HOME_DIR}/.byze-v0.2"
DOT="${HOME_DIR}/.byze"

if [[ "$(id -un)" != "root" ]]; then
  echo "Run with sudo." >&2
  exit 1
fi

echo "== Stop pool stack =="
systemctl stop byze-pool-payout.timer 2>/dev/null || true
systemctl stop byze-stratum-adapter byze-sidecar byzed 2>/dev/null || true
sudo -u "${BYZE_USER}" systemctl --user stop byze-explorer-api byze-wallet-api 2>/dev/null || true

echo "== Delete disposable / archive datadirs =="
for dir in \
  "${DOT}" \
  "${HOME_DIR}/.byze-v0.2-dummypeer" \
  "${HOME_DIR}/.byze-v0.2-release-verify" \
  "${HOME_DIR}/.byze-v0.1-archived-"*; do
  if [[ -e "${dir}" ]]; then
    echo "  rm -rf ${dir}"
    rm -rf "${dir}"
  fi
done

if [[ ! -d "${V02}" ]]; then
  echo "ERROR: ${V02} missing; cannot promote active v0.2 datadir." >&2
  exit 1
fi

echo "== Promote ${V02} -> ${DOT} =="
mv "${V02}" "${DOT}"
chown -R "${BYZE_USER}:${BYZE_USER}" "${DOT}"
chmod 600 "${DOT}/byze.conf" 2>/dev/null || true

echo "== Patch systemd (system + user) =="
for unit in \
  /etc/systemd/system/byzed.service \
  /etc/systemd/system/byze-explorer-api.service \
  /etc/systemd/system/byze-wallet-api.service \
  "${HOME_DIR}/.config/systemd/user/byze-explorer-api.service" \
  "${HOME_DIR}/.config/systemd/user/byze-wallet-api.service"; do
  if [[ -f "${unit}" ]]; then
    sed -i 's|/home/byze/.byze-v0.2|/home/byze/.byze|g' "${unit}"
    echo "  patched ${unit}"
  fi
done

systemctl daemon-reload
sudo -u "${BYZE_USER}" XDG_RUNTIME_DIR="/run/user/$(id -u ${BYZE_USER})" \
  systemctl --user daemon-reload 2>/dev/null || true

echo "== Start byzed =="
systemctl enable byzed
systemctl start byzed
sleep 5
systemctl start byze-sidecar byze-stratum-adapter 2>/dev/null || true
systemctl start byze-explorer-api byze-wallet-api 2>/dev/null || true

echo "== Done =="
echo "Active datadir: ${DOT}"
sudo -u "${BYZE_USER}" /home/byze/byze/build/bin/byze-cli \
  -datadir="${DOT}" -conf="${DOT}/byze.conf" getblockchaininfo 2>/dev/null | head -8 || true
