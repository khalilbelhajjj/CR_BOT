"""Submissions: a post offered to a campaign for payment (SPEC 28).

One row per (campaign, post), keyed idempotently, because submitting the same
post twice is how a creator gets a campaign's attention in the wrong way.

``submitted_views`` is stored as claimed *at submission time* and never
refreshed. It ages immediately - the post keeps growing - and that is the
point: a dispute argues about the number that was claimed, not the number the
post has now.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from cros.core.clock import Clock, SystemClock
from cros.core.domain.enums import SubmissionState
from cros.core.errors import CrosError
from cros.infrastructure.postgres.models import Submission


class SubmissionStore:
    def __init__(self, clock: Clock | None = None) -> None:
        self._clock = clock or SystemClock()

    def find_by_key(self, session: Session, idempotency_key: str) -> Submission | None:
        return session.execute(
            select(Submission).where(Submission.idempotency_key == idempotency_key)
        ).scalar_one_or_none()

    def create(
        self,
        session: Session,
        *,
        campaign_id: uuid.UUID,
        post_id: uuid.UUID,
        submitted_views: int | None,
        external_id: str | None,
        idempotency_key: str,
        reason: str,
    ) -> tuple[Submission, bool]:
        """Record the intent to submit. Returns ``(row, created)``."""
        existing = self.find_by_key(session, idempotency_key)
        if existing is not None:
            return existing, False

        row = Submission(
            campaign_id=campaign_id,
            post_id=post_id,
            submitted_views=submitted_views,
            external_id=external_id,
            state=SubmissionState.PENDING.value,
            state_reason=reason,
            idempotency_key=idempotency_key,
        )
        session.add(row)
        session.flush()
        return row, True

    def mark_submitted(
        self, session: Session, row: Submission, *, external_id: str | None
    ) -> Submission:
        """Stamp when it was actually handed over, and their reference for it."""
        row.submitted_at = self._clock.now()
        if external_id:
            row.external_id = external_id
        return row

    def get(self, session: Session, submission_id: uuid.UUID) -> Submission:
        row = session.get(Submission, submission_id)
        if row is None:
            raise CrosError(
                "submission not found", entity_type="submission", entity_id=str(submission_id)
            )
        return row

    def for_post(self, session: Session, post_id: uuid.UUID) -> Submission | None:
        return (
            session.execute(
                select(Submission)
                .where(Submission.post_id == post_id)
                .order_by(Submission.created_at)
            )
            .scalars()
            .first()
        )

    def for_campaign(self, session: Session, campaign_id: uuid.UUID) -> list[Submission]:
        return list(
            session.execute(
                select(Submission)
                .where(Submission.campaign_id == campaign_id)
                .order_by(Submission.created_at)
            )
            .scalars()
            .all()
        )

    def in_state(
        self, session: Session, state: SubmissionState, *, limit: int = 50
    ) -> list[Submission]:
        return list(
            session.execute(
                select(Submission)
                .where(Submission.state == state.value)
                .order_by(Submission.created_at)
                .limit(limit)
            )
            .scalars()
            .all()
        )

    @staticmethod
    def snapshot(row: Submission) -> dict[str, Any]:
        return {
            "submission_id": str(row.id),
            "campaign_id": str(row.campaign_id),
            "post_id": str(row.post_id),
            "state": row.state,
            "submitted_views": row.submitted_views,
            "external_id": row.external_id,
            "submitted_at": row.submitted_at.isoformat() if row.submitted_at else None,
        }


submission_store = SubmissionStore()
