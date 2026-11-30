#!/usr/bin/env bash
# DDipe Stopper (QNAP NAS 컨테이너 중지)
NAS_USER="${1:-bilief}"
NAS_HOST="${2:-192.168.0.23}"
ssh "${NAS_USER}@${NAS_HOST}" '
    export PATH="/share/CACHEDEV1_DATA/.qpkg/container-station/bin:/usr/local/bin:$PATH"
    export DOCKER_CONFIG="/tmp/.docker_ddipe"
    docker stop ddipe-webapp 2>/dev/null || true
'
echo "QNAP DDipe stopped."
