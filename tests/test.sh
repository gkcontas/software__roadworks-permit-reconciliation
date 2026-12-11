#!/bin/bash
set -euo pipefail
here=$(dirname "$(readlink -f "$0")")
mkdir -p /logs/verifier
echo 0 > /logs/verifier/reward.txt
echo '{"reward": 0.0, "resolved": 0}' > /logs/verifier/reward.json
chmod -R go-rwx "$here"
if [ -f "$here/street-manager-fixtures.tar.gz" ]; then
    tar -xzf "$here/street-manager-fixtures.tar.gz" -C "$here"
fi
export PATH="/usr/lib/postgresql/16/bin:$PATH"
export PGHOST
PGHOST=$(mktemp -d /tmp/roadworks.XXXXXXXX)
chown postgres:postgres "$PGHOST"
cluster="$PGHOST/data"
cd /tmp
runuser -u postgres -- /usr/lib/postgresql/16/bin/initdb -D "$cluster" -A trust --no-locale -E UTF8 >/dev/null
runuser -u postgres -- /usr/lib/postgresql/16/bin/pg_ctl -D "$cluster" -l "$PGHOST/server.log" \
  -o "-F -h '' -k $PGHOST -c timezone=UTC -c jit=off" -w start
trap 'runuser -u postgres -- /usr/lib/postgresql/16/bin/pg_ctl -D "$cluster" -m immediate -w stop' EXIT
createdb -U postgres restored_template
psql -X -U postgres -d restored_template -v ON_ERROR_STOP=1 -f "$here/schema.sql" >/dev/null
set +e

python3 -I -m pytest "$here/test_outputs.py" -rA -p no:cacheprovider

if [ $? -eq 0 ]; then
  echo 1 > /logs/verifier/reward.txt
  echo '{"reward": 1.0, "resolved": 1}' > /logs/verifier/reward.json
else
  echo 0 > /logs/verifier/reward.txt
  echo '{"reward": 0.0, "resolved": 0}' > /logs/verifier/reward.json
fi
