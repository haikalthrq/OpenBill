#!/usr/bin/env bash
set -euo pipefail

# Install OpenBill as a lightweight systemd headless collector on Linux VPS.
# Usage:
#   sudo bash deploy/install-vps.sh [--port 8787] [--host 127.0.0.1] [--user $SUDO_USER]

PORT="8787"
BIND_HOST="127.0.0.1"
RUN_USER="${SUDO_USER:-$USER}"
INSTALL_DIR="$(cd "$(dirname "$0")/.." && pwd)"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --port) PORT="$2"; shift 2 ;;
    --host) BIND_HOST="$2"; shift 2 ;;
    --user) RUN_USER="$2"; shift 2 ;;
    *) echo "Unknown flag: $1" >&2; exit 1 ;;
  esac
done

mkdir -p /etc/openbill
ENV_FILE="/etc/openbill/collector.env"
if [[ ! -f "$ENV_FILE" ]]; then
  TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
  cat > "$ENV_FILE" <<EOF
OPENBILL_COLLECTOR_TOKEN=${TOKEN}
OPENBILL_NODE_NAME=VPS ($(hostname))
EOF
  chmod 600 "$ENV_FILE"
  echo "Generated collector token in ${ENV_FILE}:"
  echo "  OPENBILL_COLLECTOR_TOKEN=${TOKEN}"
else
  echo "Keeping existing ${ENV_FILE}"
fi

sed \
  -e "s|__USER__|${RUN_USER}|g" \
  -e "s|__INSTALL_DIR__|${INSTALL_DIR}|g" \
  -e "s|__BIND_HOST__|${BIND_HOST}|g" \
  -e "s|__PORT__|${PORT}|g" \
  "${INSTALL_DIR}/deploy/openbill-collector.service" > /etc/systemd/system/openbill-collector.service

systemctl daemon-reload
systemctl enable --now openbill-collector.service
systemctl status --no-pager openbill-collector.service || true

echo ""
echo "Next step on your PC (SSH tunnel, no public ports needed):"
echo "  ssh -N -L 8788:127.0.0.1:${PORT} ${RUN_USER}@<VPS-IP>"
echo "Then add http://127.0.0.1:8788 (with token from ${ENV_FILE}) in OpenBill -> Nodes & Budget."
