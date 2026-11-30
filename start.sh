#!/usr/bin/env bash
# DDipe Starter (QNAP NAS 단독 기준)
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec "$DIR/deploy_qnap.sh" "$@"
