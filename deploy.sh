#!/usr/bin/env bash
# deploy.sh - Deployment script for Dhan Historical Data Downloader on Ubuntu VPS
#
# The application files are copied to the VPS first (for example with scp):
#   scp -r ./dhan-downloader root@YOUR_VPS:/opt/
# Then run:
#   bash /opt/dhan-downloader/deploy.sh
#
# This script only touches /opt/dhan-downloader, its own systemd unit and a
# single ufw rule for port 5000. Other applications on the VPS are untouched.

set -euo pipefail

APP_DIR="/opt/dhan-downloader"
VENV_DIR="${APP_DIR}/venv"
SERVICE="dhan-downloader.service"
PORT=5000

echo "=== Dhan Data Downloader Deployment ==="

command -v systemctl >/dev/null 2>&1 || { echo "ERROR: systemd not available" >&2; exit 1; }

# 1. System dependencies - install only if missing, so existing apps are not disturbed
echo ">>> Checking system dependencies..."
NEED_INSTALL=0
for t in python3 git curl; do
    command -v "$t" >/dev/null 2>&1 || NEED_INSTALL=1
done
python3 -m venv --help >/dev/null 2>&1 || NEED_INSTALL=1
if [ "$NEED_INSTALL" -eq 1 ]; then
    echo ">>> Installing missing system packages..."
    apt-get update
    apt-get install -y --no-install-recommends \
        python3-venv python3-pip git curl
    rm -rf /var/lib/apt/lists/*
fi

# 2. Verify application files are present
if [ ! -f "${APP_DIR}/app/app.py" ] || [ ! -f "${APP_DIR}/app/requirements.txt" ]; then
    echo "ERROR: application files not found in ${APP_DIR}/app" >&2
    exit 1
fi

# 3. Credentials: python-dotenv reads .env from the working directory
#    (no EnvironmentFile needed - systemd cannot parse inline '#' comments).
if [ ! -f "${APP_DIR}/app/.env" ]; then
    echo "ERROR: ${APP_DIR}/app/.env is missing - copy your local app/.env first" >&2
    exit 1
fi
chmod 600 "${APP_DIR}/app/.env"

# 4. Python virtual environment and dependencies
echo ">>> Setting up Python virtual environment..."
if [ ! -x "${VENV_DIR}/bin/pip" ]; then
    python3 -m venv "${VENV_DIR}"
fi
"${VENV_DIR}/bin/pip" install --upgrade pip setuptools wheel
"${VENV_DIR}/bin/pip" install -r "${APP_DIR}/app/requirements.txt"

# 5. Data directories (DOWNLOAD_DIR=./data relative to WorkingDirectory)
echo ">>> Creating data directories..."
mkdir -p "${APP_DIR}/app/data/equity" \
         "${APP_DIR}/app/data/expiry" \
         "${APP_DIR}/app/data/phases"

# 6. systemd service (dedicated name, does not touch other services)
echo ">>> Installing systemd service..."
cat > "/etc/systemd/system/${SERVICE}" <<EOF
[Unit]
Description=Dhan Historical Data Downloader
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=${APP_DIR}/app
ExecStart=${VENV_DIR}/bin/gunicorn --config gunicorn.conf.py app:app
Restart=always
RestartSec=5
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable "${SERVICE}"
systemctl restart "${SERVICE}"

# 7. Firewall - additive rule only, existing ufw rules are unchanged
if command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -q "Status: active"; then
    echo ">>> Allowing TCP port ${PORT} through ufw..."
    ufw allow "${PORT}/tcp" comment 'Dhan data downloader' >/dev/null 2>&1 || true
fi

# 8. Verify
echo ">>> Waiting for service to start..."
sleep 3
if systemctl is-active --quiet "${SERVICE}"; then
    echo ">>> Service is active."
else
    echo "ERROR: service failed to start. Logs:" >&2
    journalctl -u "${SERVICE}" -n 30 --no-pager >&2
    exit 1
fi

echo ""
echo "=== Deployment Complete ==="
echo "Application: http://YOUR_VPS_IP:${PORT}"
echo "Status API : http://YOUR_VPS_IP:${PORT}/api/status"
echo "Logs       : journalctl -u ${SERVICE} -f"
