#!/bin/bash
# BrewSignal Installation Script
# Installs BrewSignal as a systemd service on Raspberry Pi

set -e

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m' # No Color

INSTALL_DIR="/opt/brewsignal"
SERVICE_FILE="/etc/systemd/system/brewsignal.service"
REPO_URL="https://github.com/machug/brewsignal.git"
VENV_DIR="$INSTALL_DIR/.venv"
FRONTEND_DIR="$INSTALL_DIR/frontend"

echo -e "${GREEN}========================================${NC}"
echo -e "${GREEN}  BrewSignal Installation Script${NC}"
echo -e "${GREEN}========================================${NC}"

# Check if running as root
if [ "$EUID" -ne 0 ]; then
    echo -e "${RED}Please run as root (sudo ./install.sh)${NC}"
    exit 1
fi

# Check for Raspberry Pi
if ! grep -q "Raspberry Pi\|BCM" /proc/cpuinfo 2>/dev/null; then
    echo -e "${YELLOW}Warning: This doesn't appear to be a Raspberry Pi${NC}"
    read -p "Continue anyway? [y/N] " -n 1 -r
    echo
    if [[ ! $REPLY =~ ^[Yy]$ ]]; then
        exit 1
    fi
fi

echo -e "\n${GREEN}[1/9] Installing system dependencies...${NC}"
apt-get update
apt-get install -y \
    python3 \
    python3-pip \
    python3-venv \
    nodejs \
    npm \
    bluetooth \
    bluez \
    libbluetooth-dev \
    libcap2-bin \
    git

# Ensure Bluetooth is enabled
echo -e "\n${GREEN}[2/9] Configuring Bluetooth...${NC}"
systemctl enable bluetooth
systemctl start bluetooth

# Find the source tree (script is run from project root or deploy dir).
# Check it before the service is stopped, so a bad tree leaves it running.
# VERSION must be UTF-8 and not blank (same rule as backend/routers/system.py).
# Prints the reason to stderr on failure.
version_ok() {
    python3 -c '
import os, stat, sys
p = sys.argv[1]
try:
    if not stat.S_ISREG(os.stat(p).st_mode):
        sys.exit(p + ": VERSION is not a regular file")
    text = open(p, encoding="utf-8").read()
except FileNotFoundError:
    sys.exit(p + ": VERSION is missing")
except UnicodeDecodeError:
    sys.exit(p + ": VERSION is not valid UTF-8")
except OSError as e:
    sys.exit(p + ": cannot read VERSION (" + str(e) + ")")
if not text.replace("\ufeff", "").strip():
    sys.exit(p + ": VERSION is blank")
' "$1"
}

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
if [ -d "$PROJECT_DIR/backend" ]; then
    for f in pyproject.toml uv.lock deploy/brewsignal.service; do
        if [ ! -f "$PROJECT_DIR/$f" ]; then
            echo -e "${RED}Missing $PROJECT_DIR/$f; cannot install.${NC}"
            exit 1
        fi
    done
    # (the git-fetch path below gets VERSION with the code it checks out)
    if ! version_ok "$PROJECT_DIR/VERSION"; then
        echo -e "${RED}Cannot install: fix $PROJECT_DIR/VERSION first.${NC}"
        exit 1
    fi
fi

# Stop existing service if running
if systemctl is-active --quiet brewsignal; then
    echo -e "\n${YELLOW}Stopping existing BrewSignal service...${NC}"
    systemctl stop brewsignal
fi

# Create install directory
echo -e "\n${GREEN}[3/9] Setting up installation directory...${NC}"
mkdir -p "$INSTALL_DIR"
mkdir -p "$INSTALL_DIR/data"

# Copy files
if [ "$PROJECT_DIR" -ef "$INSTALL_DIR" ] && [ -d "$PROJECT_DIR/backend" ]; then
    echo "Installing in place from $INSTALL_DIR..."
elif [ -d "$PROJECT_DIR/backend" ]; then
    echo "Installing from local project..."
    cp -r "$PROJECT_DIR/backend" "$INSTALL_DIR/"
    cp -r "$PROJECT_DIR/frontend" "$INSTALL_DIR/" 2>/dev/null || true
    cp "$PROJECT_DIR/pyproject.toml" "$PROJECT_DIR/uv.lock" "$PROJECT_DIR/VERSION" "$INSTALL_DIR/"
    chmod 0644 "$INSTALL_DIR/VERSION"  # the service runs as pi; root skips mode checks
