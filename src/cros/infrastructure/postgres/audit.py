"""Audit log writer (SPEC 13).

Events are written inside the caller's transaction, never in a separate one.
That is what makes the log trustworthy: if the state change rolls back, so does
the event that claimed it happened, and there is no window in which the two
disagree.

The payload passes through :func:`cros.core.redaction.redact` on the way in.
The audit log is queried, exported and pasted into dispute files; a token that
reaches it is a token that leaves the building.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from cros.core.clock import Clock, SystemClock
from cros.core.correlation import get_correlation_id
from cros.core.domain.events import Actor, AuditEvent, EntityType, EventType, build_payload
from cros.core.redaction import redact
from cros.infrastructure.postgres.models import Event


class AuditLog:
    """Append-only writer over the ``events`` table."""

    def __init__(self, clock: Clock | None = None) -> None:
        self._clock = clock or SystemClock()

    def record(
        self,
        session: Session,
        *,
        event_type: EventType,
        entity_type: EntityType,
        entity_id: uuid.UUID | None,
        actor: Actor,
        reason: str,
        input_: dict[str, Any] | None = None,
        decision: dict[str, Any] | None = None,
        output: dict[str, Any] | None = None,
        policy_version: str | None = None,
        occurred_at: datetime | None = None,
    ) -> Event:
        """Append one event. Does not commit - the caller's scope does."""
        payload = redact(build_payload(input_=input_, decision=decision, output=output))
        row = Event(
            event_type=event_type.value,
            entity_type=entity_type.value,
            entity_id=entity_id,
            actor=actor.render(),
            reason=reason,
            correlation_id=get_correlation_id(),
            policy_version=policy_version,
            payload=payload,
            occurred_at=occurred_at or self._clock.now(),
        )
        session.add(row)
        return row

    def record_event(self, session: Session, event: AuditEvent) -> Event:
        """Append a pre-built :class:`AuditEvent`."""
        row = Event(**{**event.to_row(), "payload": redact(event.payload)})
        session.add(row)
        return row


#: Module-level default. Tests inject their own clock instead.
audit_log = AuditLog()
