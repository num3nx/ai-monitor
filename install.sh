#!/bin/bash
# install.sh - install ai-monitor as a systemd service (run as root).
#   sudo bash install.sh            # dashboard + Ollama proxy (Ollama moves to 127.0.0.1:11435)
#   sudo bash install.sh --no-proxy # dashboard only, Ollama stays on 11434, no per-request stats
set -euo pipefail

[ "$(id -u)" -eq 0 ] || { echo "Run as root: sudo bash install.sh"; exit 1; }

USE_PROXY=1
[ "${1:-}" = "--no-proxy" ] && USE_PROXY=0

SRC="$(cd "$(dirname "$0")" && pwd)"
DEST=/opt/ai-monitor
ENVF=/etc/ai-monitor.env
UNIT=/etc/systemd/system/ai-monitor.service
OLLAMA_DROPIN_DIR=/etc/systemd/system/ollama.service.d
OLLAMA_DROPIN="$OLLAMA_DROPIN_DIR/zz-ai-monitor.conf"

echo "==> Copying files to $DEST"
mkdir -p "$DEST/static"
install -m 0644 "$SRC/monitor.py" "$DEST/monitor.py"
install -m 0644 "$SRC/requirements.txt" "$DEST/requirements.txt"
install -m 0644 "$SRC/static/index.html" "$DEST/static/index.html"

echo "==> Creating Python virtual environment"
python3 -m venv "$DEST/venv"
"$DEST/venv/bin/pip" install --quiet --no-cache-dir --upgrade pip
"$DEST/venv/bin/pip" install --quiet --no-cache-dir -r "$DEST/requirements.txt"
du -sh "$DEST" | awk '{print "    installed size: "$1}'

echo "==> Writing settings to $ENVF"
if [ ! -f "$ENVF" ]; then
cat > "$ENVF" <<EOF
# ai-monitor settings - restart after editing: systemctl restart ai-monitor
AIMON_PROXY=$USE_PROXY
AIMON_UPSTREAM=http://127.0.0.1:11435
AIMON_PROXY_HOST=127.0.0.1
AIMON_PROXY_PORT=11434
AIMON_DASH_HOST=127.0.0.1
AIMON_DASH_PORT=8090
AIMON_HISTORY_SECONDS=900
# label requests by source IP (comma separated ip=Name)
AIMON_CLIENTS=192.168.1.120=Home Assistant
EOF
else
  sed -i "s/^AIMON_PROXY=.*/AIMON_PROXY=$USE_PROXY/" "$ENVF"
  echo "    kept existing settings (AIMON_PROXY=$USE_PROXY)"
fi
if [ "$USE_PROXY" -eq 0 ]; then
  sed -i "s#^AIMON_UPSTREAM=.*#AIMON_UPSTREAM=http://127.0.0.1:11434#" "$ENVF"
fi

echo "==> Writing systemd unit $UNIT"
cat > "$UNIT" <<EOF
[Unit]
Description=Local AI monitor dashboard and Ollama metrics proxy
After=network-online.target ollama.service
Wants=ollama.service

[Service]
EnvironmentFile=$ENVF
ExecStart=$DEST/venv/bin/python $DEST/monitor.py
Restart=always
RestartSec=2
Nice=5

[Install]
WantedBy=multi-user.target
EOF

if [ "$USE_PROXY" -eq 1 ]; then
  echo "==> Moving Ollama to 127.0.0.1:11435 ($OLLAMA_DROPIN)"
  mkdir -p "$OLLAMA_DROPIN_DIR"
  cat > "$OLLAMA_DROPIN" <<EOF
# Added by ai-monitor: Ollama listens on 11435, ai-monitor proxies 11434 -> 11435.
# Remove this file (or run uninstall.sh) to restore the default port.
[Service]
Environment="OLLAMA_HOST=127.0.0.1:11435"
EOF
else
  rm -f "$OLLAMA_DROPIN"
fi

systemctl daemon-reload
echo "==> Restarting Ollama"
systemctl restart ollama
sleep 2
echo "==> Starting ai-monitor"
systemctl enable --now ai-monitor
systemctl restart ai-monitor
sleep 3

echo
echo "==> Checks"
systemctl is-active ai-monitor >/dev/null && echo "    ai-monitor service: running" || echo "    ai-monitor service: NOT running (journalctl -u ai-monitor -n 50)"
if curl -fsS http://127.0.0.1:8090/api/state >/dev/null; then echo "    dashboard: OK  -> http://127.0.0.1:8090"; else echo "    dashboard: not answering yet"; fi
if curl -fsS http://127.0.0.1:11434/api/version >/dev/null; then echo "    Ollama via port 11434: OK"; else echo "    Ollama via port 11434: NOT answering"; fi
ss -ltnp | grep -E ':(11434|11435|8090) ' | sed 's/^/    /' || true
echo
echo "Open http://127.0.0.1:8090 in your browser and bookmark it."
