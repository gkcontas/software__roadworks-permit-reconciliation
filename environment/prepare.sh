#!/bin/bash
set -euo pipefail
export PGHOST=/home/analyst/socket PGUSER=postgres PGDATABASE=roadworks
cluster=/home/analyst/register
mkdir -m 700 "$PGHOST"
initdb --no-locale -E UTF8 -U postgres -A trust -D "$cluster"
cat >> "$cluster/postgresql.conf" <<SQL
listen_addresses = ''
unix_socket_directories = '$PGHOST'
timezone = 'UTC'
jit = off
SQL
pg_ctl -D "$cluster" -l /home/analyst/server.log -w start
createdb roadworks
psql -X -v ON_ERROR_STOP=1 -f /seed/schema.sql
cat /seed/*.jsonl | psql -X -v ON_ERROR_STOP=1 -c "COPY archive.delivery(envelope) FROM STDIN WITH (FORMAT csv, QUOTE E'\\x01', DELIMITER E'\\x02')"
psql -X -v ON_ERROR_STOP=1 -f /seed/incident.sql
pg_ctl -D "$cluster" -m fast -w stop
