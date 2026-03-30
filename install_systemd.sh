#!/bin/bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INSTALL_DIR="${INSTALL_DIR:-$SCRIPT_DIR}"
RUN_AS_USER="${RUN_AS_USER:-${SUDO_USER:-$USER}}"
RUN_AS_GROUP="${RUN_AS_GROUP:-$RUN_AS_USER}"
PYTHON_BIN="${PYTHON_BIN:-$INSTALL_DIR/venv/bin/python}"
ENV_FILE="${ENV_FILE:-/etc/video-transcription-pipeline.env}"
SYSTEMD_DIR="${SYSTEMD_DIR:-/etc/systemd/system}"

render_unit() {
  sed \
    -e "s|__INSTALL_DIR__|$INSTALL_DIR|g" \
    -e "s|__RUN_AS_USER__|$RUN_AS_USER|g" \
    -e "s|__RUN_AS_GROUP__|$RUN_AS_GROUP|g" \
    -e "s|__PYTHON_BIN__|$PYTHON_BIN|g" \
    -e "s|__ENV_FILE__|$ENV_FILE|g" \
    "$SCRIPT_DIR/systemd/gmail_monitor.service" | sudo tee "$SYSTEMD_DIR/gmail_monitor.service" >/dev/null
}

echo "Installing Video Transcription Pipeline systemd unit"

render_unit

if [ ! -f "$ENV_FILE" ]; then
  sudo cp "$SCRIPT_DIR/.env.example" "$ENV_FILE"
  sudo chmod 600 "$ENV_FILE"
  echo "Created $ENV_FILE from .env.example; fill in real values before starting the service."
else
  echo "Keeping existing $ENV_FILE"
fi

sudo systemctl daemon-reload
sudo systemctl enable gmail_monitor.service

echo "Installed gmail_monitor.service to $SYSTEMD_DIR"
