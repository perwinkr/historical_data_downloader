#!/usr/bin/env bash
# deploy.sh - Deployment script for Dhan Historical Data Downloader on Ubuntu VPS
# Usage: ./deploy.sh

set -e

APP_DIR="/opt/dhan-downloader"
REPO_URL="https://github.com/your-username/dhan-downloader.git"
VENV_DIR="${APP_DIR}/venv"
PORT=5000

echo "=== Dhan Data Downloader Deployment ==="

# 1. Install system dependencies
echo ">>> Updating system packages..."
apt-get update && apt-get install -y --no-install-recommends \
    python3-venv \
    python3-pip \
    git \
    curl \
    && rm -rf /var/lib/apt/lists/*

# 2. Clone or copy application
if [ -d "${APP_DIR}/.git" ]; then
    echo ">>> Pulling latest code..."
    git -C "${APP_DIR}" pull
else
    echo ">>> Cloning repository..."
    git clone "${REPO_URL}" "${APP_DIR}"
fi

# 3. Create Python virtual environment
echo ">>> Creating Python virtual environment..."
python3 -m venv "${VENV_DIR}"
"${VENV_DIR}/bin/pip" install --upgrade pip setuptools wheel

# 4. Install Python dependencies
echo ">>> Installing Python dependencies..."
"${VENV_DIR}/bin/pip" install -r "${APP_DIR}/requirements.txt"

# 5. Set up .env file if not exists
if [ ! -f "${APP_DIR}/.env" ]; then
    echo ">>> Creating .env template..."
    cat > "${APP_DIR}/.env" << 'EOF'
# Dhan API Credentials
DHAN_CLIENT_ID=your_client_id_here
DHAN_CLIENT_SECRET=your_client_secret_here
DHAN_ACCESS_TOKEN=your_access_token_here
DHAN_API_BASE_URL=https://api.dhan.co

# Application Settings
DOWNLOAD_DIR=./data
PHASE_SIZE_MB=100
MAX_CONCURRENT_DOWNLOADS=2
EOF
fi

# 6. Create data directories
echo ">>> Creating data directories..."
mkdir -p "${APP_DIR}/app/data/equity" "${APP_DIR}/app/data/expiry" "${APP_DIR}/app/phases"

# 7. Set up systemd service
echo ">>> Setting up systemd service..."
cat > "/etc/systemd/system/dhan-downloader.service" << 'SVCEOF'
[Unit]
Description=Dhan Historical Data Downloader
After=network.target
Wants=network-online.target
StartLimitSec=0

[Service]
Type=simple
WorkingDirectory=${APP_DIR}/app
EnvironmentFile=${APP_DIR}/app/.env
ExecStart=${VENV_DIR}/bin/gunicorn --config gunicorn.conf.py app:app
Restart=always
RestartSec=5
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
SVCEOF

# 8. Enable and start service
echo ">>> Enabling and starting service..."
systemctl daemon-reload
systemctl enable dhan-downloader.service
systemctl start dhan-downloader.service

# 9. Check service status
echo ">>> Service status:"
systemctl status dhan-downloader.service --no-pager -l

echo ""
echo "=== Deployment Complete ==="
echo "Application running at: http://your-vps-ip:${PORT}"
echo "View logs: journalctl -u dhan-downloader -f"