#!/usr/bin/env bash
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET="${SERVICEHUB_DIR:-$DIR/../../ServiceHub}/start-dev.sh"
if [ ! -x "$TARGET" ]; then
    echo "[GREŠKA] ServiceHub nije pronađen na: $TARGET" >&2
    echo "Postavite SERVICEHUB_DIR na putanju do Gruya13/ServiceHub repozitorijuma." >&2
    exit 1
fi
exec "$TARGET" "$@"
