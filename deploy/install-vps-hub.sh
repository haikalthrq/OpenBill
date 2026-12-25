#!/usr/bin/env bash
set -euo pipefail

# Install or upgrade OpenBill on a Linux VPS as a full Hub Dashboard (`serve`)
# with built-in session login (`OPENBILL_DASHBOARD_PASSWORD`) and PC Auto-Push ingest (`OPENBILL_INGEST_TOKEN`).
#
# Usage:
#   sudo bash deploy/install-vps-hub.sh [--port 8787] [--host 127.0.0.1] [--user $SUDO_USER] [--password <pw>]

PORT="8787"
BIND_HOST="127.0.0.1"
RUN_USER="${SUDO_USER:-$USER}"
PASSWORD=""
INSTALL_DIR="$(cd "$(dirname "$0")/.." && pwd)"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --port) PORT="$2"; shift 2 ;;
    --host) BIND_HOST="$2"; shift 2 ;;
    --user) RUN_USER="$2"; shift 2 ;;
    --password) PASSWORD="$2"; shift 2 ;;
    *) echo "Unknown flag: $1" >&2; exit 1 ;;
  esac
done

mkdir -p /etc/openbill
ENV_FILE="/etc/openbill/hub.env"
OLD_ENV="/etc/openbill/collector.env"

# Reuse existing collector token if upgrading from headless collector
EXISTING_TOKEN=""
if [[ -f "$ENV_FILE" ]]; then
  EXISTING_TOKEN="$(grep -E '^OPENBILL_INGEST_TOKEN=' "$ENV_FILE" | head -n1 | cut -d= -f2- || true)"
elif [[ -f "$OLD_ENV" ]]; then
  EXISTING_TOKEN="$(grep -E '^OPENBILL_COLLECTOR_TOKEN=' "$OLD_ENV" | head -n1 | cut -d= -f2- || true)"
fi
TOKEN="${EXISTING_TOKEN:-$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')}"

EXISTING_PW=""
if [[ -f "$ENV_FILE" ]]; then
  EXISTING_PW="$(grep -E '^OPENBILL_DASHBOARD_PASSWORD=' "$ENV_FILE" | head -n1 | cut -d= -f2- || true)"
fi
FINAL_PW="${PASSWORD:-${EXISTING_PW:-$(python3 -c 'import secrets; print(secrets.token_urlsafe(16))')}}"

cat > "$ENV_FILE" <<EOF
OPENBILL_INGEST_TOKEN=${TOKEN}
OPENBILL_COLLECTOR_TOKEN=${TOKEN}
OPENBILL_DASHBOARD_PASSWORD=${FINAL_PW}
OPENBILL_NODE_NAME=VPS ($(hostname))
EOF
chmod 600 "$ENV_FILE"
chown root:root "$ENV_FILE"

# Stop old collector service if present to avoid port conflict
if systemctl list-unit-files | grep -q '^openbill-collector\.service'; then
  systemctl disable --now openbill-collector.service || true
fi

sed \
  -e "s|__USER__|${RUN_USER}|g" \
  -e "s|__INSTALL_DIR__|${INSTALL_DIR}|g" \
  -e "s|__BIND_HOST__|${BIND_HOST}|g" \
  -e "s|__PORT__|${PORT}|g" \
  "${INSTALL_DIR}/deploy/openbill-hub.service" > /etc/systemd/system/openbill-hub.service

systemctl daemon-reload
systemctl enable --now openbill-hub.service
systemctl status --no-pager openbill-hub.service || true

echo ""
echo "OpenBill Hub installed! Secrets saved in ${ENV_FILE} (chmod 600)."
echo "  OPENBILL_INGEST_TOKEN=${TOKEN}"
if [[ -z "$EXISTING_PW" ]]; then
  echo "  OPENBILL_DASHBOARD_PASSWORD=${FINAL_PW}"
fi
