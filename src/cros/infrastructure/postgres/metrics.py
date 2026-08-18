"""Observations of a published post (SPEC 27, SPEC 34).

**Append-only, and that is the whole design.** A metric row is one timestamped
observation, never a mutable "current value" for a post. Reconciliation
compares what was observed, what was credited, what was submitted and what was
paid; overwrite the history and that comparison becomes impossible - and so
does the only evidence a dispute has, which is the shape of the curve before
the number changed.

Every counter is nullable on purpose. A platform that does not expose saves
records ``None``, not ``0``: zero is a measurement, ``None`` is the absence of
one, and a trend built on top of the two treated alike is wrong in a way nobody
can see afterwards.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from cros.core.measurement.history import ViewHistory, summarise
from cros.core.ports.measurement import MetricSnapshot
from cros.infrastructure.postgres.models import Metric, Post


class MetricStore:
    def record(self, session: Session, snapshot: MetricSnapshot) -> Metric:
        """Write one observation. Never updates an existing row."""
        row = Metric(
            post_id=snapshot.post_id,
            observed_at=snapshot.observed_at,
            evidence_source=snapshot.evidence_source.value,
            views=snapshot.views,
            likes=snapshot.likes,
            comments=snapshot.comments,
            shares=snapshot.shares,
            saves=snapshot.saves,
            credited_views=snapshot.credited_views,
            raw=dict(snapshot.raw),
        )
        session.add(row)
        session.flush()
        return row

    def latest_for(self, session: Session, post_id: uuid.UUID) -> Metric | None:
        return session.execute(
            select(Metric)
            .where(Metric.post_id == post_id)
            .order_by(Metric.observed_at.desc(), Metric.created_at.desc())
            .limit(1)
        ).scalar_one_or_none()

    def history_for(self, session: Session, post_id: uuid.UUID) -> list[Metric]:
        return list(
            session.execute(
                select(Metric).where(Metric.post_id == post_id).order_by(Metric.observed_at)
            )
            .scalars()
            .all()
        )

    def latest_credited_views(self, session: Session, post_id: uuid.UUID) -> int | None:
        """The most recent observation that carried a credited number.

        Not simply the latest row: credited views come from the campaign's
        dashboard and are typed in far less often than public view counts are
        read, so the newest observation frequently has none. Falling back to the
        newest one that *does* is the difference between "they credited 40k" and
        "nobody has told us", and only one of those can be reconciled.
        """
        return session.execute(
            select(Metric.credited_views)
            .where(Metric.post_id == post_id, Metric.credited_views.is_not(None))
            .order_by(Metric.observed_at.desc())
            .limit(1)
        ).scalar_one_or_none()

    def view_history(
        self,
        session: Session,
        *,
        platforms: Sequence[str] = (),
        published_before: datetime | None = None,
    ) -> ViewHistory:
        """What comparable posts actually got, one number per post.

        ``published_before`` is what stops a fresh post flattening the median:
        a clip measured two hours after publication is not evidence of what a
        clip gets, and averaging it with mature posts understates every one of
        them. The caller supplies the cutoff because "mature" is a policy
        number, not a fact about the schema.

        Comparability is deliberately coarse - same platform, mature enough.
        Anything finer (same niche, same campaign, same length) would be a claim
        about what drives views, and CROS has never measured one.
        """
        query = (
            select(Metric.post_id, Metric.views)
            .join(Post, Post.id == Metric.post_id)
            .where(Metric.views.is_not(None), Post.published_at.is_not(None))
            .order_by(Metric.observed_at.desc(), Metric.created_at.desc())
        )
        if platforms:
            query = query.where(Post.platform.in_(list(platforms)))
        if published_before is not None:
            query = query.where(Post.published_at <= published_before)

        # One row per post, newest first, deduplicated here rather than in SQL:
        # a window function would say the same thing less legibly, and a
        # personal system's metric table is small. Newest wins because a
        # platform revising a count down is a correction, not an outlier.
        seen: set[uuid.UUID] = set()
        counts: list[int] = []
        for post_id, views in session.execute(query).all():
            if post_id in seen or views is None:
                continue
            seen.add(post_id)
            counts.append(int(views))

        return summarise(counts)

    @staticmethod
    def snapshot(row: Metric) -> dict[str, Any]:
        """The row as an audit payload."""
        return {
            "metric_id": str(row.id),
            "post_id": str(row.post_id),
            "observed_at": row.observed_at.isoformat(),
            "evidence_source": row.evidence_source,
            "views": row.views,
            "credited_views": row.credited_views,
            "likes": row.likes,
            "comments": row.comments,
            "shares": row.shares,
            "saves": row.saves,
        }


metric_store = MetricStore()
