#!/usr/bin/env bash
set -euo pipefail

SITE_CONF="${1:-/etc/nginx/sites-available/pool.byze.org}"
SNIPPET_SOURCE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/nginx/pool-web-locations.conf"

if [[ ! -f "${SITE_CONF}" ]]; then
  echo "Nginx site file not found: ${SITE_CONF}" >&2
  exit 1
fi

if grep -nE "BEGIN BYZE_POOL_WEB_ROUTES|location \^~ /pool/" "${SITE_CONF}" >/dev/null; then
  echo "Pool web routes already appear present in ${SITE_CONF}; skipping."
  exit 0
fi

TMP_FILE="$(mktemp)"
trap 'rm -f "${TMP_FILE}"' EXIT

awk -v snippet="${SNIPPET_SOURCE}" '
  BEGIN {
    n=0
    while ((getline line < snippet) > 0) {
      s = s line "\n"
    }
    close(snippet)
  }
  {
    n += 1
    lines[n] = $0
  }
  END {
    last_close = 0
    for (i = 1; i <= n; i++) {
      if (lines[i] ~ /^}$/) {
        last_close = i
      }
    }
    if (last_close == 0) {
      for (i = 1; i <= n; i++) print lines[i]
      printf "\n%s\n", s
      exit
    }
    for (i = 1; i < last_close; i++) print lines[i]
    printf "\n%s\n", s
    print lines[last_close]
    for (i = last_close + 1; i <= n; i++) print lines[i]
  }
' "${SITE_CONF}" > "${TMP_FILE}"

cp "${TMP_FILE}" "${SITE_CONF}"
echo "Updated ${SITE_CONF} with /pool routes."
