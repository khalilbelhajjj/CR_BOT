"""Audit event vocabulary (SPEC 13).

The ``events`` table is append-only and must be sufficient, on its own, to
reconstruct: WHAT happened, WHO caused it, WHEN, WHY, what the INPUT was, what
the DECISION was, and what the OUTPUT was.

This module defines the closed vocabulary of event types plus the payload
envelope. Event types are strings rather than an enum column so that adding one
never requires a migration - but they are declared here so that a typo becomes
a failing test rather than an orphan row nobody ever queries.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

from cros.core.domain.enums import ActorKind


class EventType(StrEnum):
    """Closed vocabulary of auditable events."""

    # --- Campaign intelligence ---
    CAMPAIGN_DISCOVERED = "CAMPAIGN_DISCOVERED"
    CAMPAIGN_DEDUPED = "CAMPAIGN_DEDUPED"
    CAMPAIGN_PARSED = "CAMPAIGN_PARSED"
    ETHICAL_REVIEWED = "ETHICAL_REVIEWED"
    #: A human looked at a deterministic finding and released it, in
    #: writing, for one brief under one policy version. Its own type
    #: rather than a bare STATE_TRANSITIONED: "somebody overrode the
    #: ethical layer" is the single most important line this log can
    #: carry, and it should be greppable without reading reasons.
    ETHICAL_FLAG_CLEARED = "ETHICAL_FLAG_CLEARED"
    #: A human read a risk factor and accepted it for one brief. Its own
    #: type rather than sharing the ethical one: they are scoped
    #: differently - an ethical release dies with the policy file it was
    #: granted under, a risk acceptance has no policy file - and an
    #: auditor asking "what has anyone overridden?" should be able to ask
    #: each question separately.
    RISK_FACTOR_ACCEPTED = "RISK_FACTOR_ACCEPTED"
    LEGAL_REVIEWED = "LEGAL_REVIEWED"
    RISK_REVIEWED = "RISK_REVIEWED"
    ELIGIBILITY_CHECKED = "ELIGIBILITY_CHECKED"
    CAMPAIGN_SCORED = "CAMPAIGN_SCORED"
    CAMPAIGN_RECOMMENDED = "CAMPAIGN_RECOMMENDED"
    CAMPAIGN_REJECTED = "CAMPAIGN_REJECTED"
    CAMPAIGN_APPROVED = "CAMPAIGN_APPROVED"
    MANUAL_JOIN_REQUESTED = "MANUAL_JOIN_REQUESTED"
    #: The operator's Approve on a parked card, carried until the gates finish.
    OPERATOR_APPROVAL_NOTED = "OPERATOR_APPROVAL_NOTED"
    #: An approved campaign's footage was sent to download, cut and render.
    PRODUCTION_STARTED = "PRODUCTION_STARTED"
    CAMPAIGN_ACTIVATED = "CAMPAIGN_ACTIVATED"
    CAMPAIGN_COMPLETED = "CAMPAIGN_COMPLETED"
    CAMPAIGN_EXPIRED = "CAMPAIGN_EXPIRED"

    # --- Content ---
    ASSET_INGESTED = "ASSET_INGESTED"
    ASSET_TRANSCRIBED = "ASSET_TRANSCRIBED"
    MOMENT_DETECTED = "MOMENT_DETECTED"
    CLIP_GENERATED = "CLIP_GENERATED"
    QC_PASSED = "QC_PASSED"
    QC_FAILED = "QC_FAILED"
    VIDEO_REVIEW_REQUESTED = "VIDEO_REVIEW_REQUESTED"
    VIDEO_APPROVED = "VIDEO_APPROVED"
    VIDEO_REJECTED = "VIDEO_REJECTED"

    # --- Distribution ---
    PUBLISH_REQUESTED = "PUBLISH_REQUESTED"
    PUBLISHED = "PUBLISHED"
    PUBLISH_FAILED = "PUBLISH_FAILED"
    ASSISTED_PACKAGE_PREPARED = "ASSISTED_PACKAGE_PREPARED"

    # --- Measurement ---
    METRIC_RECORDED = "METRIC_RECORDED"
    #: A reading found the post is no longer reachable by anybody but its
    #: owner. Written when the answer *changes*, not on every sweep that finds
    #: it still private: an hourly event saying the same thing is how a real
    #: one gets missed.
    POST_NOT_REACHABLE = "POST_NOT_REACHABLE"
    #: And the other direction, because a post made public again is the thing
    #: the operator was asked to do, and the log should show they did it.
    POST_REACHABLE_AGAIN = "POST_REACHABLE_AGAIN"
    SUBMISSION_RECORDED = "SUBMISSION_RECORDED"
    PAYOUT_RECORDED = "PAYOUT_RECORDED"
    COST_RECORDED = "COST_RECORDED"
    RECONCILIATION_RUN = "RECONCILIATION_RUN"
    DISPUTE_CREATED = "DISPUTE_CREATED"

    # --- Accounts & safety ---
    ACCOUNT_HEALTH_CHANGED = "ACCOUNT_HEALTH_CHANGED"
    ACCOUNT_QUARANTINED = "ACCOUNT_QUARANTINED"
    ACCOUNT_RELEASED = "ACCOUNT_RELEASED"
    RATE_LIMIT_BLOCKED = "RATE_LIMIT_BLOCKED"
    KILL_SWITCH_ACTIVATED = "KILL_SWITCH_ACTIVATED"
    KILL_SWITCH_DEACTIVATED = "KILL_SWITCH_DEACTIVATED"
    CRITICAL_TASK_BLOCKED = "CRITICAL_TASK_BLOCKED"
    #: The scheduled sweeper picked an entity up by itself. Its own type
    #: because it is also the sweeper's budget: attempts are counted from
    #: the log, so a gate that fails every time runs out of them instead
    #: of being retried until the bill arrives.
    SWEEP_ATTEMPTED = "SWEEP_ATTEMPTED"
    #: The sweeper picked an entity up and it did not move, with what stopped
    #: it. Its own type because the attempt alone is only half a record: seven
    #: real assets spent twenty-one attempts between them in one afternoon and
    #: their history said "re-entering the pipeline unasked" three times each
    #: and nothing about the refusal that met them. A sweep that fails silently
    #: is indistinguishable from a sweeper that is not running - the same
    #: argument that makes the refusals carry a sentence.
    SWEEP_STALLED = "SWEEP_STALLED"

    # --- State machine & control plane ---
    STATE_TRANSITIONED = "STATE_TRANSITIONED"
    ILLEGAL_TRANSITION_REFUSED = "ILLEGAL_TRANSITION_REFUSED"
    TELEGRAM_ACTION_ISSUED = "TELEGRAM_ACTION_ISSUED"
    TELEGRAM_ACTION_CONSUMED = "TELEGRAM_ACTION_CONSUMED"
    TELEGRAM_ACTION_REFUSED = "TELEGRAM_ACTION_REFUSED"

    # --- Security ---
    UNAUTHORISED_ACCESS_ATTEMPT = "UNAUTHORISED_ACCESS_ATTEMPT"
    SSRF_BLOCKED = "SSRF_BLOCKED"
    DUPLICATE_OPERATION_REFUSED = "DUPLICATE_OPERATION_REFUSED"

    # --- System ---
    SYSTEM_STARTED = "SYSTEM_STARTED"
    BACKUP_COMPLETED = "BACKUP_COMPLETED"
    BACKUP_FAILED = "BACKUP_FAILED"


class EntityType(StrEnum):
    CAMPAIGN = "campaign"
    ASSET = "asset"
    TRANSCRIPT = "transcript"
    MOMENT = "moment"
    CLIP = "clip"
    ACCOUNT = "account"
    POST = "post"
    SUBMISSION = "submission"
    PAYOUT = "payout"
    METRIC = "metric"
    COST = "cost"
    TELEGRAM_ACTION = "telegram_action"
    SYSTEM = "system"


@dataclass(frozen=True, slots=True)
class Actor:
    """WHO caused an event."""

    kind: ActorKind
    identifier: str

    @staticmethod
    def system(component: str = "cros") -> Actor:
        return Actor(ActorKind.SYSTEM, component)

    @staticmethod
    def human(identifier: str) -> Actor:
        return Actor(ActorKind.HUMAN, identifier)

    @staticmethod
    def llm(model: str) -> Actor:
        return Actor(ActorKind.LLM, model)

    @staticmethod
    def provider(name: str) -> Actor:
        return Actor(ActorKind.PROVIDER, name)

    def render(self) -> str:
        return f"{self.kind.value}:{self.identifier}"


@dataclass(frozen=True, slots=True)
class AuditEvent:
    """One immutable row of the audit log.

    ``payload`` carries the INPUT / DECISION / OUTPUT triple. ``reason`` carries
    the WHY in plain language, because a JSON blob nobody can read at 2am is
    not an explanation.
    """

    event_type: EventType
    entity_type: EntityType
    entity_id: UUID | None
    actor: Actor
    reason: str
    occurred_at: datetime
    correlation_id: str | None = None
    policy_version: str | None = None
    payload: dict[str, Any] = field(default_factory=dict)

    def to_row(self) -> dict[str, Any]:
        return {
            "event_type": self.event_type.value,
            "entity_type": self.entity_type.value,
            "entity_id": self.entity_id,
            "actor": self.actor.render(),
            "reason": self.reason,
            "occurred_at": self.occurred_at,
            "correlation_id": self.correlation_id,
            "policy_version": self.policy_version,
            "payload": self.payload,
        }


def build_payload(
    *,
    input_: dict[str, Any] | None = None,
    decision: dict[str, Any] | None = None,
    output: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the INPUT / DECISION / OUTPUT envelope required by SPEC 13."""
    return {
        "input": input_ or {},
        "decision": decision or {},
        "output": output or {},
    }
