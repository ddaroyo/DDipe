#!/usr/bin/env bash
# DDipe WebApp Starter
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"

echo "Starting DDipe Server & Public Tunnel..."
systemctl --user daemon-reload
systemctl --user enable --now ddipe-server
systemctl --user enable --now ddipe-tunnel

LAN_IP=$(ip -4 addr show | grep -oP '(?<=inet\s)192\.168\.\d+\.\d+' | head -n 1)
TS_IP=$(ip -4 addr show tailscale0 2>/dev/null | grep -oP '(?<=inet\s)\d+\.\d+\.\d+\.\d+' | head -n 1)
CLOUDFLARE_URL=$(grep -oE "https://[a-zA-Z0-9-]+\.trycloudflare\.com" "$DIR/tunnel.log" 2>/dev/null | tail -n 1)

if [ -n "$CLOUDFLARE_URL" ]; then
    echo "$CLOUDFLARE_URL" > "$DIR/current_url.txt"
fi

echo "=========================================================="
echo "  [DDipe WebApp Running - NewPipe v0.29.3 Engine]"
echo "  Local PC:            http://localhost:8088"
if [ -n "$LAN_IP" ]; then
echo "  Wi-Fi (iPad1 / iOS): http://${LAN_IP}:8088"
fi
if [ -n "$TS_IP" ]; then
echo "  Tailscale Remote:    http://${TS_IP}:8088"
fi
if [ -n "$CLOUDFLARE_URL" ]; then
echo "  Public HTTPS URL:    $CLOUDFLARE_URL"
fi
echo "=========================================================="
