"""Counting what needs a person, in one place two surfaces read.

The Telegram digest and the money dashboard ask the same two questions - *what
is blocked on me* and *what has failed* - and until this they would have
answered them with two copies of the same six queries. This codebase has found
that defect seven times under a different name each time ("an adapter nobody
wired", "the source registry no worker populated"), and the shape is always the
same: one rule, two implementations, and they drift.

So the queries live here, the domain types they fill live in
:mod:`cros.core.attention`, and both
:class:`~cros.control.service.ControlPlane` and the dashboard call this.

**Sessions come in, they are not made here.** Every method takes a ``Session``,
so the caller decides the transaction boundary - which matters because
:meth:`waiting` and :meth:`broken` are each a single instant by design, and a
store that opened its own connection would take that decision away.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from typing import Any, cast

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from cros.core.attention import Attention, Broken, Bucket, Waiting
from cros.core.clock import Clock, SystemClock, ensure_utc
from cros.core.domain.enums import (
    AccountHealth,
    AssetState,
    CampaignState,
    ClipState,
    PayoutState,
    PostState,
    SubmissionState,
)
from cros.infrastructure.postgres.discovery_health import discovery_health_store
from cros.infrastructure.postgres.metrics import metric_store
from cros.infrastructure.postgres.models import (
    Account,
    Asset,
    Campaign,
    Clip,
    Metric,
    Payout,
    Post,
    Submission,
)
from cros.infrastructure.postgres.runway import runway_store

#: States in which a campaign is waiting for a person, in the order an operator
#: should work through them: decide first, then act on what you decided, then
#: unblock what is stuck.
AWAITING_HUMAN: tuple[str, ...] = (
    CampaignState.RECOMMENDED,
    CampaignState.MANUAL_JOIN_REQUIRED,
    CampaignState.REVIEW_REQUIRED,
)


class AttentionStore:
    """Every human gate and every dead end, counted."""

    def __init__(self, clock: Clock | None = None) -> None:
        self._clock = clock or SystemClock()

    # --- Gates --------------------------------------------------------------

    def waiting(self, session: Session) -> Waiting:
        """Every human gate in the system, counted at one moment.

        Counts, not views: a card list caps at a limit because it has to fit on
        a phone, and a digest that said "10 clips" when there were eighteen
        would understate the backlog with the same number every time.

        One transaction, so the counts describe one instant. Six separate reads
        could produce a digest in which a clip was approved between two of them
        and appears in neither column - arithmetic an operator notices once and
        stops trusting afterwards.
        """
        return Waiting(
            campaigns=self.bucket(session, Campaign, Campaign.state.in_(AWAITING_HUMAN)),
            clips=self.bucket(session, Clip, Clip.state == ClipState.VIDEO_REVIEW_REQUIRED.value),
            channels=self.bucket(session, Clip, Clip.state == ClipState.HUMAN_APPROVED.value),
            uploads=self.bucket(session, Post, Post.state == PostState.PENDING.value),
            unreachable=self._unreachable(session),
            unmeasured=self._unmeasured(session),
        )

    # --- Faults -------------------------------------------------------------

    def broken(self, session: Session, *, watched: Collection[str] | None = None) -> Broken:
        """Everything that stopped without reaching a gate, at one moment.

        The mirror of :meth:`waiting`, and the half that was missing until
        2026-09-07: every state below ends a piece of work, and none of them
        appeared on any card or in any digest. A clip that failed QC cost money
        to render and can never be used; a payout recorded as ``MISSING`` is
        money the campaign owes and did not send. Both were things the operator
        could only find by going and looking, which is the opposite of the
        arrangement the control plane exists to provide.

        ``watched`` names the ingresses something still polls, and is passed in
        rather than worked out here: what is on a timer is a composition
        decision, and a store that reached for the settings and the worker's
        source registry to answer it would be a query layer that knows what is
        scheduled. Unset, every failing source counts - the safe direction.
        """
        return Broken(
            # Not a query over rows, unlike everything below it: a source that
            # has stopped working produces no rows, which is the whole reason
            # it needed its own record. Counted only where something still
            # polls: a health row outlives the timer that wrote it, and one
            # left behind by a poll nobody switched back on is a fault report
            # about a thing that is not running.
            sources=discovery_health_store.bucket(session, watched=watched),
            assets=self.bucket(session, Asset, Asset.state == AssetState.FAILED.value),
            # Two states, one bucket: from the operator's side a clip that
            # failed its own checks and a clip the platform refused are the
            # same sentence - work that will not become a post.
            clips=self.bucket(
                session,
                Clip,
                Clip.state.in_((ClipState.QC_FAILED.value, ClipState.PUBLISH_FAILED.value)),
            ),
            posts=self.bucket(session, Post, Post.state == PostState.FAILED.value),
            submissions=self.bucket(
                session, Submission, Submission.state == SubmissionState.REJECTED.value
            ),
            # MISSING and DISPUTED, not PARTIAL: a part-payment is a number
            # reconciliation explains, and the campaign is still paying. These
            # two are money that stopped moving.
            payouts=self.bucket(
                session,
                Payout,
                Payout.state.in_((PayoutState.MISSING.value, PayoutState.DISPUTED.value)),
            ),
            accounts=self.bucket(
                session,
                Account,
                Account.health == AccountHealth.QUARANTINE.value,
                Account.health_changed_at,
            ),
        )

    def attention(self, session: Session, *, watched: Collection[str] | None = None) -> Attention:
        """Everything at once, in one transaction: gates, faults, and runway."""
        return Attention(
            waiting=self.waiting(session),
            broken=self.broken(session, watched=watched),
            runway=runway_store.runway(session),
        )

    # --- The one query the rest are built from ------------------------------

    def bucket(
        self, session: Session, model: Any, condition: Any, moment: Any | None = None
    ) -> Bucket:
        """How many match, and since when the oldest has.

        ``state_changed_at`` rather than ``created_at``: what the operator is
        owed is how long this has been *stuck*, and a clip rendered on Monday
        that only reached review on Friday has been waiting since Friday.

        ``moment`` names the column that carries it, because one table does not
        call it ``state_changed_at``: an account's standing is ``health``, and
        the moment it changed is ``health_changed_at``. Passing the column
        rather than special-casing the model keeps this one query.
        """
        when = model.state_changed_at if moment is None else moment
        count, oldest = cast(
            "tuple[int, Any]",
            session.execute(select(func.count(), func.min(when)).where(condition)).one(),
        )
        if not count:
            return Bucket()
        # A row whose state predates the column is not "waiting since never".
        # Now is the only honest answer left: it has been waiting no time at
        # all as far as anything on file can show.
        return Bucket(count=int(count), since=ensure_utc(oldest) if oldest else self._clock.now())

    # --- The two that are not a single state --------------------------------

    def _unreachable(self, session: Session) -> Bucket:
        """Live posts the platform will show nobody.

        In Python rather than SQL, over the live posts only: the answer is the
        newest reading that *carries* an audience, which is what
        ``latest_visibility`` means, and a query that inlined a different
        version of that rule would be a second opinion on the one question
        phase 9 exists to have exactly one answer to.
        """
        stuck = [
            row
            for row in session.execute(
                select(Post).where(Post.state == PostState.LIVE.value)
            ).scalars()
            if (seen := metric_store.latest_visibility(session, row.id)) and not seen.reachable
        ]
        return self._from_rows(stuck)

    def _unmeasured(self, session: Session) -> Bucket:
        """Live posts with no view count on file, ever.

        Not "no observations": since publication records the audience by
        itself, a post can carry a reading and still have had nobody count its
        views. It is the view count that is missing, and the view count that
        nothing can be forecast without.
        """
        rows = list(
            session.execute(
                select(Post).where(
                    Post.state == PostState.LIVE.value,
                    ~select(Metric.id)
                    .where(Metric.post_id == Post.id, Metric.views.is_not(None))
                    .exists(),
                )
            ).scalars()
        )
        return self._from_rows(rows)

    def _from_rows(self, rows: list[Post]) -> Bucket:
        if not rows:
            return Bucket()
        moments = [
            ensure_utc(moment)
            for row in rows
            if (moment := row.published_at or row.state_changed_at) is not None
        ]
        return Bucket(count=len(rows), since=min(moments) if moments else self._clock.now())

    def campaign_ids_awaiting_human(self, session: Session) -> list[uuid.UUID]:
        """Which campaigns are at a gate, for a caller that needs the rows."""
        return list(
            session.execute(select(Campaign.id).where(Campaign.state.in_(AWAITING_HUMAN))).scalars()
        )


attention_store = AttentionStore()
