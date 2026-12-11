#!/bin/bash
set -euo pipefail
if ! /usr/local/bin/roadworks -qAt -c 'SELECT 1' >/dev/null; then
    echo "ERROR: PostgreSQL cluster failed to start or health check failed" >&2
    exit 1
fi
exec "$@"
