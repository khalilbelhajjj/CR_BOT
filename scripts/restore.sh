#!/bin/sh
# =============================================================================
# Restore a CROS backup (SPEC 32).
#
#   ./scripts/restore.sh /backups/daily/cros-20260809T030000Z.dump [target_db]
#
# Restores into a NEW database by default, never over the live one. Overwriting
# production from a dump should be a deliberate, separate act - not the default
# behaviour of the script you reach for in an emergency.
# =============================================================================
set -eu

DUMP_FILE="${1:-}"
TARGET_DB="${2:-cros_restored}"

if [ -z "${DUMP_FILE}" ]; then
    echo "Usage: restore.sh <dump-file> [target-database]" >&2
    exit 64
fi

if [ ! -f "${DUMP_FILE}" ]; then
    echo "{\"event\":\"restore.failed\",\"reason\":\"dump not found\",\"file\":\"${DUMP_FILE}\"}" >&2
    exit 1
fi

echo "{\"event\":\"restore.start\",\"file\":\"${DUMP_FILE}\",\"target\":\"${TARGET_DB}\"}"

# Recreate the target from scratch so a partial previous restore cannot leave
# stale rows that make the result look healthier than it is.
psql --dbname=postgres -v ON_ERROR_STOP=1 -c "DROP DATABASE IF EXISTS \"${TARGET_DB}\";"
psql --dbname=postgres -v ON_ERROR_STOP=1 -c "CREATE DATABASE \"${TARGET_DB}\";"

pg_restore --dbname="${TARGET_DB}" --no-owner --no-privileges --exit-on-error "${DUMP_FILE}"

table_count="$(psql --dbname="${TARGET_DB}" -tAc \
    "SELECT count(*) FROM information_schema.tables WHERE table_schema='public';")"

echo "{\"event\":\"restore.done\",\"target\":\"${TARGET_DB}\",\"tables\":${table_count}}"

if [ "${table_count}" -lt 20 ]; then
    echo "{\"event\":\"restore.suspect\",\"reason\":\"fewer tables than the schema defines\",\"tables\":${table_count}}" >&2
    exit 1
fi