else
    echo "Fetching from repository..."
    # Check out in place, never delete the folder: data/ (gitignored) holds
    # the database. Safe to re-run after a failed fetch.
    # safe.directory: root runs git in a folder the pi user owns.
    G=(git -c safe.directory="$INSTALL_DIR" -C "$INSTALL_DIR")
    "${G[@]}" init -q
    "${G[@]}" remote set-url origin "$REPO_URL" 2>/dev/null \
        || "${G[@]}" remote add origin "$REPO_URL"
    "${G[@]}" remote set-branches origin '*'
    "${G[@]}" fetch -q origin +master:refs/remotes/origin/master
    "${G[@]}" checkout -q -f -B master origin/master
fi

# Set up Python virtual environment
echo -e "\n${GREEN}[4/9] Setting up Python environment...${NC}"
cd "$INSTALL_DIR"

if [ ! -d "$VENV_DIR" ]; then
    python3 -m venv "$VENV_DIR"
fi

source "$VENV_DIR/bin/activate"

# Install dependencies
pip install --upgrade pip
pip install 'uv==0.9.0'
# Install exactly what uv.lock pins (deploy/deploy.sh also uses
# uv sync --locked). Sync into the existing venv's system Python, so the
# service user can read it.
uv sync --locked --no-dev --no-managed-python --python "$VENV_DIR/bin/python"

deactivate

# Build frontend assets
echo -e "\n${GREEN}[5/9] Building frontend assets...${NC}"
if [ -d "$FRONTEND_DIR" ]; then
    if ! command -v npm >/dev/null 2>&1; then
        echo -e "${YELLOW}npm is not installed; skipping frontend build. Make sure backend/static has prebuilt assets.${NC}"
    else
        cd "$FRONTEND_DIR"
        rm -rf node_modules
        npm ci
        npm run build:pi
        cd "$INSTALL_DIR"
    fi
else
    echo "Frontend source not found; assuming prebuilt assets exist in backend/static."
fi

# Set capabilities for BLE scanning
echo -e "\n${GREEN}[6/9] Setting Bluetooth capabilities...${NC}"
setcap 'cap_net_raw,cap_net_admin+eip' "$VENV_DIR/bin/python3" || true

# Set ownership
echo -e "\n${GREEN}[7/9] Setting permissions...${NC}"
chown -R pi:pi "$INSTALL_DIR"
chmod 755 "$INSTALL_DIR"
chmod 700 "$INSTALL_DIR/data"

# Install systemd service
echo -e "\n${GREEN}[8/9] Installing systemd service...${NC}"
# Use the unit from the source that was installed.
if [ -d "$PROJECT_DIR/backend" ]; then
    cp "$SCRIPT_DIR/brewsignal.service" "$SERVICE_FILE"
else
    cp "$INSTALL_DIR/deploy/brewsignal.service" "$SERVICE_FILE"
fi
systemctl daemon-reload
systemctl enable brewsignal
systemctl start brewsignal

# Add cron job for service health monitoring
echo -e "\n${GREEN}[9/9] Setting up service health monitoring...${NC}"
# Check every 5 minutes if service is running, restart if stopped
CRON_JOB="*/5 * * * * systemctl is-active --quiet brewsignal || sudo systemctl start brewsignal"
(sudo -u pi crontab -l 2>/dev/null | grep -v "brewsignal" || true; echo "$CRON_JOB") | sudo -u pi crontab -
echo "Added cron job to check service health every 5 minutes"

# Verify service started
sleep 3
if systemctl is-active --quiet brewsignal; then
    echo -e "\n${GREEN}========================================${NC}"
    echo -e "${GREEN}  Installation Complete!${NC}"
    echo -e "${GREEN}========================================${NC}"
    echo ""
    echo -e "BrewSignal is now running at: ${GREEN}http://$(hostname -I | awk '{print $1}')${NC}"
    echo ""
    echo "Useful commands:"
    echo "  - View logs:    journalctl -u brewsignal -f"
    echo "  - Restart:      sudo systemctl restart brewsignal"
    echo "  - Stop:         sudo systemctl stop brewsignal"
    echo "  - Status:       sudo systemctl status brewsignal"
else
    echo -e "\n${RED}Service failed to start. Check logs:${NC}"
    echo "  journalctl -u brewsignal -n 50"
    exit 1
fi
