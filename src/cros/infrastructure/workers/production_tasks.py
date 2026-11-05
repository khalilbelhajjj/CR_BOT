"""What an Approve does after the card: the gates honour it, and clips get made.

Operator decision, 2026-11-05, after *"si j'approuve une campagne il prend pas
l'action et fais le video dans le site"*. Two things were measured on the live
rows:

* **An Approve on a parked card looped.** It released one finding and re-ran
  the gates, which parked the campaign on the next one - "Join Kick Clipping
  Campaign" released its ethical flag on 2026-10-22 and was parked by the risk
  gate on its clauses ten minutes later. 227 of the 271 parked campaigns sit
  on that clause factor.
* **An approval that got through made nothing.** It stopped at
  ``MANUAL_JOIN_REQUIRED`` and no step fetched footage, so the operator's
  Approve and a dead button looked the same.

So the operator's press is the reading of the rules. It is noted against the
brief it was given for (:func:`record_operator_approval`), it acknowledges the
clause factor before the risk gate raises it, and when the gates finish at
``RECOMMENDED`` the campaign is approved in that person's name
(:func:`honour_operator_approval`) instead of asking again. Then
:func:`produce_campaign` sends the footage to download, cut and render.

**What it never lifts.** Every gate still runs in order. An ethical REJECT does
not reach ``RECOMMENDED``, a target platform outside the brief still parks,
and the originality gate still refuses a clip that plays the source straight.
Joining the campaign on its site stays a person's (SPEC 3.1).
"""

from __future__ import annotations

import uuid
from typing import Any, Final
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.orm import Session

from cros.campaign.discovery.site_source import materials_of
from cros.core.domain.enums import ActorKind, AssetState, CampaignState
from cros.core.domain.events import Actor, EntityType, EventType
from cros.core.errors import CrosError
from cros.core.logging import get_logger
from cros.core.risk import ACKNOWLEDGEABLE_FACTORS, RISK_CLEARANCE_SCOPE, RISK_PREFIX
from cros.infrastructure.postgres.audit import audit_log
from cros.infrastructure.postgres.ethical_reviews import gate_clearance_store
from cros.infrastructure.postgres.models import Asset, Campaign, Event, GateClearance
from cros.infrastructure.postgres.session import session_scope
from cros.infrastructure.postgres.transitions import transition_service
from cros.infrastructure.workers.celery_app import celery_app
from cros.infrastructure.workers.guards import critical_task

logger = get_logger(__name__)

#: The clearance row an Approve writes, in the table every release lives in.
#: Its own scope, so no gate reads it as a release of one of its findings.
OPERATOR_APPROVAL: Final = "operator_approval"
APPROVAL_SCOPE: Final = "operator-approval-1"

_REASON: Final = "Approved by the operator on the card; the materials link is above the button."

#: States a campaign is in once a person has approved it.
_APPROVED: Final = frozenset({CampaignState.MANUAL_JOIN_REQUIRED, CampaignState.ACTIVE})

#: Footage that is attached and still has a step to run.
_WALKABLE: Final = frozenset(
    {AssetState.REGISTERED, AssetState.STORED, AssetState.TRANSCRIBED, AssetState.INDEXED}
)

#: Where a campaign's footage can be fetched from by itself. A Google Doc or a
#: Notion page is the rules, not the footage.
_FOOTAGE_HOSTS: Final = frozenset({"drive.google.com"})


def _queue(name: str, **kwargs: Any) -> None:
    """Hand one task to the worker. Replaced in tests."""
    celery_app.send_task(name, **kwargs)


def record_operator_approval(campaign_id: uuid.UUID, *, actor: Actor) -> None:
    """Note an Approve for the brief as it now reads, and accept its clauses.

    The clause factor is accepted here, before the risk gate raises it, because
    that is the order the loop happened in: released at the ethical gate,
    parked at the risk gate, asked again.
    """
    with session_scope() as session:
        campaign = _load(session, campaign_id)
        gate_clearance_store.record(
            session,
            campaign_id=campaign_id,
            content_hash=campaign.content_hash,
            policy_version=APPROVAL_SCOPE,
            categories=(OPERATOR_APPROVAL,),
            reason=_REASON,
            actor=actor,
        )
        already = set(
            gate_clearance_store.categories_for(
                session,
                campaign_id=campaign_id,
                content_hash=campaign.content_hash,
                policy_version=RISK_CLEARANCE_SCOPE,
            )
        )
        accepted = tuple(
            f"{RISK_PREFIX}{code}"
            for code in sorted(ACKNOWLEDGEABLE_FACTORS)
            if f"{RISK_PREFIX}{code}" not in already
        )
        if accepted:
            gate_clearance_store.record(
                session,
                campaign_id=campaign_id,
                content_hash=campaign.content_hash,
                policy_version=RISK_CLEARANCE_SCOPE,
                categories=accepted,
                reason=_REASON,
                actor=actor,
            )
        audit_log.record(
            session,
            event_type=EventType.OPERATOR_APPROVAL_NOTED,
            entity_type=EntityType.CAMPAIGN,
            entity_id=campaign_id,
            actor=actor,
            reason="Approved on the card while parked; honoured if the gates pass.",
            output={"accepted": list(accepted)},
        )
    logger.info("production.approval_noted", campaign_id=str(campaign_id), actor=actor.render())


