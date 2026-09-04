#!/bin/sh
# =============================================================================
# Backup scheduler for the `backup-media` compose service.
#
# The same shape as `backup_loop.sh` beside it, and separate for the same
# reason the services are separate: one needs `pg_dump` and the other needs
# `mc`, and no image carries both. Two loops that look alike is the cost of not
# building an image whose only purpose is to hold two binaries.
#
# The first mirror runs immediately on start, so a fresh stack is never left
# with its media unprotected for a full interval - and on a fresh stack that
# first run is also the cheapest one it will ever do.
# =============================================================================
set -eu

INTERVAL="${BACKUP_INTERVAL_SECONDS:-86400}"

echo "{\"event\":\"backup_media_loop.start\",\"interval_seconds\":${INTERVAL}}"

while true; do
    if /bin/sh /scripts/backup_media.sh; then
        echo "{\"event\":\"backup_media_loop.cycle_ok\"}"
    else
        # Logged and survived, like the database loop. A mirror that failed
        # once - MinIO restarting, the external drive unplugged - is retried on
        # the next tick, and a container that exited would need a human to
        # notice it had.
        echo "{\"event\":\"backup_media_loop.cycle_failed\"}" >&2
    fi
    sleep "${INTERVAL}"
done
