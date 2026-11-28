#!/usr/bin/env bash
# =============================================================================
# CROS container entrypoint.
#
# One image, several roles. The role is the first argument.
#
# Migrations run in the `api` role ONLY. If every role ran them, several
# containers would race `alembic upgrade head` on startup and one would fail on
# the advisory lock - turning a normal deploy into a restart loop.
# =============================================================================
set -euo pipefail

ROLE="${1:-api}"
shift || true

log() { printf '{"event":"entrypoint","role":"%s","message":"%s"}\n' "$ROLE" "$1"; }

wait_for_postgres() {
    local attempts=0
    until python -c "
import sys
from sqlalchemy import create_engine, text
from cros.core.config import get_settings
try:
    engine = create_engine(get_settings().database_url, pool_pre_ping=True)
    with engine.connect() as conn:
        conn.execute(text('SELECT 1'))
except Exception:
    sys.exit(1)
" 2>/dev/null; do
        attempts=$((attempts + 1))
        if [ "$attempts" -ge 60 ]; then
            log "postgres unreachable after 60 attempts; giving up"
            exit 1
        fi
        sleep 2
    done
    log "postgres reachable"
}

case "$ROLE" in
    api)
        wait_for_postgres
        log "running migrations"
        alembic upgrade head
        log "starting api"
        exec uvicorn cros.api.app:app --host 0.0.0.0 --port 8000 --no-access-log "$@"
        ;;

    worker)
        wait_for_postgres
        # Fetch the transcription weights now, in the background and with no
        # time limit. Left to the first transcription, the download ran inside
        # a task with a 30-minute limit: measured 2026-10-22, 515 MB of
        # "medium" in 30 minutes on this line, then the task was killed and the
        # asset never transcribed. The download resumes where it stopped, and
        # does nothing once the weights are in the whisper-models volume.
        # Not for the worker that only serves makers' PCs (cros.remote): their
        # transcription runs on the PC, and this one has no weights volume.
        if [ "${CROS_WORKER_QUEUES:-}" != "cros.remote" ]; then
            (python -c "import os; from faster_whisper import download_model; download_model(os.environ.get('CROS_WHISPER_MODEL') or 'medium')" >/dev/null 2>&1 \
                && log "transcription weights ready" \
                || log "transcription weights not fetched; the first transcription will try") &
        fi
        log "starting celery worker"
        exec celery -A cros.infrastructure.workers.celery_app:celery_app worker \
            --loglevel=INFO \
            --concurrency="${CROS_WORKER_CONCURRENCY:-2}" \
            --queues="${CROS_WORKER_QUEUES:-cros.default,cros.critical,cros.media}" \
            "$@"
        ;;

    beat)
        wait_for_postgres
        log "starting celery beat"
        # The schedule file lives on a volume rather than in the container's
        # own filesystem, and that is what makes a daily timer work on a
        # machine that is not always on.
        #
        # PersistentScheduler writes down when each entry last ran. Having
        # written it down, it fires a 24-hour job the moment the stack comes
        # back from a night switched off - the run was due, so it is owed.
        # Having forgotten, it starts the 24 hours again from boot, which on a
        # laptop rebuilt most days is a daily job that never once runs.
        # Measured 2026-09-25: `scrape_sites` had fired zero times since it was
        # put on a timer on 2026-09-21.
        mkdir -p /var/lib/cros
        exec celery -A cros.infrastructure.workers.celery_app:celery_app beat \
            --schedule=/var/lib/cros/celerybeat-schedule \
            --loglevel=INFO "$@"
        ;;

    migrate)
        wait_for_postgres
        log "running migrations only"
        exec alembic upgrade head
        ;;

    shell)
        exec python "$@"
        ;;

    *)
        log "unknown role"
        echo "Usage: entrypoint.sh {api|worker|beat|migrate|shell}" >&2
        exit 64
        ;;
esac
