#!/bin/sh
# =============================================================================
# Backup/restore round-trip verification (SPEC 32, SPEC 43).
#
# A backup that has never been restored is a hypothesis, not a backup. This
# script is the experiment, and it is meant to run in CI:
#
#   1. dump the live database
#   2. restore it into a scratch database
#   3. assert the table count and that the audit log survived
#   4. drop the scratch database
#
# Run inside the postgres container, where pg_dump matches the server version:
#   docker compose exec backup /bin/sh /scripts/test_restore.sh
# =============================================================================
set -eu

SCRATCH_DB="cros_restore_check_$(date -u +%s)"
TMP_DUMP="/tmp/${SCRATCH_DB}.dump"
EXPECTED_TABLES="${EXPECTED_TABLES:-20}"

cleanup() {
    rm -f "${TMP_DUMP}"
    psql --dbname=postgres -c "DROP DATABASE IF EXISTS \"${SCRATCH_DB}\";" >/dev/null 2>&1 || true
}
trap cleanup EXIT

echo "{\"event\":\"restore_test.start\",\"scratch_db\":\"${SCRATCH_DB}\"}"

# 1. dump
pg_dump --format=custom --compress=6 --no-owner --no-privileges --file="${TMP_DUMP}"
echo "{\"event\":\"restore_test.dumped\",\"bytes\":$(wc -c < "${TMP_DUMP}")}"

# 2. restore
psql --dbname=postgres -v ON_ERROR_STOP=1 -c "CREATE DATABASE \"${SCRATCH_DB}\";"
pg_restore --dbname="${SCRATCH_DB}" --no-owner --no-privileges --exit-on-error "${TMP_DUMP}"

# 3. verify
tables="$(psql --dbname="${SCRATCH_DB}" -tAc \
    "SELECT count(*) FROM information_schema.tables WHERE table_schema='public';")"

if [ "${tables}" -lt "${EXPECTED_TABLES}" ]; then
    echo "{\"event\":\"restore_test.failed\",\"reason\":\"table count too low\",\"found\":${tables},\"expected_min\":${EXPECTED_TABLES}}" >&2
    exit 1
fi

# The append-only trigger must survive the round trip. Without it the restored
# database would accept UPDATEs on events - a restored system that has quietly
# lost its audit guarantees is worse than one that failed loudly.
trigger="$(psql --dbname="${SCRATCH_DB}" -tAc \
    "SELECT count(*) FROM pg_trigger WHERE tgname = 'trg_events_append_only';")"

if [ "${trigger}" -lt 1 ]; then
    echo "{\"event\":\"restore_test.failed\",\"reason\":\"append-only trigger missing after restore\"}" >&2
    exit 1
fi

echo "{\"event\":\"restore_test.passed\",\"tables\":${tables},\"append_only_trigger\":true}"
