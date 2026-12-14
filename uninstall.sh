#!/bin/bash
# uninstall.sh - remove ai-monitor and give port 11434 back to Ollama (run as root).
set -uo pipefail
[ "$(id -u)" -eq 0 ] || { echo "Run as root: sudo bash uninstall.sh"; exit 1; }

systemctl disable --now ai-monitor 2>/dev/null
rm -f /etc/systemd/system/ai-monitor.service
rm -f /etc/systemd/system/ollama.service.d/zz-ai-monitor.conf
systemctl daemon-reload
systemctl restart ollama
rm -rf /opt/ai-monitor
rm -f /etc/ai-monitor.env

sleep 2
if curl -fsS http://127.0.0.1:11434/api/version >/dev/null; then
  echo "Removed. Ollama answers on 127.0.0.1:11434 again."
else
  echo "Removed, but Ollama is not answering on 11434 yet: check 'systemctl status ollama'."
fi
