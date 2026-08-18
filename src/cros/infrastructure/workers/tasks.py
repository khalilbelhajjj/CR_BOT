"""M0 tasks.

Only tasks that need no provider decision exist yet: a heartbeat, a backup
verifier, and a reference implementation of the guarded, idempotent,
state-transitioning task shape that every M1+ task will follow.

``ingest_campaign_task`` is deliberately included even though discovery itself
is M1. It is the executable specification of the pattern - guard, claim,
transact, complete - and the integration tests assert against it, so M1 has a
shape to copy rather than a paragraph to interpret.
"""

from __future__ import annotations

import uuid
from typing import Any

from cros.core.clock import SystemClock
from cros.core.domain.enums import ActorKind, CampaignState
from cros.core.domain.events import Actor, EntityType, EventType
from cros.core.logging import get_logger
from cros.core.services.idempotency import content_hash, derive_key
from cros.infrastructure.postgres.audit import audit_log
from cros.infrastructure.postgres.idempotency import idempotency_store
from cros.infrastructure.postgres.models import Campaign
from cros.infrastructure.postgres.session import session_scope
from cros.infrastructure.workers.celery_app import celery_app
from cros.infrastructure.workers.guards import critical_task

logger = get_logger(__name__)


@celery_app.task(name="cros.system.heartbeat", bind=False)
def heartbeat_task() -> dict[str, Any]:
    """Prove the worker is alive and can reach Postgres.

    Not guarded: it performs no critical work, and it must keep answering
    precisely while the kill switch is engaged so an operator can still see
    that the system is up.
    """
    with session_scope() as session:
        from sqlalchemy import text as sql_text

        session.execute(sql_text("SELECT 1"))
    logger.info("heartbeat.ok")
    return {"status": "ok"}


def ingest_campaign(
    *,
    source: str,
    external_id: str,
    title: str,
    raw_brief: str,
    url: str | None = None,
    advertiser: str | None = None,
    extra: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Persist a discovered campaign exactly once.

    The reference shape for every critical task:

    1. **guard** - ``@critical_task`` checks the kill switch at execution time;
    2. **claim** - an idempotency key derived from business identity, so a
       retry is a no-op rather than a duplicate;
    3. **transact** - the row and its audit event in one transaction;
    4. **complete** - store the outcome so a later retry can return it.

    ``extra`` is whatever the source knows that the campaign columns have no
    room for - for email, whether the sender was verified and why. It goes on
    the row rather than only into the audit event, because a human deciding
    whether to trust a brief needs to see it beside the brief.

    Returns ``{"campaign_id": ..., "created": bool}``. ``created=False`` means
    a previous attempt already did the work - a normal outcome, not an error.
    """
    digest = content_hash(raw_brief)
    key = derive_key("ingest_campaign", source=source, external_id=external_id)

    with session_scope() as session:
        claim = idempotency_store.claim(
            session, key, operation="ingest_campaign", entity_type="campaign"
        )
        if not claim.should_execute:
            logger.info("ingest_campaign.duplicate", source=source, external_id=external_id)
            existing = claim.existing_result or {}
            return {"campaign_id": existing.get("campaign_id"), "created": False}

        campaign_id = uuid.UUID(int=0)  # replaced below; kept typed for clarity
        campaign = Campaign(
            source=source,
            external_id=external_id,
            url=url,
            title=title,
            advertiser=advertiser,
            raw_brief=raw_brief,
            content_hash=digest,
            state=CampaignState.DISCOVERED.value,
            state_reason="Ingested from source",
            state_changed_at=SystemClock().now(),
            discovered_at=SystemClock().now(),
            extra=extra or {},
        )
        session.add(campaign)
        session.flush()  # assigns the UUIDv7 default
        campaign_id = campaign.id

        audit_log.record(
            session,
            event_type=EventType.CAMPAIGN_DISCOVERED,
            entity_type=EntityType.CAMPAIGN,
            entity_id=campaign_id,
            actor=Actor(ActorKind.SYSTEM, f"discovery:{source}"),
            reason=f"Campaign ingested from {source}",
            input_={
                "source": source,
                "external_id": external_id,
                "title": title,
                **(extra or {}),
            },
            decision={"state": CampaignState.DISCOVERED.value},
            output={"campaign_id": str(campaign_id), "content_hash": digest},
        )

        idempotency_store.complete(session, key, {"campaign_id": str(campaign_id)})

    logger.info("ingest_campaign.created", campaign_id=str(campaign_id), source=source)
    return {"campaign_id": str(campaign_id), "created": True}


#: Guarded callable. Exposed separately from the Celery task so tests can call
#: it directly and still exercise the kill-switch guard.
ingest_campaign_guarded = critical_task("activate_campaign")(ingest_campaign)


@celery_app.task(name="cros.critical.ingest_campaign")
def ingest_campaign_task(
    source: str,
    external_id: str,
    title: str,
    raw_brief: str,
    url: str | None = None,
    advertiser: str | None = None,
) -> dict[str, Any]:
    return ingest_campaign_guarded(
        source=source,
        external_id=external_id,
        title=title,
        raw_brief=raw_brief,
        url=url,
        advertiser=advertiser,
    )


@celery_app.task(name="cros.system.record_backup_result")
def record_backup_result_task(*, succeeded: bool, detail: str, artifact: str | None = None) -> None:
    """Record the outcome of a backup run in the audit log (SPEC 32).

    A backup nobody verified is a backup that does not exist. The scheduled
    backup container calls this so that a silent failure becomes a visible
    absence of ``BACKUP_COMPLETED`` events.
    """
    with session_scope() as session:
        audit_log.record(
            session,
            event_type=EventType.BACKUP_COMPLETED if succeeded else EventType.BACKUP_FAILED,
            entity_type=EntityType.SYSTEM,
            entity_id=None,
            actor=Actor(ActorKind.SYSTEM, "backup"),
            reason=detail,
            decision={"succeeded": succeeded},
            output={"artifact": artifact},
        )
    logger.info("backup.recorded", succeeded=succeeded, artifact=artifact)
