#!/usr/bin/env bash
set -euo pipefail

SITE_CONF="${1:-/etc/nginx/sites-available/pool.byze.org}"
WEB_SNIPPET_SOURCE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/nginx/pool-web-locations.conf"
API_SNIPPET_SOURCE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/nginx/pool-api-locations.conf"

if [[ ! -f "${SITE_CONF}" ]]; then
  echo "Nginx site file not found: ${SITE_CONF}" >&2
  exit 1
fi

TMP_CLEAN="$(mktemp)"
TMP_FINAL="$(mktemp)"
trap 'rm -f "${TMP_CLEAN}" "${TMP_FINAL}"' EXIT

# Remove previously inserted tagged block and any existing /pool location blocks.
awk '
  function count_char(s, ch,   i, c) {
    c = 0
    for (i = 1; i <= length(s); i++) {
      if (substr(s, i, 1) == ch) c++
    }
    return c
  }
  BEGIN {
    skip_tagged = 0
    skip_pool_block = 0
    brace_depth = 0
  }
  /# BEGIN BYZE_POOL_WEB_ROUTES/ { skip_tagged=1; next }
  /# END BYZE_POOL_WEB_ROUTES/   { skip_tagged=0; next }
  {
    if (skip_tagged == 1) next

    if (skip_pool_block == 0 && $0 ~ /^[[:space:]]*location([[:space:]]+=|[[:space:]]+\^~|[[:space:]]+~\*?|[[:space:]])[[:space:]]*\/pool(\/|[[:space:]]|\{)/) {
      skip_pool_block = 1
      brace_depth = count_char($0, "{") - count_char($0, "}")
      if (brace_depth <= 0) {
        skip_pool_block = 0
        brace_depth = 0
      }
      next
    }

    if (skip_pool_block == 1) {
      brace_depth += count_char($0, "{")
      brace_depth -= count_char($0, "}")
      if (brace_depth <= 0) {
        skip_pool_block = 0
        brace_depth = 0
      }
      next
    }

    print
  }
' "${SITE_CONF}" > "${TMP_CLEAN}"

WEB_SNIPPET="$(cat "${WEB_SNIPPET_SOURCE}")"
API_SNIPPET="$(cat "${API_SNIPPET_SOURCE}")"

awk -v web="${WEB_SNIPPET}" -v api="${API_SNIPPET}" '
  BEGIN { n=0 }
  { n += 1; lines[n] = $0 }
  END {
    last_close = 0
    for (i = 1; i <= n; i++) {
      if (lines[i] ~ /^}$/) last_close = i
    }
    if (last_close == 0) {
      for (i = 1; i <= n; i++) print lines[i]
      printf "\n%s\n\n%s\n", api, web
      exit
    }
    for (i = 1; i < last_close; i++) print lines[i]
    whole = ""
    for (i = 1; i <= n; i++) {
      whole = whole lines[i] "\n"
    }
    if (whole !~ /\/api\/pool\/healthz/ && whole !~ /\/api\/pool\/submit-candidate/) {
      printf "\n%s\n", api
    }
    printf "\n%s\n", web
    print lines[last_close]
    for (i = last_close + 1; i <= n; i++) print lines[i]
  }
' "${TMP_CLEAN}" > "${TMP_FINAL}"

cp "${SITE_CONF}" "${SITE_CONF}.bak.$(date +%s)"
cp "${TMP_FINAL}" "${SITE_CONF}"

echo "Repaired nginx site file: ${SITE_CONF}"
echo "Now run:"
echo "  sudo nginx -t"
echo "  sudo systemctl reload nginx"
