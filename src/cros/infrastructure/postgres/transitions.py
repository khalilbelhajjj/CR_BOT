"""Transactional state-transition applier (SPEC 14).

This is the only sanctioned way to change an entity's state. It does four
things in one transaction, and the fact that they are atomic together is the
whole point:

1. locks the row (``SELECT ... FOR UPDATE``) so two workers cannot both read
   ``QC_PENDING`` and both decide they are the one to advance it;
2. checks the transition against the pure state machine in the domain;
3. writes the new state;
4. appends the audit event that explains it.

If any step fails, none of them happened. An entity can never move without a
matching event, and an event can never claim a move that did not occur.

``expected_from`` implements the SPEC 4 requirement that a Telegram button be
refused once the entity has moved on: the button rendered against
``VIDEO_REVIEW_REQUIRED`` is void the moment the clip leaves that state.
"""

from __future__ import annotations

import uuid
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.orm import Session

from cros.core.clock import Clock, SystemClock
from cros.core.domain.enums import Remedy
from cros.core.domain.events import Actor, EntityType, EventType
from cros.core.domain.state_machine import StateMachine, get_machine
from cros.core.errors import ActionStateMismatchError, CrosError
from cros.infrastructure.postgres.audit import AuditLog, audit_log
from cros.infrastructure.postgres.models import (
    Asset,
    Campaign,
    Clip,
    Payout,
    Post,
    Submission,
)

#: Entity type -> ORM model. Only entities with a registered state machine.
ENTITY_MODELS: Final[
    dict[
        str,
        type[Campaign] | type[Clip] | type[Post] | type[Asset] | type[Submission] | type[Payout],
    ]
] = {
    "campaign": Campaign,
    "clip": Clip,
    "post": Post,
    "asset": Asset,
    "submission": Submission,
    "payout": Payout,
}

ENTITY_TYPES: Final[dict[str, EntityType]] = {
    "campaign": EntityType.CAMPAIGN,
    "clip": EntityType.CLIP,
    "post": EntityType.POST,
    "asset": EntityType.ASSET,
    "submission": EntityType.SUBMISSION,
    "payout": EntityType.PAYOUT,
}


class TransitionService:
    def __init__(self, clock: Clock | None = None, audit: AuditLog | None = None) -> None:
        self._clock = clock or SystemClock()
        self._audit = audit or audit_log

    def transition(
        self,
        session: Session,
        *,
        entity_type: str,
        entity_id: uuid.UUID,
        to_state: str,
        actor: Actor,
        reason: str,
        expected_from: str | None = None,
        event_type: EventType = EventType.STATE_TRANSITIONED,
        policy_version: str | None = None,
        output: dict[str, Any] | None = None,
        remedy: Remedy | None = None,
    ) -> str:
        """Move one entity to ``to_state``. Returns the previous state.

        ``remedy`` names what a human would have to change for a parked
        campaign to move (SPEC 17). It is written here, with the state, rather
        than by the caller afterwards - and it defaults to ``None``, which
        means every transition that does not set one *clears* it. That is the
        whole reason it lives in this method: a remedy is a property of why an
        entity is where it is, so it has to die with the state it explains.
        The alternative - a column somebody remembers to clear - produces a
        campaign parked for an unquantified payout still offering the button
        for a channel it needed last week.

        Raises:
            IllegalTransitionError / TerminalStateError: the move is not legal.
            ActionStateMismatchError: ``expected_from`` no longer holds.
            CrosError: the entity does not exist.
        """
        model = self._model_for(entity_type)
        machine = get_machine(entity_type)

        row: Any = session.execute(
            select(model).where(model.id == entity_id).with_for_update()
        ).scalar_one_or_none()
        if row is None:
            raise CrosError(
                f"{entity_type} not found", entity_type=entity_type, entity_id=str(entity_id)
            )

        from_state: str = row.state

        if expected_from is not None and from_state != expected_from:
            # Recorded, not merely raised: a human pressed a button that had
            # gone stale, and that is worth seeing in the audit trail.
            self._audit.record(
                session,
                event_type=EventType.ILLEGAL_TRANSITION_REFUSED,
                entity_type=ENTITY_TYPES[entity_type],
                entity_id=entity_id,
                actor=actor,
                reason=(f"Refused: expected state {expected_from}, entity is in {from_state}"),
                input_={"expected_from": expected_from, "to_state": to_state},
                decision={"refused": True},
            )
            raise ActionStateMismatchError(
                "Entity state changed since the action was issued",
                entity_type=entity_type,
                entity_id=str(entity_id),
                expected=expected_from,
                actual=from_state,
            )

        try:
            machine.validate(from_state, to_state)
        except CrosError as exc:
            self._audit.record(
                session,
                event_type=EventType.ILLEGAL_TRANSITION_REFUSED,
                entity_type=ENTITY_TYPES[entity_type],
                entity_id=entity_id,
                actor=actor,
                reason=str(exc),
                input_={"from_state": from_state, "to_state": to_state},
                decision={"refused": True, "code": exc.code},
            )
            raise

        now = self._clock.now()
        row.state = to_state
        row.state_reason = reason
        row.state_changed_at = now
        if isinstance(row, Campaign):
            # Only campaigns carry one. Guarded by type rather than by
            # hasattr: a silent no-op on an entity that was meant to have the
            # column would hide the bug, and mypy checks this branch.
            row.review_remedy = None if remedy is None else remedy.value
        elif remedy is not None:
            raise CrosError(
                "Only campaigns carry a review remedy",
                entity_type=entity_type,
                remedy=remedy.value,
            )

        self._audit.record(
            session,
            event_type=event_type,
            entity_type=ENTITY_TYPES[entity_type],
            entity_id=entity_id,
            actor=actor,
            reason=reason,
            input_={"from_state": from_state},
            decision={"to_state": to_state},
            output=output or {},
            policy_version=policy_version,
            occurred_at=now,
        )
        return from_state

    def current_state(self, session: Session, entity_type: str, entity_id: uuid.UUID) -> str:
        model = self._model_for(entity_type)
        row: Any = session.execute(select(model).where(model.id == entity_id)).scalar_one_or_none()
        if row is None:
            raise CrosError(
                f"{entity_type} not found", entity_type=entity_type, entity_id=str(entity_id)
            )
        return str(row.state)

    def machine_for(self, entity_type: str) -> StateMachine:
        return get_machine(entity_type)

    @staticmethod
    def _model_for(entity_type: str) -> Any:
        try:
            return ENTITY_MODELS[entity_type]
        except KeyError as exc:
            raise CrosError(
                f"No transitionable model for entity type {entity_type!r}",
                known=sorted(ENTITY_MODELS),
            ) from exc


transition_service = TransitionService()
