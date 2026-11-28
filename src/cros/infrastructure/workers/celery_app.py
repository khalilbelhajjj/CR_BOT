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

from contextvars import Token
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from celery import Celery
from celery.signals import (
    setup_logging,
    task_postrun,
    task_prerun,
    worker_process_init,
)

from cros.core.config import Settings, get_settings
from cros.core.correlation import clear_context, set_correlation_id
from cros.core.logging import configure_logging, get_logger

logger = get_logger(__name__)


#: Every module under ``cros.infrastructure.workers`` that declares a Celery
#: task. Order is irrelevant; completeness is not.
TASK_MODULES: tuple[str, ...] = (
    "tasks",
    "campaign_tasks",
    "asset_tasks",
    "clip_tasks",
    "edit_tasks",
    "production_tasks",
    "discovery_tasks",
    "publish_tasks",
    "measurement_tasks",
    "pipeline",
    "sweep_tasks",
    "maker_tasks",
)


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
        # --- How long a *caller* waits to find out the queue is down --------
        #
        # Measured, not guessed: with the defaults, one ``.delay()`` from a
        # process that could not reach Redis retried the result backend twenty
        # times at one second each and returned after **64 seconds**. The call
        # site was an HTTP request taking a human decision, so the operator sat
        # in front of a spinner for a minute to be told nothing.
        #
        # The worker is not what these bound. A worker blocks on the broker by
        # design - that is what waiting for work is - which is why the connect
        # is bounded and the *read* is not: a ``socket_timeout`` on the broker
        # would cut the long poll a worker lives in.
        broker_connection_timeout=3.0,
        broker_transport_options={"socket_connect_timeout": 3.0},
        # The result backend is the one that was retrying. Its default policy
        # is twenty attempts a second apart; three is enough to survive a
        # restart and short enough that a caller learns the truth promptly.
        result_backend_transport_options={
            "socket_connect_timeout": 3.0,
            "socket_timeout": 5.0,
            "retry_policy": {
                "max_retries": 3,
                "interval_start": 0,
                "interval_step": 0.3,
                "interval_max": 1.0,
            },
        },
        # And the publish itself, for the same reason.
        task_publish_retry_policy={
            "max_retries": 2,
            "interval_start": 0,
            "interval_step": 0.3,
            "interval_max": 1.0,
        },
        # A task that outlives this is stuck, not slow.
        task_soft_time_limit=1800,
        task_time_limit=2100,
        task_default_queue="cros.default",
        # A maker's media task first (2026-11-27): it goes to the queue a
        # worker of its own consumes, so a render waiting on a friend's laptop
        # never holds a slot the rest of CROS runs in. Everything else falls
        # through to the patterns, as before.
        task_routes=(
            _route_maker_tasks,
            {
                "cros.critical.*": {"queue": "cros.critical"},
                "cros.media.*": {"queue": "cros.media"},
            },
        ),
    )
    # Lazy on purpose: ``force=True`` would import ``workers.tasks`` while this
    # module is still initialising, and tasks.py imports ``celery_app`` back.
    # Deferred discovery lets the worker finalise the app first.
    #
    # Autodiscovery looks for **one module name per call**, and a module absent
    # from this loop is simply never registered - its tasks reach the worker as
    # "received unregistered task" and are thrown away. Two of them mattered:
    # ``pipeline``, which is what every Telegram button that re-enters the
    # pipeline enqueues, and ``publish_tasks``, which is how a clip is prepared
    # for publication. Both were silently unregistered on the containerised
    # worker while every test passed, because the suite calls the functions
    # directly and never goes through the broker.
    #
    # A test walks this tuple against the modules that actually declare tasks,
    # so the next one added fails a test rather than a 3am press.
    for module in TASK_MODULES:
        app.autodiscover_tasks(["cros.infrastructure.workers"], related_name=module)

    app.conf.beat_schedule = _beat_schedule(settings)
    return app


