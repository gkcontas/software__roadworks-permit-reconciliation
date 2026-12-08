#!/bin/bash

# Privilege separation: make verifier directory, logs, /app, and collected
# artifacts root-owned before running pytest as root against the agent CLI
# (which executed as the unprivileged "analyst" user in its own container).

set -eu

SCRIPT_DIR="$(dirname "$(readlink -f "$0")")"

chown -R root:root "$SCRIPT_DIR"
chmod -R go-rwx "$SCRIPT_DIR"

mkdir -p /logs/verifier
chown root:root /logs /logs/verifier
chmod 0755 /logs/verifier

chown root:root /app /app/output
chmod 0755 /app /app/output

[ -f /app/reconcile.py ] && chmod 0644 /app/reconcile.py && chown root:root /app/reconcile.py
[ -f /app/output/reconciliation.csv ] && chmod 0644 /app/output/reconciliation.csv && chown root:root /app/output/reconciliation.csv

set +e

python3 -I -m pytest "$SCRIPT_DIR/test_outputs.py" -rA

if [ $? -eq 0 ]; then
  echo 1 > /logs/verifier/reward.txt
  echo '{"reward": 1.0, "resolved": 1}' > /logs/verifier/reward.json
else
  echo 0 > /logs/verifier/reward.txt
  echo '{"reward": 0.0, "resolved": 0}' > /logs/verifier/reward.json
fi
