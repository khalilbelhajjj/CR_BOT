"""Storage for detected moments (SPEC 23).

Append-only in practice, and deliberately so. A moment is never updated and
never deleted: ``clips.moment_id`` points at the span a published clip was cut
from, and a moment that could be edited afterwards would make a published clip
unexplainable. Re-running the detector at a new ``detector_version`` writes a
new set beside the old one, exactly as re-scoring a campaign under a new price
table writes a new ``campaign_scores`` row.

That makes ``detector_version`` load-bearing rather than decorative: it is the
key that separates one detection run from the next. Bumping it in
``content_policy.yaml`` is what makes a re-run visible instead of a duplicate.

Times are stored as ``double precision`` because the column is ``Float``, and
converted from the exact ``Decimal`` the detector produced at exactly this
boundary and nowhere else. The audit event carries the exact strings, so the
evidence keeps full precision even where the query surface does not.

Nothing here commits. The caller's ``session_scope`` owns the transaction.
"""

from __future__ import annotations

import uuid

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from cros.core.content.models import DetectionResult
from cros.infrastructure.postgres.models import Moment


class MomentStore:
    def record(
        self,
        session: Session,
        *,
        asset_id: uuid.UUID,
        transcript_id: uuid.UUID | None,
        result: DetectionResult,
    ) -> list[Moment]:
        """Persist a detection run. Does not commit.

        Rows are inserted in ranked order, and ``id`` is a UUIDv7, so "the order
        the detector ranked them" survives without a rank column that could
        disagree with the score beside it.
        """
        rows = [
            Moment(
                asset_id=asset_id,
                transcript_id=transcript_id,
                start_s=float(moment.start_s),
                end_s=float(moment.end_s),
                score=float(moment.score),
                reason=moment.reason(),
                transcript_excerpt=moment.excerpt,
                detector_version=moment.detector_version,
            )
            for moment in result.moments
        ]
        session.add_all(rows)
        session.flush()
        return rows

    def count_for(self, session: Session, *, asset_id: uuid.UUID, detector_version: str) -> int:
        """How many moments this detector has already found in this asset.

        The idempotency check for detection. The asset state machine already
        stops a second run - ``INDEXED`` does not lead back to ``TRANSCRIBED`` -
        so this catches the other case: the same detector invoked twice through
        two different paths before either committed.
        """
        return int(
            session.execute(
                select(func.count())
                .select_from(Moment)
                .where(
                    Moment.asset_id == asset_id,
                    Moment.detector_version == detector_version,
                )
            ).scalar_one()
        )

    def for_asset(
        self,
        session: Session,
        asset_id: uuid.UUID,
        *,
        detector_version: str | None = None,
        limit: int = 50,
    ) -> list[Moment]:
        """Moments of one asset, best first.

        Ordered by score in SQL because this is a query surface rather than a
        ranking decision: the ranking was made by the detector and is already
        baked into the scores. Ties break on ``start_s`` so the order is total
        here as well.
        """
        statement = select(Moment).where(Moment.asset_id == asset_id)
        if detector_version is not None:
            statement = statement.where(Moment.detector_version == detector_version)
        return list(
            session.execute(statement.order_by(Moment.score.desc(), Moment.start_s).limit(limit))
            .scalars()
            .all()
        )

    @staticmethod
    def excerpt_of(row: Moment) -> str:
        return row.transcript_excerpt or ""

    @staticmethod
    def timecode_of(row: Moment) -> str:
        """``mm:ss-mm:ss`` for one stored row, for the CLI and the control plane."""
        return f"{_timecode(row.start_s)}-{_timecode(row.end_s)}"

    def render(self, row: Moment) -> str:
        score = "unscored" if row.score is None else f"{row.score:.3f}"
        return f"{self.timecode_of(row)}  {score}  {row.reason or ''}".rstrip()


def _timecode(seconds: float) -> str:
    total = int(seconds)
    return f"{total // 60:02d}:{total % 60:02d}"


moment_store = MomentStore()
