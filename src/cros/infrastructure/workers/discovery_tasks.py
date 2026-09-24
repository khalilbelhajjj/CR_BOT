"""Polling a campaign source (SPEC 16.1).

One step: read what a source has, and persist each campaign exactly once.
Everything after that is the campaign pipeline, which does not care where a
brief came from.

**Nothing here decides whether a brief is trustworthy.** The source says so -
for email, from the envelope and the mailbox host's own stamp - and this carries
the verdict onto the row. Re-deciding it here would mean deciding it twice, and
the second decision would be the one made without the message in hand.

**Two entry points, and the difference is where the source comes from.**
``poll_source`` polls whatever was configured at start-up: the operator's
mailbox *and* their Drive folder, both settings that do not change while the
process runs.

**Several sources, not one.** The registry held exactly one until 2026-09-07,
and configuring both meant the Drive folder silently won: an operator who had
pointed CROS at a mailbox *and* a folder was having one of them read. The log
line said so at INFO once at start-up, which is not where anybody looks when
asking why a brief never arrived. Each configured source is now polled in turn,
and one that fails does not stop the others - the same rule this module already
applied to one malformed brief not blocking the mailbox behind it.

``poll_listings`` builds its source from the database on every run, because
what it may read is a written consent somebody records and can withdraw
between sweeps - and a source pinned at start-up would go on reading a platform
for as long as the worker lived after that.

**A quarantined campaign is ingested, not withheld.** It walks the same
pipeline, and it reaches the ethical gate and the human exactly as any other
campaign does, carrying a note saying nobody has verified who sent it. Dropping
it would make a stranger able to *hide* a campaign from the operator by sending
it badly.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any

from cros.campaign.discovery import CrawlPlan, FetchGrant, ListingIngestSource, PageReader
from cros.campaign.discovery.listing_source import SOURCE_PREFIX as LISTING_SOURCE_ID
from cros.campaign.discovery.site_source import SOURCE_PREFIX as SITE_SOURCE_ID
from cros.campaign.discovery.site_source import SiteScrapeSource
from cros.core.config import Settings
from cros.core.errors import CrosError
from cros.core.logging import get_logger
from cros.core.ports.campaign_source import CampaignSource
from cros.infrastructure.media.http_fetcher import HttpMediaFetcher
from cros.infrastructure.media.page_reader import HttpPageReader
from cros.infrastructure.workers.celery_app import celery_app
from cros.infrastructure.workers.guards import critical_task
from cros.infrastructure.workers.tasks import ingest_campaign, ingest_campaign_guarded

logger = get_logger(__name__)

_sources: tuple[CampaignSource, ...] = ()


def configure_discovery(*sources: CampaignSource | None) -> None:
    """Declare the sources to poll. Unset, polling refuses rather than guesses.

    Additive across calls, keyed on ``source_id``: a composition root that
    wires the mailbox and then the folder ends up with both, and one that wires
    the same source twice ends up with the later one. ``None`` entries are
    skipped so a caller can pass the result of a helper that had nothing to
    build without testing it first.
    """
    global _sources
    by_id = {source.source_id: source for source in _sources}
    for source in sources:
        if source is not None:
            by_id[source.source_id] = source
    _sources = tuple(by_id.values())


def reset_discovery() -> None:
    global _sources
    _sources = ()


def configured_sources() -> tuple[CampaignSource, ...]:
    """What would be polled, for anything that needs to say so out loud."""
    return _sources


def _require_sources() -> tuple[CampaignSource, ...]:
    if not _sources:
        raise CrosError(
            "No campaign source is configured",
            remediation="call configure_discovery(source, ...) during start-up",
        )
    return _sources


def poll_source(since: datetime | None = None) -> dict[str, Any]:
    """Fetch from the configured source and ingest what it returns.

    Each campaign is claimed on ``(source, external_id)``, so a brief that
    arrives twice - a forward, a re-poll of a message that could not be flagged
    - is stored once. Ingesting one campaign that fails does not stop the rest:
    a single malformed brief must not block the mailbox behind it.
    """
    sources = _require_sources()
    pollable = [source for source in sources if source.supports_polling()]
    if not pollable:
        raise CrosError(
            "No configured source can be polled",
            sources=", ".join(source.source_id for source in sources),
            remediation="submit campaigns by hand, or configure a source that polls",
        )

    ingested: list[str] = []
    duplicates = 0
    failures = 0
    read: list[str] = []
    for source in pollable:
        try:
            result = _ingest_all(source, since)
        except (CrosError, OSError) as exc:
            # A mailbox whose password expired must not stop the Drive folder
            # being read. Counted as a failure and named, rather than raised:
            # the tick's job is to bring in what it can, and a source that is
            # down is a fault the digest carries.
            failures += 1
            logger.warning("poll_source.source_failed", source=source.source_id, error=str(exc))
            _record_health(source.source_id, ok=False, error=str(exc))
            continue
        _record_health(source.source_id, ok=True)
        read.append(source.source_id)
        ingested.extend(result["ingested"])
        duplicates += int(result["duplicates"])
        failures += int(result["failures"])

    return {
        "source": ",".join(read),
        "sources": read,
        "ingested": ingested,
        "duplicates": duplicates,
        "failures": failures,
    }


def poll_listings(since: datetime | None = None) -> dict[str, Any]:
    """Read the campaign listings CROS has written consent to read.

    A second entry point rather than a second configured source, and the reason
    is what each one is built from. The mailbox and the Drive folder are
    configured once at start-up from settings that do not change while the
    process runs. This one is built from rows - the grants and the plans - and
    those are edited by a person between sweeps, so it is constructed per run
    and reads what is on file *now*. A source pinned at start-up would go on
    reading a platform for as long as the worker lived after consent was
    withdrawn.

    Nothing is read when no grant is live, and that is not an error: it is the
    state this system ships in.
    """
    from cros.infrastructure.postgres.consent import consent_store
    from cros.infrastructure.postgres.session import session_scope

    with session_scope() as session:
        grants = consent_store.grants(session)
        plans = consent_store.plans(session)

    source = _listing_source(grants, plans)
    if not source.supports_polling() or not plans:
        logger.info(
            "poll_listings.nothing_permitted",
            grants=len(grants),
            plans=len(plans),
        )
        # Nothing is being watched, so there is nothing to report - and any
        # standing fault from an earlier sweep is retired here rather than left
        # to alarm forever about a platform whose consent has since lapsed.
        # Withdrawal is a designed action, not an accident, and a status board
        # that keeps reporting the last thing it saw is one nobody trusts.
        _forget_health(source.source_id)
        return {"source": source.source_id, "ingested": [], "duplicates": 0, "failures": 0}

    # **Recorded here as well as raised.** The listing sweep is the ingress that
    # runs without anybody's mailbox in it, so its failure is an absence of
    # campaigns and nothing else - exactly the shape `discovery_health` exists
    # to make visible. Raising alone would put one exception on the phone at the
    # moment it happened; the row is what still says so an hour later, and what
    # `/broken` and the dashboard read.
    try:
        result = _ingest_all(source, since)
    except (CrosError, OSError) as exc:
        _record_health(source.source_id, ok=False, error=str(exc))
        raise
    _record_health(source.source_id, ok=True)
    return result


def scrape_sites(since: datetime | None = None) -> dict[str, Any]:
    """Sweep every clipping site declared in ``site_catalog.py``.

    The aggregator tick. Built per run for the same reason ``poll_listings`` is:
    what it may read is a written consent somebody records and can withdraw
    between sweeps, and a source pinned at start-up would go on reading a
    platform for as long as the worker lived after permission lapsed.

    **It spends nothing.** Every campaign lands at ``DISCOVERED``; the walk that
    parses a brief is a separate, explicit dispatch. That is the operator's
    standing rule since 2026-09-08 - nothing on a timer may spend money - and
    it is why this tick can safely run hourly against a dozen sites.

    **Ingested one at a time, through the guarded call.** One malformed brief
    must not cost the other thirty their ingestion, and each claim is on
    ``(source, external_id)`` so a campaign seen on every sweep is stored once.
    """
    from cros.infrastructure.postgres.consent import consent_store
    from cros.infrastructure.postgres.session import session_scope

    with session_scope() as session:
        grants = consent_store.grants(session)

    source = _site_source(grants)
    sites = source.sites()
    permitted = source.permitted_sites()
    if not sites or not permitted:
        # Not a failure. A registry full of sites nobody has permission to read
        # is the state this ships in, and the standing fault from an earlier
        # sweep is retired rather than left alarming about a platform whose
        # consent has since lapsed - the same reasoning as ``poll_listings``.
        logger.info(
            "scrape_sites.nothing_permitted",
            sites=len(sites),
            grants=len(grants),
            remediation=(
                "record a platform's written consent, then set CROS_SITE_SCRAPE_ENABLED=true"
            ),
        )
        _forget_health(source.source_id)
        return {
            "source": source.source_id,
            "sites": [s.site_id for s in sites],
            "permitted": [],
            "ingested": [],
            "duplicates": 0,
            "failures": 0,
        }

    logger.info(
        "scrape_sites.starting",
        permitted=[s.site_id for s in permitted],
        skipped=[s.site_id for s in sites if s not in permitted],
    )
    try:
        result = _ingest_all(source, since, ingest=ingest_campaign_guarded)
    except (CrosError, OSError) as exc:
        # Recorded as well as raised, exactly as the listing sweep is: this
        # ingress runs with nobody's mailbox in it, so its failure is an absence
        # of campaigns and nothing else. The row is what still says so an hour
        # later, and what ``/broken`` and the dashboard read.
        _record_health(source.source_id, ok=False, error=str(exc))
        raise
    _record_health(source.source_id, ok=True)
    return {
        **result,
        "sites": [s.site_id for s in sites],
        "permitted": [s.site_id for s in permitted],
    }


def _record_health(source_id: str, *, ok: bool, error: str | None = None) -> None:
    """Write down how this source's poll went, in its own transaction.

    Its own, because the poll above has already committed campaigns and this
    must not be able to roll them back. And swallowing its errors, because a
    status board that took the poll down with it would be a monitor causing the
    outage it exists to report.
    """
    from cros.infrastructure.postgres.discovery_health import discovery_health_store
    from cros.infrastructure.postgres.session import session_scope

    try:
        with session_scope() as session:
            discovery_health_store.record(session, source_id, ok=ok, error=error)
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("poll_source.health_unrecorded", source=source_id, error=str(exc))


def _forget_health(source_id: str) -> None:
    """Drop this source's standing, on the same terms as :func:`_record_health`.

    Not a success and not a failure: an ingress nobody is permitted to read any
    more has no standing to report, and ``ok=True`` would be a claim that a
    sweep worked when none was made.
    """
    from cros.infrastructure.postgres.discovery_health import discovery_health_store
    from cros.infrastructure.postgres.session import session_scope

    try:
        with session_scope() as session:
            discovery_health_store.forget(session, source_id)
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("poll_source.health_unrecorded", source=source_id, error=str(exc))


def watched_sources(settings: Settings | None = None) -> frozenset[str]:
    """Which ingresses a timer will actually poll, by ``source_id``.

    **An ingress nobody polls cannot be broken.** A health row is only ever
    written by the two poll tasks, so switching a poll off freezes whatever its
    last run said and leaves it saying that forever - and what the digest then
    reports every morning, with a day count that climbs on its own, is a fault
    in a thing that is not running. That happened: discovery polling was turned
    off on 2026-09-08 with the Drive row sitting at "Google refused the refresh
    token", and four days later the phone was still being told a way in had
    stopped working, after the token had been reissued and the folder read.

    The switch is read here rather than the beat schedule, and the configured
    sources are read rather than the settings that would build them, because
    both are what decides whether anything polls: a switch that is on and a
    source that failed to wire is still nothing being watched.

    Not a judgement about whether an ingress *works* - that is the health row,
    and this does not touch it. A source polled by hand from a CLI still writes
    one, and ``/sources`` still shows it. This decides only what may be counted
    as an unattended fault.
    """
    from cros.core.config import get_settings

    resolved = settings or get_settings()
    watched: set[str] = set()
    if resolved.discovery_poll_enabled:
        watched.update(
            source.source_id for source in configured_sources() if source.supports_polling()
        )
    if resolved.listing_discovery_enabled:
        watched.add(LISTING_SOURCE_ID)
    if resolved.site_scrape_enabled:
        watched.add(SITE_SOURCE_ID)
    return frozenset(watched)


def _known_listing_urls() -> frozenset[str]:
    """Every campaign URL this ingress has already stored.

    Read at sweep time rather than held, for the same reason the source itself
    is built per run: what is on file changes between sweeps, and a set pinned
    at start-up would send the worker back to pages it ingested an hour ago.

    Scoped to this ingress by its source prefix. A campaign the operator pasted
    in by hand is not a page this sweep would fetch, and letting one suppress
    the other would make a manual submission quietly shrink what discovery can
    see.
    """
    from sqlalchemy import select

    from cros.infrastructure.postgres.models import Campaign
    from cros.infrastructure.postgres.session import session_scope

    with session_scope() as session:
        rows = (
            session.execute(
                select(Campaign.external_id).where(
                    Campaign.source.startswith(f"{LISTING_SOURCE_ID}:")
                )
            )
            .scalars()
            .all()
        )
    return frozenset(rows)


def _listing_source(
    grants: Sequence[FetchGrant], plans: Sequence[CrawlPlan]
) -> ListingIngestSource:
    return ListingIngestSource(
        grants=grants,
        plans=plans,
        reader=PageReader(HttpPageReader(HttpMediaFetcher())),
        known_urls=_known_listing_urls,
    )


def _site_source(grants: Sequence[FetchGrant]) -> SiteScrapeSource:
    """The aggregator source, reading the registry and the grants on file now."""
    return SiteScrapeSource(
        grants=grants,
        reader=PageReader(HttpPageReader(HttpMediaFetcher())),
    )


def _ingest_all(
    source: CampaignSource,
    since: datetime | None,
    *,
    ingest: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Persist everything one source returns, one campaign at a time.

    ``ingest`` is injectable for one reason: the site sweep reads pages nobody
    here owns and goes through ``ingest_campaign_guarded``, so a kill switch
    thrown mid-sweep stops it at the next campaign rather than after the last.
    The mailbox and Drive polls keep the unguarded call they have always used -
    their own task is already guarded, and changing that is a separate decision
    from adding a source.

    **``None`` rather than a default argument naming the function.** A default
    binds the object at definition time, which silently broke nine tests that
    replace ``discovery_tasks.ingest_campaign``: the tests patched the module
    attribute and this function went on calling the original. Resolved here, at
    call time, the module attribute is what is read - which is also what any
    reader of this line would assume.
    """
    ingest_one = ingest or ingest_campaign
    ingested: list[str] = []
    duplicates = 0
    failures = 0
    for campaign in source.fetch(since):
        try:
            result = ingest_one(
                source=campaign.source,
                external_id=campaign.external_id,
                title=campaign.title,
                raw_brief=campaign.raw_brief,
                url=campaign.url,
                advertiser=campaign.advertiser,
                extra=dict(campaign.metadata),
            )
        except CrosError as exc:
            failures += 1
            logger.warning(
                "poll_source.ingest_failed",
                source=campaign.source,
                external_id=campaign.external_id,
                error=str(exc),
            )
            continue
        if result["created"]:
            ingested.append(str(result["campaign_id"]))
        else:
            duplicates += 1

    logger.info(
        "poll_source.done",
        source=source.source_id,
        ingested=len(ingested),
        duplicates=duplicates,
        failures=failures,
    )
    return {
        "source": source.source_id,
        "ingested": ingested,
        "duplicates": duplicates,
        "failures": failures,
    }


poll_source_guarded = critical_task("poll_source")(poll_source)
poll_listings_guarded = critical_task("poll_listings")(poll_listings)
scrape_sites_guarded = critical_task("scrape_sites")(scrape_sites)


@celery_app.task(name="cros.critical.poll_source")
def poll_source_task() -> dict[str, Any]:
    return poll_source_guarded()


@celery_app.task(name="cros.critical.poll_listings")
def poll_listings_task() -> dict[str, Any]:
    return poll_listings_guarded()


@celery_app.task(name="cros.critical.scrape_sites")
def scrape_sites_task() -> dict[str, Any]:
    return scrape_sites_guarded()
