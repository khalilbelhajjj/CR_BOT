"""Celery application (SPEC 9, SPEC 15, SPEC 32).

Delivery settings and why each one is what it is:

``task_acks_late=True``
    Acknowledge after the task finishes, not when it is received. A worker
    killed mid-task returns the message to the queue instead of losing the
    work. The cost is at-least-once delivery, which is why every task must be
    idempotent (SPEC 15) - and they are, through database keys, not luck.

``task_reject_on_worker_lost=True``
    Same guarantee when the worker dies hard rather than shutting down.

``worker_prefetch_multiplier=1``
    A worker takes one message at a time. Media tasks run for minutes; a worker
    holding a prefetched backlog stalls it behind whatever it is doing.

``result_expires``
    Results are transient. Anything that matters is in Postgres - Redis is a
    broker, never a source of truth (SPEC 32).
"""

from __future__ import annotations

from celery import Celery
from celery.signals import (
    setup_logging,
    task_postrun,
    task_prerun,
    worker_process_init,
)

from cros.core.config import get_settings
from cros.core.correlation import clear_context, set_correlation_id
from cros.core.logging import configure_logging, get_logger

logger = get_logger(__name__)


def create_celery_app() -> Celery:
    settings = get_settings()
    app = Celery("cros", broker=settings.redis_url, backend=settings.redis_url)

    app.conf.update(
        task_serializer="json",
        result_serializer="json",
        accept_content=["json"],
        timezone="UTC",
        enable_utc=True,
        task_acks_late=True,
        task_reject_on_worker_lost=True,
        worker_prefetch_multiplier=1,
        task_track_started=True,
        result_expires=3600,
        broker_connection_retry_on_startup=True,
        # A task that outlives this is stuck, not slow.
        task_soft_time_limit=1800,
        task_time_limit=2100,
        task_default_queue="cros.default",
        task_routes={
            "cros.critical.*": {"queue": "cros.critical"},
            "cros.media.*": {"queue": "cros.media"},
        },
    )
    # Lazy on purpose: ``force=True`` would import ``workers.tasks`` while this
    # module is still initialising, and tasks.py imports ``celery_app`` back.
    # Deferred discovery lets the worker finalise the app first.
    app.autodiscover_tasks(["cros.infrastructure.workers"])
    # Autodiscovery looks for one module name per call, so each task module has
    # to be named. A module that is not listed here is simply never registered,
    # and its tasks fail at call time with "unregistered task" - so adding a new
    # one means adding a line here.
    app.autodiscover_tasks(["cros.infrastructure.workers"], related_name="campaign_tasks")
    return app


celery_app = create_celery_app()


@setup_logging.connect
def _configure_celery_logging(**_kwargs: object) -> None:
    """Stop Celery from installing its own handlers over the structured ones."""
    configure_logging(force=True)


@task_prerun.connect
def _bind_task_context(task_id: str | None = None, task: object = None, **_kwargs: object) -> None:
    """Give every task run a correlation id.

    Celery's task id is reused across retries of the same task, which is what
    we want: a retry stays linked to the attempt it repeats.
    """
    if task_id:
        set_correlation_id(task_id)


@task_postrun.connect
def _clear_task_context(**_kwargs: object) -> None:
    """Reset context so identifiers cannot leak into the next task on this worker."""
    clear_context()


@worker_process_init.connect
def _configure_providers(**_kwargs: object) -> None:
    """Attach the language model once per worker process.

    ``worker_process_init`` rather than module import: with the prefork pool
    each child needs its own client, and a client built in the parent would be
    shared across forked processes along with its connection pool.

    Not strict. A worker also renders clips and ingests assets, none of which
    need a model, so an unconfigured machine gets a warning and a worker that
    refuses at the gates rather than a worker that will not start.
    """
    from cros.infrastructure.providers.wiring import configure_providers_from_settings

    configure_providers_from_settings()
