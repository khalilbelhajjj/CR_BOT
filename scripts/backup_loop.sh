#!/bin/sh
# =============================================================================
# Backup scheduler for the `backup` compose service.
#
# A plain loop rather than cron: cron in a container needs a running daemon, a
# separate log path and its own environment, and swallows failures silently.
# A loop that logs to stdout is visible in `docker compose logs`.
#
# The first backup runs immediately on start, so a fresh stack is never left
# unprotected for a full interval.
# =============================================================================
set -eu

INTERVAL="${BACKUP_INTERVAL_SECONDS:-86400}"

echo "{\"event\":\"backup_loop.start\",\"interval_seconds\":${INTERVAL}}"

while true; do
    if /bin/sh /scripts/backup.sh; then
        echo "{\"event\":\"backup_loop.cycle_ok\"}"
    else
        echo "{\"event\":\"backup_loop.cycle_failed\"}" >&2
    fi
    sleep "${INTERVAL}"
done
