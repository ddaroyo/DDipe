#!/usr/bin/env bash
# DDipe WebApp Starter
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"

echo "Starting DDipe Server..."
systemctl --user daemon-reload
systemctl --user enable --now ddipe-server

LAN_IP=$(ip -4 addr show | grep -oP '(?<=inet\s)192\.168\.\d+\.\d+' | head -n 1)
TS_IP=$(ip -4 addr show tailscale0 2>/dev/null | grep -oP '(?<=inet\s)\d+\.\d+\.\d+\.\d+' | head -n 1)

echo "=========================================================="
echo "  [DDipe WebApp Running - NewPipe v0.29.3 Engine]"
echo "  Local PC:            http://localhost:8088"
if [ -n "$LAN_IP" ]; then
echo "  Wi-Fi (iPad1 / iOS): http://${LAN_IP}:8088"
fi
if [ -n "$TS_IP" ]; then
echo "  Tailscale Remote:    http://${TS_IP}:8088"
fi
echo "=========================================================="