@dataclass(frozen=True, slots=True)
class DiscoveryRun:
    """One way a brief arrives, and whether this deployment reads it.

    **One table, two callers, and that is the whole point.** Beat builds its
    schedule from these (:func:`_beat_schedule`) and the board's Refresh button
    dispatches them (``POST /board/refresh``), so a press does what the timer
    does - just now rather than in twenty-four hours. Written after the operator
    asked for the scraping to happen without being asked twice: a button with
    its own list of sources would be a second answer to "what is being watched",
    and the first of the two to go stale would be the one nobody reads.

    ``off_because`` is not a log line, it is what the board prints. "Refresh
    found nothing" and "nothing was looked at, because the mailbox is switched
    off" are different facts, and an operator who cannot tell them apart will
    press the button all afternoon.
    """

    #: Beat's own name for the entry, so the schedule and this table are
    #: greppable as one thing.
    key: str
    #: The registered Celery task name. Dispatched by name rather than by
    #: import, and asserted against the registry by a test - an unregistered
    #: name is a message the worker answers with "unregistered task" and throws
    #: away, which is this project's most expensive silence.
    task: str
    #: What is being read, in the words the board shows the operator.
    label: str
    interval_minutes: int
    enabled: bool
    #: Why it is not being read; empty when it is. Shown, not logged.
    off_because: str = ""


def discovery_runs(settings: Settings) -> tuple[DiscoveryRun, ...]:
    """Every source of briefs, said once, with this deployment's answer.

    Every entry is present whatever the settings say; ``enabled`` is what
    varies. A disabled source that vanished from this list could not be
    reported, and "the site sweep is off" is the answer to the question an
    operator is really asking when a refresh brings nothing back.
    """
    has_mailbox = bool(settings.drive_folder_id or settings.imap_host)
    return (
        DiscoveryRun(
            key="poll_briefs",
            task="cros.critical.poll_source",
            label="the brief mailbox and the Drive folder",
            interval_minutes=settings.discovery_poll_interval_minutes,
            # Gated on a source existing as well as on the switch. A timer that
            # fires into "No campaign source is configured" every ten minutes is
            # a fault report nobody reads, and saying so here is the honest way
            # to report that nothing is being watched.
            enabled=settings.discovery_poll_enabled and has_mailbox,
            off_because=(
                ""
                if settings.discovery_poll_enabled and has_mailbox
                else "CROS_DISCOVERY_POLL_ENABLED is off"
                if not settings.discovery_poll_enabled
                else "no mailbox and no Drive folder are configured"
            ),
        ),
        DiscoveryRun(
            key="poll_listings",
            task="cros.critical.poll_listings",
            label="the platforms' own listing pages",
            interval_minutes=settings.listing_discovery_interval_minutes,
            # **Gated on a switch and on a grant, and the grant is checked at
            # run time rather than here.** Whether a platform's written consent
            # is live is a row somebody edits, not a setting read at start-up,
            # so this is enabled whenever the operator turned listing discovery
            # on, and the task itself reads nothing when no consent covers
            # anything. The alternative - deciding here - would pin the answer
            # to whatever was true when the worker booted, which for a
            # permission is the wrong moment to ask.
            enabled=settings.listing_discovery_enabled,
            off_because=(
                ""
                if settings.listing_discovery_enabled
                else "CROS_LISTING_DISCOVERY_ENABLED is off"
            ),
        ),
        DiscoveryRun(
            key="scrape_sites",
            task="cros.critical.scrape_sites",
            label="the aggregator sites in the registry",
            interval_minutes=settings.site_scrape_interval_minutes,
            # The aggregator sweep, on the same terms as the entry above: on
            # when the operator turned it on, and reading nothing at run time
            # unless a live grant covers a registered site. Gated on the switch
            # alone and not on the registry, because a site declared in code
            # after the worker booted should be swept by the next tick rather
            # than at the next deploy.
            enabled=settings.site_scrape_enabled,
            off_because=("" if settings.site_scrape_enabled else "CROS_SITE_SCRAPE_ENABLED is off"),
        ),
    )


