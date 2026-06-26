#!/usr/bin/env bash
# Allocate a poolwallet quantum_program receive address for block rewards (payout treasury).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck source=/dev/null
source "$ROOT/.env" 2>/dev/null || true

CLI="${BYZE_CLI:-$HOME/byze/build/bin/byze-cli -datadir=$HOME/.byze -conf=$HOME/.byze/byze.conf}"
WALLET="${BYZE_RPC_WALLET:-poolwallet}"
ENV_FILE="$ROOT/.env"

ADDR=""
SCRIPT=""
DESC=""
for _ in $(seq 1 20); do
  ADDR="$(${CLI} -rpcwallet="${WALLET}" getnewaddress "pool-coinbase" "bech32m")"
  INFO="$(${CLI} -rpcwallet="${WALLET}" getaddressinfo "${ADDR}")"
  SCRIPT="$(python3 -c "import json,sys; print(json.load(sys.stdin).get('scriptPubKey',''))" <<<"${INFO}")"
  DESC="$(python3 -c "import json,sys; print(json.load(sys.stdin).get('desc',''))" <<<"${INFO}")"
  if [[ "${DESC}" == addr\(* || "${DESC}" == quantum_program\(* ]]; then
    break
  fi
  echo "skip ${ADDR} (${DESC%%(*}) — need addr/quantum_program for payouts" >&2
done

if [[ "${DESC}" != addr\(* && "${DESC}" != quantum_program\(* ]]; then
  echo "could not allocate spendable pool-coinbase address after 20 tries" >&2
  exit 1
fi

echo "POOL_COINBASE_ADDRESS=${ADDR}"
echo "POOL_COINBASE_SCRIPT_HEX=${SCRIPT}"

if [[ "${1:-}" == "--write-env" ]]; then
  tmp="$(mktemp)"
  grep -v '^POOL_COINBASE_ADDRESS=' "${ENV_FILE}" 2>/dev/null | grep -v '^POOL_COINBASE_SCRIPT_HEX=' >"${tmp}" || true
  {
    cat "${tmp}"
    echo "POOL_COINBASE_ADDRESS=${ADDR}"
    echo "POOL_COINBASE_SCRIPT_HEX=${SCRIPT}"
  } >"${ENV_FILE}.new"
  mv "${ENV_FILE}.new" "${ENV_FILE}"
  rm -f "${tmp}"
  echo "Updated ${ENV_FILE}"
  echo "Restart: sudo systemctl restart byze-stratum-adapter.service"
  echo "Rebuild/restart byze-miner on mining nodes so coinbases pay to poolwallet."
fi