def approval_on_file(session: Session, campaign: Campaign) -> Actor | None:
    """Who approved this brief as it now reads, or ``None``."""
    row = session.execute(
        select(GateClearance)
        .where(
            GateClearance.campaign_id == campaign.id,
            GateClearance.content_hash == campaign.content_hash,
            GateClearance.policy_version == APPROVAL_SCOPE,
        )
        .order_by(GateClearance.cleared_at.desc())
        .limit(1)
    ).scalar_one_or_none()
    if row is None:
        return None
    kind, _, identifier = row.cleared_by.partition(":")
    if kind != ActorKind.HUMAN.value or not identifier:
        return None
    return Actor.human(identifier)


def honour_operator_approval(campaign_id: uuid.UUID) -> bool:
    """Approve a campaign the gates recommended, if a person already did.

    The same two transitions the Approve button makes, in the name of the
    person who pressed it. False, and nothing touched, when nobody did.
    """
    with session_scope() as session:
        campaign = _load(session, campaign_id)
        if campaign.state != CampaignState.RECOMMENDED.value:
            return False
        actor = approval_on_file(session, campaign)
        if actor is None:
            return False
        transition_service.transition(
            session,
            entity_type="campaign",
            entity_id=campaign_id,
            to_state=CampaignState.HUMAN_APPROVED,
            expected_from=CampaignState.RECOMMENDED,
            actor=actor,
            reason="Approved by the operator on the card; the gates ran again and passed.",
            event_type=EventType.CAMPAIGN_APPROVED,
        )
        transition_service.transition(
            session,
            entity_type="campaign",
            entity_id=campaign_id,
            to_state=CampaignState.MANUAL_JOIN_REQUIRED,
            expected_from=CampaignState.HUMAN_APPROVED,
            actor=Actor.system("control_plane"),
            reason="Approved; joining this campaign is a manual step (SPEC 3.1).",
            event_type=EventType.MANUAL_JOIN_REQUESTED,
        )
    logger.info("production.approval_honoured", campaign_id=str(campaign_id))
    try:
        _queue("cros.critical.produce_campaign", args=[str(campaign_id)])
    except Exception as exc:  # pragma: no cover - broker down
        logger.error("production.queue_failed", campaign_id=str(campaign_id), error=str(exc))
    return True


def produce_campaign(campaign_id: uuid.UUID) -> dict[str, Any]:
    """Send an approved campaign's footage to download, cut and render.

    Attached footage is walked; Drive links in the materials are fetched for
    the campaign, and each video that lands is walked to clips by the same
    task the Montage page uses. Once per campaign: a second call answers
    "already started" rather than fetching the same folder twice.
    """
    with session_scope() as session:
        campaign = _load(session, campaign_id)
        if campaign.state not in {state.value for state in _APPROVED}:
            raise CrosError(
                "Only an approved campaign is produced",
                entity_type="campaign",
                entity_id=str(campaign_id),
                actual=campaign.state,
            )
        started = session.execute(
            select(Event.id).where(
                Event.entity_id == campaign_id,
                Event.event_type == EventType.PRODUCTION_STARTED.value,
            )
        ).first()
        if started is not None:
            return {"campaign_id": str(campaign_id), "queued": 0, "already_started": True}

        assets = [
            asset.id
            for asset in session.execute(
                select(Asset).where(Asset.campaign_id == campaign_id)
            ).scalars()
            if asset.state in {state.value for state in _WALKABLE}
        ]
        links = [
            url
            for _, url in materials_of(campaign.extra)
            if urlsplit(url).netloc.lower().removeprefix("www.") in _FOOTAGE_HOSTS
        ]
        jobs: list[tuple[str, dict[str, Any]]] = [
            ("cros.critical.advance_asset", {"args": [str(asset_id)]}) for asset_id in assets
        ]
        if not assets:
            jobs += [
                (
                    "cros.critical.ingest_from_drive",
                    {"kwargs": {"link": link, "campaign_id": str(campaign_id), "note": ""}},
                )
                for link in links
            ]

        if not jobs:
            campaign.state_reason = (
                "Approved. No footage to cut yet: the materials hold no Drive video link. "
                "Add the video on the Montage page under this campaign, and the clips follow."
            )
            logger.info("production.no_footage", campaign_id=str(campaign_id))
            return {"campaign_id": str(campaign_id), "queued": 0, "already_started": False}

        campaign.state_reason = (
            f"Approved. Making the clips: {len(jobs)} footage source(s) queued - download, "
            "strong moments, montage, then the Clips page. Joining the campaign on its site "
            "is still yours."
        )
        audit_log.record(
            session,
            event_type=EventType.PRODUCTION_STARTED,
            entity_type=EntityType.CAMPAIGN,
            entity_id=campaign_id,
            actor=Actor.system("production"),
            reason=campaign.state_reason,
            output={"assets": [str(a) for a in assets], "links": links if not assets else []},
        )

    for name, kwargs in jobs:
        _queue(name, **kwargs)
    logger.info("production.started", campaign_id=str(campaign_id), queued=len(jobs))
    return {"campaign_id": str(campaign_id), "queued": len(jobs), "already_started": False}


def _load(session: Session, campaign_id: uuid.UUID) -> Campaign:
    campaign = session.get(Campaign, campaign_id)
    if campaign is None:
        raise CrosError("campaign not found", entity_type="campaign", entity_id=str(campaign_id))
    return campaign


@celery_app.task(name="cros.critical.produce_campaign")
@critical_task("produce_campaign")
def produce_campaign_task(campaign_id: str) -> dict[str, Any]:
    return produce_campaign(uuid.UUID(campaign_id))


__all__ = [
    "APPROVAL_SCOPE",
    "OPERATOR_APPROVAL",
    "approval_on_file",
    "honour_operator_approval",
    "produce_campaign",
    "produce_campaign_task",
    "record_operator_approval",
]
