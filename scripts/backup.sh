#!/bin/sh
# =============================================================================
# One PostgreSQL backup (SPEC 32).
#
# Custom format (-Fc): compressed, and restorable table-by-table with pg_restore
# rather than all-or-nothing like a plain SQL dump.
#
# The dump is written to a temporary name and renamed only on success, so a run
# interrupted halfway can never leave a truncated file that looks like a valid
# backup.
# =============================================================================
set -eu

BACKUP_DIR="${BACKUP_DIR:-/backups}"
KEEP_DAILY="${BACKUP_KEEP_DAILY:-7}"
KEEP_WEEKLY="${BACKUP_KEEP_WEEKLY:-4}"

timestamp="$(date -u +%Y%m%dT%H%M%SZ)"
weekday="$(date -u +%u)"   # 7 = Sunday
target_dir="${BACKUP_DIR}/daily"
[ "$weekday" = "7" ] && target_dir="${BACKUP_DIR}/weekly"

mkdir -p "${BACKUP_DIR}/daily" "${BACKUP_DIR}/weekly"

tmp_file="${target_dir}/.in-progress-${timestamp}.dump"
final_file="${target_dir}/cros-${timestamp}.dump"

echo "{\"event\":\"backup.start\",\"target\":\"${final_file}\"}"

if pg_dump --format=custom --compress=6 --no-owner --no-privileges --file="${tmp_file}"; then
    mv "${tmp_file}" "${final_file}"
    size="$(wc -c < "${final_file}")"

    # A dump smaller than the header of an empty database is a failed dump that
    # exited 0.
    if [ "${size}" -lt 1024 ]; then
        echo "{\"event\":\"backup.failed\",\"reason\":\"implausibly small dump\",\"bytes\":${size}}" >&2
        rm -f "${final_file}"
        exit 1
    fi

    echo "{\"event\":\"backup.done\",\"file\":\"${final_file}\",\"bytes\":${size}}"
else
    rm -f "${tmp_file}"
    echo "{\"event\":\"backup.failed\",\"reason\":\"pg_dump returned non-zero\"}" >&2
    exit 1
fi

# --- Retention -------------------------------------------------------------
prune() {
    dir="$1"
    keep="$2"
    count=0
    # Newest first; delete everything past the keep threshold.
    ls -1t "${dir}"/cros-*.dump 2>/dev/null | while read -r file; do
        count=$((count + 1))
        if [ "${count}" -gt "${keep}" ]; then
            rm -f "${file}"
            echo "{\"event\":\"backup.pruned\",\"file\":\"${file}\"}"
        fi
    done
}

prune "${BACKUP_DIR}/daily" "${KEEP_DAILY}"
prune "${BACKUP_DIR}/weekly" "${KEEP_WEEKLY}"
