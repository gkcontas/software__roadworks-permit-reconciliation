#!/bin/bash
set -euo pipefail
cp "$(dirname "$0")/migrate.sql" /app/migrate.sql
chmod 644 /app/migrate.sql
roadworks -1 -f /app/migrate.sql
roadworks -c "COPY (SELECT * FROM dispatch.handover('2025-01-24T12:00:00Z')) TO STDOUT WITH CSV HEADER" > /app/output/reconciliation.csv
