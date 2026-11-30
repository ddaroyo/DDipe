#!/usr/bin/env bash
# DDipe -> QNAP NAS (192.168.0.23) 원클릭 동기화, Docker 실행 및 외부 HTTPS(Tailscale Funnel) 설정 스크립트
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
NAS_USER="${1:-bilief}"
NAS_HOST="${2:-192.168.0.23}"
ZIP_PATH="/tmp/ddipe-webapp-nas.zip"

echo "=== [1/3] 배포 패키지 최신화 ==="
rm -f "$ZIP_PATH"
(cd "$(dirname "$APP_DIR")" && zip -rq "$ZIP_PATH" "$(basename "$APP_DIR")" -x "*/data/*" "*/.git/*" "*/__pycache__/*" "*/tunnel.log")

echo "=== [2/3] QNAP NAS (${NAS_USER}@${NAS_HOST}:/share/Container/ddipe-webapp) 동기화 ==="
ssh "${NAS_USER}@${NAS_HOST}" "mkdir -p /share/Container/ddipe-webapp/data"
if command -v rsync >/dev/null 2>&1 && ssh "${NAS_USER}@${NAS_HOST}" "command -v rsync >/dev/null 2>&1"; then
    rsync -avz --exclude '.git' --exclude '__pycache__' --exclude 'data' --exclude 'tunnel.log' "$APP_DIR/" "${NAS_USER}@${NAS_HOST}:/share/Container/ddipe-webapp/"
else
    scp "$ZIP_PATH" "${NAS_USER}@${NAS_HOST}:/share/Container/ddipe-webapp-nas.zip"
    ssh "${NAS_USER}@${NAS_HOST}" '
        cd /share/Container
        rm -rf ddipe-webapp-tmp && mkdir -p ddipe-webapp-tmp
        unzip -q -o ddipe-webapp-nas.zip -d ddipe-webapp-tmp
        cp -rf ddipe-webapp-tmp/*/* ddipe-webapp/
        rm -rf ddipe-webapp-tmp
    '
fi
rm -f "$ZIP_PATH"

echo "=== [3/3] QNAP NAS Docker 컨테이너(포트 8088) 및 외부 HTTPS(/ddipe) 활성화 ==="
ssh "${NAS_USER}@${NAS_HOST}" '
    set -e
    export PATH="/share/CACHEDEV1_DATA/.qpkg/Tailscale:/share/CACHEDEV1_DATA/.qpkg/container-station/bin:/usr/local/bin:$PATH"
    export DOCKER_CONFIG="/tmp/.docker_ddipe"
    mkdir -p "$DOCKER_CONFIG" /share/Container/ddipe-webapp/data
    docker rm -f ddipe-webapp >/dev/null 2>&1 || true
    docker run -d \
        --name ddipe-webapp \
        --restart unless-stopped \
        -p 8088:8088 \
        -e PORT=8088 \
        -w /app \
        -v /share/Container/ddipe-webapp:/app \
        python:3.12-alpine \
        python -u server.py
    if [ -S /tmp/tailscale/tailscaled.sock ]; then
        tailscale --socket=/tmp/tailscale/tailscaled.sock serve https:443 /ddipe http://127.0.0.1:8088
        tailscale --socket=/tmp/tailscale/tailscaled.sock serve https:443 /DDipe http://127.0.0.1:8088
        tailscale --socket=/tmp/tailscale/tailscaled.sock funnel 443 on
    fi
    for _ in 1 2 3 4 5 6 7 8 9 10; do
        if wget -qO- http://127.0.0.1:8088/api/health >/dev/null 2>&1 || curl -sf http://127.0.0.1:8088/api/health >/dev/null 2>&1; then
            break
        fi
        sleep 1
    done
    echo "✅ QNAP NAS DDipe 배포 및 외부 HTTPS(/ddipe) 활성화 완료!"
'

echo ""
echo "=========================================================="
echo "  QNAP NAS DDipe 접속 주소 (순수 QNAP 단독):"
echo "  - 외부 접속 (HTTPS):     https://ddaroqnap.taila3e79a.ts.net/ddipe/"
echo "  - Tailscale 사설망:      http://100.113.126.77:8088"
echo "  - 내부망 (iPad 1세대 등): http://${NAS_HOST}:8088"
echo "=========================================================="
