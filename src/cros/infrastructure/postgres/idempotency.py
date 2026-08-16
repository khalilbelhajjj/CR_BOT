"""Idempotency store (SPEC 15).

The pattern every critical operation follows:

.. code-block:: text

    claim(key) -> CLAIMED  ->  do the work  ->  complete(key, result)
                \\-> ALREADY_DONE -> return the stored result, do nothing

The claim is an ``INSERT ... ON CONFLICT DO NOTHING``. Two workers racing on
the same key: exactly one insert succeeds, the other sees zero rows and stands
down. The database arbitrates, not the application - which is why this holds
under concurrency, restarts and at-least-once delivery alike.

Deliberately *not* implemented with a Redis lock: a lock that expires mid-
operation, or vanishes on eviction, permits the double publication it was
supposed to prevent (SPEC 32).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from cros.core.correlation import get_correlation_id
from cros.infrastructure.postgres.models import IdempotencyRecord


class ClaimOutcome(StrEnum):
    CLAIMED = "CLAIMED"
    ALREADY_DONE = "ALREADY_DONE"


@dataclass(frozen=True, slots=True)
class Claim:
    outcome: ClaimOutcome
    key: str
    existing_result: dict[str, Any] | None = None

    @property
    def should_execute(self) -> bool:
        return self.outcome is ClaimOutcome.CLAIMED


class IdempotencyStore:
    """Generic operation-level deduplication."""

    def claim(
        self,
        session: Session,
        key: str,
        *,
        operation: str,
        entity_type: str | None = None,
        entity_id: uuid.UUID | None = None,
    ) -> Claim:
        """Attempt to claim an operation.

        Returns ``CLAIMED`` when this caller owns the work, or ``ALREADY_DONE``
        with the previously stored result when someone else already did it.
        """
        statement = (
            pg_insert(IdempotencyRecord)
            .values(
                key=key,
                operation=operation,
                entity_type=entity_type,
                entity_id=entity_id,
                result={},
                correlation_id=get_correlation_id(),
            )
            .on_conflict_do_nothing(index_elements=[IdempotencyRecord.key])
            .returning(IdempotencyRecord.key)
        )
        inserted = session.execute(statement).scalar_one_or_none()

        if inserted is not None:
            return Claim(ClaimOutcome.CLAIMED, key)

        existing = session.execute(
            select(IdempotencyRecord).where(IdempotencyRecord.key == key)
        ).scalar_one_or_none()
        return Claim(
            ClaimOutcome.ALREADY_DONE,
            key,
            existing_result=dict(existing.result) if existing is not None else None,
        )

    def complete(self, session: Session, key: str, result: dict[str, Any]) -> None:
        """Attach the outcome to a claimed key.

        Stored so that a later retry does not merely skip the work but can also
        return what the first attempt produced.
        """
        row = session.execute(
            select(IdempotencyRecord).where(IdempotencyRecord.key == key).with_for_update()
        ).scalar_one_or_none()
        if row is not None:
            row.result = result

    def release(self, session: Session, key: str) -> None:
        """Drop a claim so the operation can be retried.

        Called when work fails *before* producing any external effect. Never
        call it after a side effect has occurred: releasing then would permit
        the duplicate this store exists to prevent.
        """
        row = session.execute(
            select(IdempotencyRecord).where(IdempotencyRecord.key == key)
        ).scalar_one_or_none()
        if row is not None:
            session.delete(row)


idempotency_store = IdempotencyStore()
