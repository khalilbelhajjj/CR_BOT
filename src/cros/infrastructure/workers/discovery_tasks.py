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
mailbox or their Drive folder, both settings that do not change while the
process runs. ``poll_listings`` builds its source from the database on every
run, because what it may read is a written consent somebody records and can
withdraw between sweeps - and a source pinned at start-up would go on reading a
platform for as long as the worker lived after that.

**A quarantined campaign is ingested, not withheld.** It walks the same
pipeline, and it reaches the ethical gate and the human exactly as any other
campaign does, carrying a note saying nobody has verified who sent it. Dropping
it would make a stranger able to *hide* a campaign from the operator by sending
it badly.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from cros.campaign.discovery import CrawlPlan, FetchGrant, ListingIngestSource, PageReader
from cros.core.errors import CrosError
from cros.core.logging import get_logger
from cros.core.ports.campaign_source import CampaignSource
from cros.infrastructure.media.http_fetcher import HttpMediaFetcher
from cros.infrastructure.media.page_reader import HttpPageReader
from cros.infrastructure.workers.celery_app import celery_app
from cros.infrastructure.workers.guards import critical_task
from cros.infrastructure.workers.tasks import ingest_campaign

logger = get_logger(__name__)

_source: CampaignSource | None = None


def configure_discovery(source: CampaignSource | None = None) -> None:
    """Declare the source to poll. Unset, polling refuses rather than guesses."""
    global _source
    if source is not None:
        _source = source


def reset_discovery() -> None:
    global _source
    _source = None


def _require_source() -> CampaignSource:
    if _source is None:
        raise CrosError(
            "No campaign source is configured",
            remediation="call configure_discovery(source=...) during start-up",
        )
    return _source


def poll_source(since: datetime | None = None) -> dict[str, Any]:
    """Fetch from the configured source and ingest what it returns.

    Each campaign is claimed on ``(source, external_id)``, so a brief that
    arrives twice - a forward, a re-poll of a message that could not be flagged
    - is stored once. Ingesting one campaign that fails does not stop the rest:
    a single malformed brief must not block the mailbox behind it.
    """
    source = _require_source()
    if not source.supports_polling():
        raise CrosError(
            "This source cannot be polled",
            source=source.source_id,
            remediation="submit campaigns by hand, or configure a source that polls",
        )
    return _ingest_all(source, since)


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
        return {"source": source.source_id, "ingested": [], "duplicates": 0, "failures": 0}
    return _ingest_all(source, since)


def _listing_source(
    grants: Sequence[FetchGrant], plans: Sequence[CrawlPlan]
) -> ListingIngestSource:
    return ListingIngestSource(
        grants=grants,
        plans=plans,
        reader=PageReader(HttpPageReader(HttpMediaFetcher())),
    )


def _ingest_all(source: CampaignSource, since: datetime | None) -> dict[str, Any]:
    ingested: list[str] = []
    duplicates = 0
    failures = 0
    for campaign in source.fetch(since):
        try:
            result = ingest_campaign(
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


@celery_app.task(name="cros.critical.poll_source")
def poll_source_task() -> dict[str, Any]:
    return poll_source_guarded()


@celery_app.task(name="cros.critical.poll_listings")
def poll_listings_task() -> dict[str, Any]:
    return poll_listings_guarded()
