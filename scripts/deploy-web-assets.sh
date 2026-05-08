#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
SRC_DIR="${ROOT_DIR}/web"
DEST_DIR="${1:-/var/www/byze-pool-web}"

if [[ ! -d "${SRC_DIR}" ]]; then
  echo "Missing web source directory: ${SRC_DIR}" >&2
  exit 1
fi

if [[ "${EUID}" -ne 0 ]]; then
  echo "Run as root (e.g. sudo bash ./scripts/deploy-web-assets.sh)." >&2
  exit 1
fi

mkdir -p "${DEST_DIR}"
cp -r "${SRC_DIR}/." "${DEST_DIR}/"
chown -R root:root "${DEST_DIR}"
find "${DEST_DIR}" -type d -exec chmod 755 {} \;
find "${DEST_DIR}" -type f -exec chmod 644 {} \;

echo "Deployed web assets to ${DEST_DIR}"
