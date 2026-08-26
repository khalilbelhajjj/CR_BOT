"""Payouts: money expected, and then money that did or did not arrive (SPEC 28).

Two columns carry the whole argument. ``expected_amount`` is CROS's arithmetic
on the brief; ``amount`` is what the campaign actually paid. Keeping both is
what makes a shortfall a *fact* rather than a feeling, and it is why the row is
written when the money is expected rather than when it turns up - a table that
only ever held receipts could not represent "they paid nothing", which is the
case a dispute is usually about.

``evidence_source`` is mandatory, as it is on a metric. A number typed in from a
dashboard and a number pulled from an API are not the same claim, and the
dispute file has to say which it was (V7 correction #6).
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from cros.core.clock import Clock, SystemClock
from cros.core.domain.enums import EvidenceSource, PayoutState
from cros.core.errors import CrosError
from cros.core.ports.usage import Money
from cros.infrastructure.postgres.models import Payout


class PayoutStore:
    def __init__(self, clock: Clock | None = None) -> None:
        self._clock = clock or SystemClock()

    def find_by_key(self, session: Session, idempotency_key: str) -> Payout | None:
        return session.execute(
            select(Payout).where(Payout.idempotency_key == idempotency_key)
        ).scalar_one_or_none()

    def create_expected(
        self,
        session: Session,
        *,
        campaign_id: uuid.UUID,
        submission_id: uuid.UUID | None,
        expected: Money,
        evidence_source: EvidenceSource,
        idempotency_key: str,
        external_id: str | None = None,
    ) -> tuple[Payout, bool]:
        """Record what the brief owes, before anything has been paid.

        ``amount`` starts at zero and is not a claim that zero was paid - the
        state is ``EXPECTED``, which says nothing has happened yet. The two are
        read together everywhere, and never apart.
        """
        existing = self.find_by_key(session, idempotency_key)
        if existing is not None:
            return existing, False

        row = Payout(
            campaign_id=campaign_id,
            submission_id=submission_id,
            amount=Decimal(0),
            currency=expected.currency,
            expected_amount=expected.amount,
            external_id=external_id,
            evidence_source=evidence_source.value,
            state=PayoutState.EXPECTED.value,
            idempotency_key=idempotency_key,
        )
        session.add(row)
        session.flush()
        return row, True

    def record_receipt(
        self,
        session: Session,
        row: Payout,
        *,
        amount: Money,
        evidence_source: EvidenceSource,
        external_id: str | None = None,
    ) -> Payout:
        """What actually arrived, and where the operator saw it."""
        if amount.currency != row.currency:
            raise CrosError(
                "a payout cannot change currency",
                entity_type="payout",
                entity_id=str(row.id),
                expected=row.currency,
                got=amount.currency,
            )
        row.amount = amount.amount
        row.evidence_source = evidence_source.value
        row.received_at = self._clock.now()
        if external_id:
            row.external_id = external_id
        return row

    def get(self, session: Session, payout_id: uuid.UUID) -> Payout:
        row = session.get(Payout, payout_id)
        if row is None:
            raise CrosError("payout not found", entity_type="payout", entity_id=str(payout_id))
        return row

    def for_submission(self, session: Session, submission_id: uuid.UUID) -> Payout | None:
        return (
            session.execute(
                select(Payout)
                .where(Payout.submission_id == submission_id)
                .order_by(Payout.created_at)
            )
            .scalars()
            .first()
        )

    def for_campaign(self, session: Session, campaign_id: uuid.UUID) -> list[Payout]:
        return list(
            session.execute(
                select(Payout).where(Payout.campaign_id == campaign_id).order_by(Payout.created_at)
            )
            .scalars()
            .all()
        )

    def in_state(self, session: Session, state: PayoutState, *, limit: int = 50) -> list[Payout]:
        return list(
            session.execute(
                select(Payout)
                .where(Payout.state == state.value)
                .order_by(Payout.created_at)
                .limit(limit)
            )
            .scalars()
            .all()
        )

    @staticmethod
    def money_of(row: Payout) -> Money:
        return Money(row.amount, row.currency)

    @staticmethod
    def expected_of(row: Payout) -> Money | None:
        if row.expected_amount is None:
            return None
        return Money(row.expected_amount, row.currency)

    @staticmethod
    def snapshot(row: Payout) -> dict[str, Any]:
        return {
            "payout_id": str(row.id),
            "campaign_id": str(row.campaign_id),
            "submission_id": str(row.submission_id) if row.submission_id else None,
            "state": row.state,
            "amount": str(row.amount),
            "expected_amount": None if row.expected_amount is None else str(row.expected_amount),
            "currency": row.currency,
            "evidence_source": row.evidence_source,
            "received_at": row.received_at.isoformat() if row.received_at else None,
        }


payout_store = PayoutStore()
