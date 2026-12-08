#!/bin/bash
# Reference solution (oracle).
# Harbor mounts /solution with reconcile.py next to this script at oracle time.
# The agent writes /app/reconcile.py; we run it against the data at the
# default cutoff and produce /app/output/reconciliation.csv.

set -euo pipefail

CUTOFF="${1:-2025-01-24T12:00:00Z}"
DATA_DIR="${2:-/app/environment/data}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "=== Roadworks Permit Reconciliation (oracle) ==="
echo "Data dir:  $DATA_DIR"
echo "Cutoff:    $CUTOFF"

mkdir -p /app/output

cp "$SCRIPT_DIR"/reconcile.py /app/reconcile.py
chmod +x /app/reconcile.py

python3 /app/reconcile.py "$DATA_DIR" "$CUTOFF" /app/output/reconciliation.csv

echo "=== Done ==="
