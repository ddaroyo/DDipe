#!/usr/bin/env bash
# DDipe -> QNAP NAS (192.168.0.23) 원클릭 저장 및 컨테이너 실행 스크립트
set -euo pipefail

NAS_USER="${1:-bilief}"
NAS_HOST="${2:-192.168.0.23}"
ZIP_PATH="/home/dubun/ddipe-webapp-nas.zip"

if [ ! -f "$ZIP_PATH" ]; then
    echo "패키지 생성 중..."
    cd /home/dubun
    zip -rq "$ZIP_PATH" ddipe-webapp -x "ddipe-webapp/data/*" "ddipe-webapp/.git/*" "ddipe-webapp/tunnel.log"
fi

echo "=== [1/2] QNAP NAS (${NAS_USER}@${NAS_HOST}:/share/Container/) 로 DDipe 업로드 ==="
scp "$ZIP_PATH" "${NAS_USER}@${NAS_HOST}:/share/Container/ddipe-webapp-nas.zip"

echo ""
echo "=== [2/2] QNAP NAS 압축 해제 및 Docker 컨테이너(포트 8088) 기동 ==="
ssh "${NAS_USER}@${NAS_HOST}" '
    set -e
    export PATH="/share/CACHEDEV1_DATA/.qpkg/container-station/bin:/usr/local/bin:$PATH"
    cd /share/Container
    rm -rf ddipe-webapp-tmp
    mkdir -p ddipe-webapp-tmp
    unzip -q -o ddipe-webapp-nas.zip -d ddipe-webapp-tmp
    mkdir -p ddipe-webapp/data
    cp -rf ddipe-webapp-tmp/ddipe-webapp/* ddipe-webapp/
    rm -rf ddipe-webapp-tmp
    cd /share/Container/ddipe-webapp
    if docker compose version >/dev/null 2>&1; then
        docker compose up -d --build
    elif command -v docker-compose >/dev/null 2>&1; then
        docker-compose up -d --build
    else
        docker rm -f ddipe-webapp >/dev/null 2>&1 || true
        docker build -t ddipe-webapp .
        docker run -d --name ddipe-webapp --restart unless-stopped -p 8088:8088 -v /share/Container/ddipe-webapp/data:/app/data ddipe-webapp
    fi
    echo "✅ QNAP NAS 배포 및 실행 완료!"
'

echo ""
echo "=========================================================="
echo "  QNAP NAS DDipe 접속 주소:"
echo "  - 내부망 (iPad 1세대 등): http://${NAS_HOST}:8088"
echo "  - Tailscale NAS 접속:    http://100.113.126.77:8088"
echo "=========================================================="
