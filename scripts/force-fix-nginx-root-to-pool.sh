#!/usr/bin/env bash
set -euo pipefail

SITE_CONF="${1:-/etc/nginx/sites-available/pool.byze.org}"
TMP_FILE="$(mktemp)"
trap 'rm -f "${TMP_FILE}"' EXIT

if [[ ! -f "${SITE_CONF}" ]]; then
  echo "Nginx site file not found: ${SITE_CONF}" >&2
  exit 1
fi

awk '
  function count_char(s, ch,   i, c) {
    c = 0
    for (i = 1; i <= length(s); i++) if (substr(s, i, 1) == ch) c++
    return c
  }
  BEGIN {
    skip_tagged = 0
    skip_root_block = 0
    skip_pool_block = 0
    root_depth = 0
    pool_depth = 0
  }
  /# BEGIN BYZE_POOL_WEB_ROUTES/ { skip_tagged=1; next }
  /# END BYZE_POOL_WEB_ROUTES/   { skip_tagged=0; next }
  {
    if (skip_tagged == 1) next

    if (skip_root_block == 0 && $0 ~ /^[[:space:]]*location[[:space:]]*=[[:space:]]*\/[[:space:]]*\{/) {
      skip_root_block = 1
      root_depth = count_char($0, "{") - count_char($0, "}")
      if (root_depth <= 0) { skip_root_block = 0; root_depth = 0 }
      next
    }
    if (skip_root_block == 1) {
      root_depth += count_char($0, "{")
      root_depth -= count_char($0, "}")
      if (root_depth <= 0) { skip_root_block = 0; root_depth = 0 }
      next
    }

    if (skip_pool_block == 0 && $0 ~ /^[[:space:]]*location([[:space:]]+=|[[:space:]]+\^~|[[:space:]]+~\*?|[[:space:]])[[:space:]]*\/pool(\/|[[:space:]]|\{)/) {
      skip_pool_block = 1
      pool_depth = count_char($0, "{") - count_char($0, "}")
      if (pool_depth <= 0) { skip_pool_block = 0; pool_depth = 0 }
      next
    }
    if (skip_pool_block == 1) {
      pool_depth += count_char($0, "{")
      pool_depth -= count_char($0, "}")
      if (pool_depth <= 0) { skip_pool_block = 0; pool_depth = 0 }
      next
    }

    lines[++n] = $0
  }
  END {
    last_close = 0
    for (i = 1; i <= n; i++) if (lines[i] ~ /^}$/) last_close = i

    snippet = "# BEGIN BYZE_POOL_WEB_ROUTES\n" \
              "location = / {\n" \
              "    return 302 /pool/;\n" \
              "}\n\n" \
              "location = /pool {\n" \
              "    return 301 /pool/;\n" \
              "}\n\n" \
              "location ^~ /pool/ {\n" \
              "    alias /var/www/byze-pool-web/;\n" \
              "    index index.html;\n" \
              "    try_files $uri $uri/ /index.html;\n" \
              "}\n" \
              "# END BYZE_POOL_WEB_ROUTES"

    if (last_close == 0) {
      for (i = 1; i <= n; i++) print lines[i]
      print "\n" snippet
      exit
    }

    for (i = 1; i < last_close; i++) print lines[i]
    print "\n" snippet
    print lines[last_close]
    for (i = last_close + 1; i <= n; i++) print lines[i]
  }
' "${SITE_CONF}" > "${TMP_FILE}"

cp "${SITE_CONF}" "${SITE_CONF}.bak.$(date +%s)"
cp "${TMP_FILE}" "${SITE_CONF}"

echo "Patched ${SITE_CONF}"
echo "Run:"
echo "  sudo nginx -t"
echo "  sudo systemctl reload nginx"