def _beat_schedule(settings: Settings) -> dict[str, dict[str, Any]]:
    """What beat fires, which is nothing unless the operator turned it on.

    The schedule is **absent** rather than present-and-disabled when the
    sweeper is off. A registered entry that fires every ten minutes to answer
    "disabled" is ten minutes of log noise an hour, and it makes "is anything
    running by itself?" a question you answer by reading code rather than by
    reading ``celery inspect scheduled``.

    Each entry is absent unless its own switch is on, so ``celery inspect
    scheduled`` answers "is anything running by itself?" without anybody having
    to read this function.
    """
    schedule: dict[str, dict[str, Any]] = {}
    if settings.sweeper_enabled:
        schedule["sweep"] = {
            "task": "cros.default.sweep",
            "schedule": timedelta(minutes=settings.sweeper_interval_minutes),
            # Nothing waits on the result, and a stale one is worse than none:
            # a tick that overruns its interval should be skipped rather than
            # queued behind the one still running.
            "options": {"expires": settings.sweeper_interval_minutes * 60},
        }
    # **On unless switched off, unlike the two beside it.** Reading a counter
    # that is already public changes nothing in the world; the other two act.
    # It is also the only entry whose absence silently costs something later:
    # expected value has refused to compute since M2 for want of observations,
    # and observations only exist if something goes and reads them.
    if settings.measurement_enabled:
        minutes = settings.measurement_interval_minutes
        schedule["collect_metrics"] = {
            "task": "cros.default.collect_metrics",
            "schedule": timedelta(minutes=minutes),
            "options": {"expires": minutes * 60},
        }

    # The three ways a brief arrives, from the one table that decides which of
    # them this deployment watches. See :func:`discovery_runs` - the board's
    # Refresh button dispatches the same table, so "what the timer does" and
    # "what the button does" cannot drift into two answers.
    for run in discovery_runs(settings):
        if not run.enabled:
            continue
        schedule[run.key] = {
            "task": run.task,
            "schedule": timedelta(minutes=run.interval_minutes),
            "options": {"expires": run.interval_minutes * 60},
        }
    return schedule


def _route_maker_tasks(
    name: str, args: Any, kwargs: Any, options: Any, task: Any = None, **_kw: Any
) -> dict[str, str] | None:
    """Celery router: a maker's media task to ``cros.remote``, anything else on."""
    from cros.infrastructure.remote.routing import route_task

    return route_task(name, args or (), kwargs or {})


celery_app = create_celery_app()

#: The binding each running task holds, by task id, until its postrun.
_maker_bindings: dict[str, Token[Any]] = {}


@task_prerun.connect
def _bind_maker_pc(
    task_id: str | None = None,
    task: object = None,
    args: Any = None,
    kwargs: Any = None,
    **_kwargs: object,
) -> None:
    """Bind the maker's PC a media task's work runs on, for that task only.

    Decided by the campaign, not by the queue the task arrived on. A lookup
    that fails binds *offline* rather than *here*: a maker's video made on
    the operator's PC because a query failed is the silent fallback this
    whole design refuses.
    """
    from cros.infrastructure.remote import routing

    name = getattr(task, "name", None)
    if not task_id or name not in routing.MEDIA_TASKS:
        return
    try:
        binding = routing.binding_for_task(name, args or (), kwargs or {})
    except Exception as exc:  # a signal handler must not raise
        logger.warning("remote.bind_failed", task=name, error=str(exc))
        binding = routing.Offline(f"Could not tell which PC makes this video: {exc}")
    if binding is not None:
        _maker_bindings[task_id] = routing.bound_agent.set(binding)


@task_postrun.connect
def _unbind_maker_pc(task_id: str | None = None, **_kwargs: object) -> None:
    from cros.infrastructure.remote import routing

    token = _maker_bindings.pop(task_id or "", None)
    if token is not None:
        routing.bound_agent.reset(token)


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
