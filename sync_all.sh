#!/usr/bin/env bash
# DDipe 통합 동기화 스크립트 (순수 QNAP 배포 + GitHub 푸시)
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
NAS_USER="${1:-bilief}"
NAS_HOST="${2:-192.168.0.23}"
COMMIT_MSG="${3:-Sync DDipe (pure QNAP setup)}"

cd "$DIR"

echo "=== [1/2] QNAP NAS (${NAS_USER}@${NAS_HOST}) 배포 및 외부 HTTPS 활성화 ==="
"$DIR/deploy_qnap.sh" "$NAS_USER" "$NAS_HOST"

echo "=== [2/2] GitHub (origin/main) 커밋 및 푸시 ==="
git add .
if ! git diff --cached --quiet; then
    git commit -m "$COMMIT_MSG"
    git push origin main
else
    echo "변경된 Git 파일이 없습니다."
fi
