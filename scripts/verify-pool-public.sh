#!/usr/bin/env bash
# Smoke-test pool API locally and via public hostname.
set -euo pipefail

HOST="${1:-pool.byze.org}"
BASE_LOCAL="http://127.0.0.1:8086"
BASE_PUBLIC="https://${HOST}"

fail() { echo "FAIL: $*" >&2; exit 1; }
ok() { echo "OK: $*"; }

echo "=== Local backend (8086) ==="
if curl -sf --max-time 5 "${BASE_LOCAL}/api/pool/stats" | python3 -c "
import json,sys
d=json.load(sys.stdin)
assert 'pool' in d or 'hashrate' in d or 'active_round_id' in d, d
print('stats keys:', list(d.keys())[:8])
" 2>/dev/null; then
  ok "local /api/pool/stats"
else
  BODY=$(curl -s --max-time 5 "${BASE_LOCAL}/api/pool/stats" | head -c 200)
  echo "WARN: local stats may be old adapter (restart stratum): ${BODY}"
fi

curl -sf --max-time 5 "${BASE_LOCAL}/healthz" >/dev/null && ok "local /healthz" || true
curl -sf --max-time 5 "${BASE_LOCAL}/api/pool/healthz" >/dev/null && ok "local /api/pool/healthz (new API)" || echo "WARN: /api/pool/healthz missing (old API — restart byze-stratum-adapter)"

echo ""
echo "=== Public nginx (${BASE_PUBLIC}) ==="
CODE=$(curl -sk -o /tmp/pool-stats-test.json -w "%{http_code}" --max-time 10 "${BASE_PUBLIC}/api/pool/stats")
BODY=$(head -c 300 /tmp/pool-stats-test.json)
echo "HTTP ${CODE} body: ${BODY}"

if [[ "${CODE}" == "200" ]] && [[ "${BODY}" == "{"* ]]; then
  ok "public /api/pool/stats returns JSON"
else
  fail "public /api/pool/stats — expected HTTP 200 JSON. If nginx HTML 404: run sudo nginx -t && sudo systemctl reload nginx"
fi

CODE_H=$(curl -sk -o /tmp/pool-health-test.json -w "%{http_code}" --max-time 10 "${BASE_PUBLIC}/api/pool/healthz")
echo "healthz HTTP ${CODE_H}: $(head -c 200 /tmp/pool-health-test.json)"

CODE_P=$(curl -sk -o /dev/null -w "%{http_code}" --max-time 10 "${BASE_PUBLIC}/pool/")
[[ "${CODE_P}" == "200" ]] && ok "public /pool/ dashboard" || echo "WARN: /pool/ HTTP ${CODE_P}"

echo ""
echo "=== Reconcile ==="
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
if [[ -f "${ROOT}/.env" ]]; then
  # shellcheck source=/dev/null
  source "${ROOT}/.env"
fi
DB="${POOL_SQLITE_PATH:-${ROOT}/data/pool.db}"
if [[ -f "${DB}" ]]; then
  python3 "${ROOT}/scripts/pool-reconcile.py" --db "${DB}" || true
fi

echo "Done."
