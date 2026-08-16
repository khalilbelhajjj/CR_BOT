"""Transition and idempotency integration tests (SPEC 14, SPEC 15, SPEC 35).

These exercise the two guarantees that everything else leans on:

* a state change and its audit event are atomic - neither can exist alone;
* a repeated operation produces one effect, arbitrated by the database rather
  than by application-level coordination.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from cros.core.domain.enums import ActorKind, CampaignState
from cros.core.domain.events import Actor, EventType
from cros.core.errors import (
    ActionStateMismatchError,
    IllegalTransitionError,
    TerminalStateError,
)
from cros.core.services.idempotency import derive_key
from cros.infrastructure.postgres.idempotency import ClaimOutcome, IdempotencyStore
from cros.infrastructure.postgres.models import Campaign, Event
from cros.infrastructure.postgres.transitions import TransitionService

pytestmark = pytest.mark.integration

ACTOR = Actor(ActorKind.HUMAN, "test-operator")


@pytest.fixture
def campaign(db_session: Session) -> Campaign:
    row = Campaign(
        source="manual",
        external_id=f"ext-{uuid.uuid4()}",
        title="Test campaign",
        raw_brief="Clip our podcast.",
        content_hash=uuid.uuid4().hex + uuid.uuid4().hex,
        state=CampaignState.DISCOVERED.value,
        discovered_at=datetime.now(UTC),
    )
    db_session.add(row)
    db_session.flush()
    return row


class TestTransitions:
    def test_legal_transition_updates_state_and_audits(
        self, db_session: Session, campaign: Campaign
    ) -> None:
        service = TransitionService()
        previous = service.transition(
            db_session,
            entity_type="campaign",
            entity_id=campaign.id,
            to_state=CampaignState.DEDUPED.value,
            actor=ACTOR,
            reason="No duplicate found",
        )
        db_session.flush()

        assert previous == CampaignState.DISCOVERED.value
        assert campaign.state == CampaignState.DEDUPED.value
        assert campaign.state_changed_at is not None
        assert campaign.state_reason == "No duplicate found"

        events = (
            db_session.execute(select(Event).where(Event.entity_id == campaign.id)).scalars().all()
        )
        assert any(e.event_type == EventType.STATE_TRANSITIONED.value for e in events)

    def test_illegal_transition_is_refused_and_recorded(
        self, db_session: Session, campaign: Campaign
    ) -> None:
        service = TransitionService()
        with pytest.raises(IllegalTransitionError):
            service.transition(
                db_session,
                entity_type="campaign",
                entity_id=campaign.id,
                to_state=CampaignState.ACTIVE.value,
                actor=ACTOR,
                reason="skip the whole pipeline",
            )
        assert campaign.state == CampaignState.DISCOVERED.value

        refusals = db_session.execute(
            select(func.count())
            .select_from(Event)
            .where(Event.event_type == EventType.ILLEGAL_TRANSITION_REFUSED.value)
            .where(Event.entity_id == campaign.id)
        ).scalar_one()
        assert refusals == 1, "a refused transition must still be visible in the audit trail"

    def test_terminal_state_cannot_be_left(self, db_session: Session, campaign: Campaign) -> None:
        campaign.state = CampaignState.REJECTED_ETHICAL.value
        db_session.flush()

        with pytest.raises(TerminalStateError):
            TransitionService().transition(
                db_session,
                entity_type="campaign",
                entity_id=campaign.id,
                to_state=CampaignState.SCORING.value,
                actor=ACTOR,
                reason="try to revive an ethically rejected campaign",
            )

    def test_expected_from_guards_a_stale_button(
        self, db_session: Session, campaign: Campaign
    ) -> None:
        """SPEC 4: a button rendered against an old state must be refused.

        This is the mechanism behind "refused if the transition is no longer
        valid" - the entity moved on since the message was sent.
        """
        service = TransitionService()
        service.transition(
            db_session,
            entity_type="campaign",
            entity_id=campaign.id,
            to_state=CampaignState.DEDUPED.value,
            actor=ACTOR,
            reason="advance",
        )
        db_session.flush()

        with pytest.raises(ActionStateMismatchError):
            service.transition(
                db_session,
                entity_type="campaign",
                entity_id=campaign.id,
                to_state=CampaignState.PARSED.value,
                actor=ACTOR,
                reason="stale callback",
                expected_from=CampaignState.DISCOVERED.value,
            )

    def test_missing_entity_raises(self, db_session: Session) -> None:
        from cros.core.errors import CrosError

        with pytest.raises(CrosError, match="not found"):
            TransitionService().transition(
                db_session,
                entity_type="campaign",
                entity_id=uuid.uuid4(),
                to_state=CampaignState.DEDUPED.value,
                actor=ACTOR,
                reason="ghost",
            )

    def test_full_pipeline_walk(self, db_session: Session, campaign: Campaign) -> None:
        """The V7 gate order, walked end to end: ethical, legal, risk, then EV."""
        service = TransitionService()
        path = [
            CampaignState.DEDUPED,
            CampaignState.PARSED,
            CampaignState.ETHICAL_REVIEW,
            CampaignState.LEGAL_REVIEW,
            CampaignState.RISK_REVIEW,
            CampaignState.ELIGIBILITY_CHECK,
            CampaignState.SCORING,
            CampaignState.RECOMMENDED,
            CampaignState.HUMAN_APPROVED,
            CampaignState.MANUAL_JOIN_REQUIRED,
            CampaignState.ACTIVE,
        ]
        for state in path:
            service.transition(
                db_session,
                entity_type="campaign",
                entity_id=campaign.id,
                to_state=state.value,
                actor=ACTOR,
                reason=f"advance to {state.value}",
            )
        db_session.flush()
        assert campaign.state == CampaignState.ACTIVE.value

        event_count = db_session.execute(
            select(func.count())
            .select_from(Event)
            .where(Event.entity_id == campaign.id)
            .where(Event.event_type == EventType.STATE_TRANSITIONED.value)
        ).scalar_one()
        assert event_count == len(path), "every transition must leave exactly one event"


class TestIdempotencyStore:
    def test_first_claim_wins(self, db_session: Session) -> None:
        store = IdempotencyStore()
        key = derive_key("publish_post", clip=uuid.uuid4(), account=uuid.uuid4())

        first = store.claim(db_session, key, operation="publish_post")
        assert first.outcome is ClaimOutcome.CLAIMED
        assert first.should_execute

        store.complete(db_session, key, {"post_id": "abc"})
        db_session.flush()

        second = store.claim(db_session, key, operation="publish_post")
        assert second.outcome is ClaimOutcome.ALREADY_DONE
        assert not second.should_execute
        assert second.existing_result == {"post_id": "abc"}

    def test_different_keys_do_not_collide(self, db_session: Session) -> None:
        store = IdempotencyStore()
        for _ in range(3):
            claim = store.claim(
                db_session,
                derive_key("publish_post", clip=uuid.uuid4()),
                operation="publish_post",
            )
            assert claim.should_execute

    def test_release_allows_a_retry(self, db_session: Session) -> None:
        """Only safe before any external effect has happened."""
        store = IdempotencyStore()
        key = derive_key("publish_post", clip=uuid.uuid4())

        assert store.claim(db_session, key, operation="publish_post").should_execute
        store.release(db_session, key)
        db_session.flush()
        assert store.claim(db_session, key, operation="publish_post").should_execute

    def test_replayed_operation_produces_one_effect(self, db_session: Session) -> None:
        """The core SPEC 15 property, simulated as a task run three times."""
        store = IdempotencyStore()
        key = derive_key("publish_post", clip=uuid.uuid4(), account=uuid.uuid4())
        side_effects: list[str] = []

        for _ in range(3):
            claim = store.claim(db_session, key, operation="publish_post")
            if claim.should_execute:
                side_effects.append("published")
                store.complete(db_session, key, {"external_post_id": "post-1"})
            db_session.flush()

        assert side_effects == ["published"]
