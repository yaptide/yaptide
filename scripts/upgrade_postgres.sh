#!/usr/bin/env bash
# Moves the database of a deployment from Postgres 16 (volume "data") to the Postgres of docker-compose.yml
# (volume "postgres"). A new major version cannot read the files of an older one, so every database, role and
# setting goes over as a pg_dumpall. The old volume is left as it is, for a rollback.
#   docker compose down                     stop the whole stack first (volumes are kept)
#   scripts/upgrade_postgres.sh             dump the old data, start the new postgresql service, restore, compare
#   docker compose up -d                    start the rest of the stack again
# Run it from the new code (this compose file), the stack stopped. To go back: docker compose down, check out the
# code from before the upgrade, docker compose up -d (it uses the old volume again).
# The dump stays in the current directory (postgres-<old major>-<date>.sql). Takes POSTGRES_USER from the compose config.
# Set OLD_POSTGRES_IMAGE for another old version (default postgres:16-alpine).
set -euo pipefail
cd "$(dirname "$0")/.."

# the user as docker compose resolves it: .env is compose syntax, not always valid shell (e.g. "KEY = value")
DB_USER=$(docker compose config | sed -n 's/^ *POSTGRES_USER: *//p' | head -n 1 | tr -d "\"'")
DB_USER=${DB_USER:-yaptide_user}
OLD_IMAGE=${OLD_POSTGRES_IMAGE:-postgres:16-alpine}
CONTAINER=${POSTGRES_CONTAINER:-yaptide_postgresql}
OLD_CONTAINER=${CONTAINER}_old
PROJECT=$(docker compose config | sed -n 's/^name: //p')
OLD_VOLUME=${PROJECT}_data
NEW_VOLUME=${PROJECT}_postgres
OLD_MAJOR=${OLD_IMAGE#*:}         # postgres:16-alpine -> 16-alpine
OLD_MAJOR=${OLD_MAJOR%%[!0-9]*}   # 16-alpine -> 16
DUMP=postgres-${OLD_MAJOR}-$(date +%Y%m%d-%H%M%S).sql

fail() {
    echo "$*" >&2
    exit 1
}

wait_ready() {
    for _ in $(seq 60); do
        # over TCP: while a new data directory is initialised, the image runs a temporary server on the socket only
        docker exec "$1" pg_isready -h 127.0.0.1 -U "$DB_USER" -q 2>/dev/null && return
        sleep 1
    done
    fail "$1 did not start, see: docker logs $1"
}

# runs a query in every database of the server and prints "database|result", to compare old and new
per_database() {
    local container=$1 query=$2 database
    for database in $(docker exec "$container" psql -U "$DB_USER" -d postgres -tAc \
        "SELECT datname FROM pg_database WHERE NOT datistemplate ORDER BY datname"); do
        echo "$database|$(docker exec "$container" psql -U "$DB_USER" -d "$database" -tAc "$query" 2>/dev/null)"
    done
}

# every table of every database with its row count
COUNT_ROWS="SELECT string_agg(format('%s=%s', c.oid::regclass,
    (xpath('/row/n/text()', query_to_xml(format('SELECT count(*) AS n FROM %s', c.oid::regclass), false, true, '')))[1]),
    ',' ORDER BY c.oid::regclass::text)
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.relkind = 'r' AND n.nspname NOT IN ('pg_catalog', 'information_schema')"

docker volume inspect "$OLD_VOLUME" >/dev/null 2>&1 || fail "no volume $OLD_VOLUME: nothing to upgrade"
if docker volume inspect "$NEW_VOLUME" >/dev/null 2>&1; then
    fail "volume $NEW_VOLUME exists already: upgraded before? Remove it (docker volume rm $NEW_VOLUME) to start over"
fi
[ -z "$(docker ps -aq -f "name=^${CONTAINER}$")" ] || fail "container $CONTAINER exists: run docker compose down first"

echo "Dumping $OLD_VOLUME with $OLD_IMAGE into $DUMP"
docker run -d --rm --name "$OLD_CONTAINER" -v "$OLD_VOLUME:/var/lib/postgresql/data" \
    -e PGDATA=/var/lib/postgresql/data/pgdata "$OLD_IMAGE" >/dev/null
trap 'docker stop "$OLD_CONTAINER" >/dev/null 2>&1 || true' EXIT
wait_ready "$OLD_CONTAINER"
docker exec "$OLD_CONTAINER" pg_dumpall -U "$DB_USER" >"$DUMP"
per_database "$OLD_CONTAINER" "$COUNT_ROWS" >"$DUMP.rows-old"
docker stop "$OLD_CONTAINER" >/dev/null

echo "Starting the new postgresql service on $NEW_VOLUME"
docker compose up -d postgresql
wait_ready "$CONTAINER"
echo "Restoring $DUMP"
# the role and the database the image creates at start exist already: those two errors are expected
docker exec -i "$CONTAINER" psql -U "$DB_USER" -d postgres -q -o /dev/null <"$DUMP" 2>"$DUMP.errors" || true
grep ERROR "$DUMP.errors" | grep -v -e "role \"$DB_USER\" already exists" -e "database \".*\" already exists" \
    && fail "unexpected errors while restoring, see $DUMP.errors; the old data in $OLD_VOLUME is untouched"
per_database "$CONTAINER" "$COUNT_ROWS" >"$DUMP.rows-new"
diff "$DUMP.rows-old" "$DUMP.rows-new" >/dev/null || fail "row counts differ, compare $DUMP.rows-old and $DUMP.rows-new"
rm -f "$DUMP.errors" "$DUMP.rows-new"
mv "$DUMP.rows-old" "$DUMP.rows"
echo "Done: $(wc -l <"$DUMP.rows") databases, every table with the same rows ($DUMP.rows)."
echo "Start the stack: docker compose up -d. Once it works, the old volume can go: docker volume rm $OLD_VOLUME"
