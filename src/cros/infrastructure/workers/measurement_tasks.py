"""What happened after publication (SPEC 27, SPEC 28, SPEC 34, M7).

M6 recorded that a clip went live. This records everything that comes back:
what the post got, what the campaign credited, what it accepted, what it paid,
and where those disagree.

    LIVE post --observe----------> a metric row (append-only, never updated)
              --submit-----------> submission SUBMITTED
              --accept/reject----> submission ACCEPTED (and a payout EXPECTED)
              --paid-------------> payout RECEIVED or PARTIAL
              --dispute----------> payout and submission DISPUTED
              --removed----------> post REMOVED, and the account quarantined

**Every number here comes from a human today**, because no platform API access
exists (open questions 2 and 4). That is why ``evidence_source`` is mandatory
on every observation and every payout: a number typed off a dashboard and a
number pulled from an API are different claims, and the dispute file has to say
which one it is (V7 correction #6).

**Nothing in this module estimates.** There is no "assume the post got roughly
what the last one got", no filling of a missing credited-views figure from the
observed one, and no reading of an unanswered submission as a rejection. The
whole point of M7 is to replace the guesses the earlier milestones refused to
make; a measurement layer that guesses would be worse than the silence it
replaces, because it would look like data.

**The kill switch does not stop any of this.** The same asymmetry publication
carries, and for a stronger reason: every fact here has *already happened* out
in the world. Refusing to write down a payment that arrived, or a takedown, or
a rejection, would not undo it - it would only make CROS's picture wrong in the
direction where a human stops being able to act on it.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from cros.core.clock import Clock, SystemClock
from cros.core.config import get_settings
from cros.core.domain.enums import (
    AccountHealth,
    EvidenceSource,
    PayoutState,
    PostState,
    PostVisibility,
    SubmissionState,
)
from cros.core.domain.events import Actor, EntityType, EventType
from cros.core.domain.rules_spec import RulesSpec
from cros.core.economics.payouts import ExpectedPayout, expected_for_post
from cros.core.errors import CrosError
from cros.core.logging import get_logger
from cros.core.measurement.cadence import (
    DEFAULT_OFFSETS_MINUTES,
    is_due,
    parse_offsets,
)
from cros.core.measurement.reconciliation import (
    DEFAULT_TOLERANCE,
    PostOutcome,
    Reconciliation,
    reconcile,
)
from cros.core.ports.measurement import MetricSnapshot, MetricsProvider
from cros.core.ports.usage import Money
from cros.core.services.idempotency import expected_payout_key, submission_key
from cros.infrastructure.postgres.accounts import account_store
from cros.infrastructure.postgres.audit import audit_log
from cros.infrastructure.postgres.campaign_rules import campaign_rules_store
from cros.infrastructure.postgres.metrics import metric_store
from cros.infrastructure.postgres.models import (
    Campaign,
    Metric,
    Payout,
    Post,
    Submission,
)
from cros.infrastructure.postgres.payouts import payout_store
from cros.infrastructure.postgres.posts import post_store
from cros.infrastructure.postgres.session import session_scope
from cros.infrastructure.postgres.submissions import submission_store
from cros.infrastructure.postgres.transitions import transition_service
from cros.infrastructure.workers.celery_app import celery_app

logger = get_logger(__name__)

#: Who an automatic observation is recorded as. Distinct from a human's
#: entry on purpose: the audit trail should say which numbers were read by
#: a machine from an API and which were typed by a person off a screen.
_AUTOMATIC = Actor.system("metrics_collector")

_clock: Clock = SystemClock()


# =============================================================================
# 1. Observations
# =============================================================================


def record_observation(
    post_id: uuid.UUID,
    *,
    actor: Actor,
    evidence_source: EvidenceSource,
    observed_at: datetime | None = None,
    views: int | None = None,
    likes: int | None = None,
    comments: int | None = None,
    shares: int | None = None,
    saves: int | None = None,
    credited_views: int | None = None,
    visibility: PostVisibility | None = None,
    raw: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Write down what a post shows right now.

    At least one counter **or an audience** is required. An observation with
    nothing in it is not a measurement of a quiet post - it is a person having
    opened the app and typed nothing, and recording it would put a row into the
    history that lowers every median computed from it.

    An audience on its own does count, and that is not a loosening of the rule
    but the same rule applied honestly: "YouTube says this is private" is a
    fact read off the platform, it is the fact that decides whether any counter
    on this post means anything, and it is what a publication has to report
    before a single view exists.
    """
    if all(
        value is None
        for value in (views, likes, comments, shares, saves, credited_views, visibility)
    ):
        raise CrosError(
            "an observation needs at least one number, or the audience; an empty "
            "one is not a measurement of a quiet post",
            entity_type="post",
            entity_id=str(post_id),
        )

    at = observed_at or _clock.now()

    with session_scope() as session:
        post = post_store.get(session, post_id)
        _require_live(post)
        previous_visibility = metric_store.latest_visibility(session, post_id)
        if post.published_at is not None and at < post.published_at:
            raise CrosError(
                "an observation cannot predate the post it observes",
                entity_type="post",
                entity_id=str(post_id),
                observed_at=at.isoformat(),
                published_at=post.published_at.isoformat(),
            )

        row = metric_store.record(
            session,
            MetricSnapshot(
                post_id=post_id,
                observed_at=at,
                evidence_source=evidence_source,
                views=views,
                likes=likes,
                comments=comments,
                shares=shares,
                saves=saves,
                credited_views=credited_views,
                # The fact that says what the counters *mean*. It used to live
                # only in ``raw`` below, described there as how a reader finds
                # out months later that a post with five views was private -
                # which is exactly what happened, and months later is too late
                # for a median that was already using the five.
                visibility=visibility,
                # What the source said, kept verbatim, including the word it
                # used for the audience. A vocabulary CROS does not recognise
                # is findable here rather than lost.
                raw=raw or {},
            ),
        )
        audit_log.record(
            session,
            event_type=EventType.METRIC_RECORDED,
            entity_type=EntityType.METRIC,
            entity_id=row.id,
            actor=actor,
            reason=f"Observed on {post.platform} from {evidence_source.value}.",
            input_={"post_id": str(post_id)},
            output=metric_store.snapshot(row),
        )
        _record_visibility_change(
            session,
            post=post,
            was=previous_visibility,
            became=visibility,
            actor=actor,
        )
        snapshot = metric_store.snapshot(row)

    logger.info("measurement.observed", post_id=str(post_id), views=views)
    return snapshot


def _record_visibility_change(
    session: Session,
    *,
    post: Post,
    was: PostVisibility | None,
    became: PostVisibility | None,
    actor: Actor,
) -> None:
    """Write an event when *reachability* changed, not whenever the word did.

    The event exists to carry one fact to a person: whether anybody can watch
    this post. So ``public`` to ``unlisted`` is silent - both are watchable and
    nothing downstream decides differently - while either to ``private`` is
    not. Silent too: a source that reports no audience at all (a human typing a
    view count off a screen is not asserting one), an unchanged answer, and a
    first reading that is reachable, because "the post we just published is
    public" is not news and an event per sweep would bury the one that is.
    """
    if became is None or became is was:
        return
    if became.reachable and (was is None or was.reachable):
        return

    reachable = became.reachable
    audit_log.record(
        session,
        event_type=(EventType.POST_REACHABLE_AGAIN if reachable else EventType.POST_NOT_REACHABLE),
        entity_type=EntityType.POST,
        entity_id=post.id,
        actor=actor,
        reason=(
            f"{post.platform} now says this post is {became.value.lower()}."
            if reachable
            else (
                f"{post.platform} says this post is {became.value.lower()}: nobody "
                "but its owner can watch it, so its view count is evidence about "
                "nothing and is excluded from the history until that changes."
            )
        ),
        input_={"post_id": str(post.id), "was": was.value if was else None},
        output={"visibility": became.value, "url": post.url},
    )
    logger.warning(
        "measurement.visibility_changed",
        post_id=str(post.id),
        was=was.value if was else None,
        now=became.value,
    )


def record_removal(post_id: uuid.UUID, *, reason: str, actor: Actor) -> dict[str, Any]:
    """The platform took it down - and the channel is no longer above suspicion.

    Quarantining the account is automatic and is the one place this module
    decides something. A takedown is the platform acting on this channel, which
    is exactly the evidence ``AccountHealth.QUARANTINE`` exists to represent;
    leaving the account HEALTHY until a human gets round to it would keep
    allocating work to a channel that is already in trouble. It is reversible
    by hand (``cli.accounts --health``), which is the right asymmetry: the
    system may stop trusting a channel on its own, and only a person may start
    again.
    """
    if not reason.strip():
        raise CrosError(
            "a takedown needs a reason; it is what the quarantine will be read against",
            entity_type="post",
            entity_id=str(post_id),
        )

    with session_scope() as session:
        post = post_store.get(session, post_id)
        _require_live(post)

        transition_service.transition(
            session,
            entity_type="post",
            entity_id=post_id,
            to_state=PostState.REMOVED,
            expected_from=PostState.LIVE,
            actor=actor,
            reason=reason,
            event_type=EventType.STATE_TRANSITIONED,
            output=post_store.snapshot(post),
        )
        account_store.set_health(
            session,
            post.account_id,
            health=AccountHealth.QUARANTINE,
            reason=f"A post was removed from {post.platform}: {reason}",
            actor=Actor.system("measurement"),
        )
        audit_log.record(
            session,
            event_type=EventType.ACCOUNT_QUARANTINED,
            entity_type=EntityType.ACCOUNT,
            entity_id=post.account_id,
            actor=Actor.system("measurement"),
            reason=f"Automatic: a post on this channel was removed. {reason}",
            input_={"post_id": str(post_id)},
        )
        account_id = post.account_id

    logger.info("measurement.removed", post_id=str(post_id), account_id=str(account_id))
    return {
        "post_id": str(post_id),
        "account_id": str(account_id),
        "state": PostState.REMOVED.value,
        "account_health": AccountHealth.QUARANTINE.value,
    }


# =============================================================================
# 2. Submissions
# =============================================================================


def submit_post(
    post_id: uuid.UUID,
    *,
    actor: Actor,
    submitted_views: int | None = None,
    external_id: str | None = None,
) -> dict[str, Any]:
    """Record that this post was claimed to the campaign for payment.

    Idempotent on (campaign, post): submitting twice is how a creator annoys a
    campaign, and a retried task must not do it. ``submitted_views`` is stored
    as claimed and never refreshed - the post keeps growing, and a dispute
    argues about the number that was on the claim form.
    """
    with session_scope() as session:
        post = post_store.get(session, post_id)
        _require_live(post)
        if post.campaign_id is None:
            raise CrosError(
                "this post belongs to no campaign, so there is nobody to submit it to",
                entity_type="post",
                entity_id=str(post_id),
                remediation="a clip cut from your own asset is published, not submitted",
            )

        key = submission_key(post.campaign_id, post_id)
        existing = submission_store.find_by_key(session, key)
        if existing is not None:
            logger.info(
                "measurement.already_submitted",
                post_id=str(post_id),
                submission_id=str(existing.id),
            )
            return submission_store.snapshot(existing)

        row, _created = submission_store.create(
            session,
            campaign_id=post.campaign_id,
            post_id=post_id,
            submitted_views=submitted_views,
            external_id=external_id,
            idempotency_key=key,
            reason="Claimed to the campaign by the operator.",
        )
        submission_store.mark_submitted(session, row, external_id=external_id)
        transition_service.transition(
            session,
            entity_type="submission",
            entity_id=row.id,
            to_state=SubmissionState.SUBMITTED,
            expected_from=SubmissionState.PENDING,
            actor=actor,
            reason=(
                "Submitted to the campaign"
                + (f" claiming {submitted_views} views." if submitted_views else ".")
            ),
            event_type=EventType.SUBMISSION_RECORDED,
            output=submission_store.snapshot(row),
        )
        snapshot = submission_store.snapshot(row)

    logger.info(
        "measurement.submitted",
        post_id=str(post_id),
        submission_id=snapshot["submission_id"],
    )
    return snapshot


def record_submission_outcome(
    submission_id: uuid.UUID,
    *,
    accepted: bool,
    reason: str,
    actor: Actor,
    credited_views: int | None = None,
) -> dict[str, Any]:
    """What the campaign said back, and - if it accepted - what it now owes.

    The expectation is computed here rather than when the money arrives,
    because it has to exist *before* the money to be able to say the money
    never came. A brief CROS cannot price produces no expectation and says why;
    reconciliation reports that as unverifiable rather than as a shortfall.
    """
    if not reason.strip():
        raise CrosError(
            "an outcome needs a reason; a bare ACCEPTED or REJECTED records nothing "
            "about why the campaign said it",
            entity_type="submission",
            entity_id=str(submission_id),
        )

    with session_scope() as session:
        submission = submission_store.get(session, submission_id)
        target = SubmissionState.ACCEPTED if accepted else SubmissionState.REJECTED
        transition_service.transition(
            session,
            entity_type="submission",
            entity_id=submission_id,
            to_state=target,
            expected_from=SubmissionState(submission.state),
            actor=actor,
            reason=reason,
            event_type=EventType.SUBMISSION_RECORDED,
            output=submission_store.snapshot(submission),
        )

        payout_id: str | None = None
        expected_note: str | None = None
        if accepted:
            expected = _expected_for(session, submission, credited_views)
            if expected.is_quantified and expected.amount is not None:
                row, _created = payout_store.create_expected(
                    session,
                    campaign_id=submission.campaign_id,
                    submission_id=submission.id,
                    expected=expected.amount,
                    evidence_source=EvidenceSource.HUMAN_ENTRY,
                    idempotency_key=expected_payout_key(submission.id),
                )
                payout_id = str(row.id)
                audit_log.record(
                    session,
                    event_type=EventType.PAYOUT_RECORDED,
                    entity_type=EntityType.PAYOUT,
                    entity_id=row.id,
                    actor=Actor.system("measurement"),
                    reason=(
                        f"The brief's own terms price this submission at "
                        f"{expected.amount.display()}."
                    ),
                    input_={"credited_views": credited_views},
                    output=payout_store.snapshot(row),
                )
            else:
                expected_note = expected.reason

        result = {
            "submission_id": str(submission_id),
            "state": target.value,
            "payout_id": payout_id,
            "unpriceable_because": expected_note,
        }

    logger.info(
        "measurement.submission_outcome",
        submission_id=str(submission_id),
        state=target.value,
        payout_id=payout_id,
    )
    return result


# =============================================================================
# 3. Money
# =============================================================================


def record_payment(
    payout_id: uuid.UUID,
    *,
    amount: Money,
    actor: Actor,
    evidence_source: EvidenceSource = EvidenceSource.HUMAN_ENTRY,
    external_id: str | None = None,
    tolerance: Decimal = DEFAULT_TOLERANCE,
) -> dict[str, Any]:
    """Money arrived. Whether it is all of it is arithmetic, not a judgement.

    ``PARTIAL`` rather than ``RECEIVED`` whenever the amount falls short of the
    expectation by more than a rounding tolerance - and the row keeps both
    numbers, so the gap survives for the dispute rather than being resolved
    into a state name.
    """
    if amount.amount < 0:
        raise CrosError(
            "a payment cannot be negative; a reversal is a dispute, not a payout",
            entity_type="payout",
            entity_id=str(payout_id),
        )

    with session_scope() as session:
        row = payout_store.get(session, payout_id)
        _require_payout_state(row, {PayoutState.EXPECTED, PayoutState.PARTIAL, PayoutState.MISSING})

        expected = payout_store.expected_of(row)
        payout_store.record_receipt(
            session,
            row,
            amount=amount,
            evidence_source=evidence_source,
            external_id=external_id,
        )

        short = expected is not None and (expected.amount - amount.amount) > tolerance
        target = PayoutState.PARTIAL if short else PayoutState.RECEIVED
        transition_service.transition(
            session,
            entity_type="payout",
            entity_id=payout_id,
            to_state=target,
            expected_from=PayoutState(row.state),
            actor=actor,
            reason=(
                f"Received {amount.display()}"
                + (f" against {expected.display()} expected." if expected else ".")
            ),
            event_type=EventType.PAYOUT_RECORDED,
            output=payout_store.snapshot(row),
        )
        snapshot = payout_store.snapshot(row)
        snapshot["state"] = target.value

    logger.info("measurement.paid", payout_id=str(payout_id), state=target.value)
    return snapshot


def record_missing_payment(payout_id: uuid.UUID, *, reason: str, actor: Actor) -> dict[str, Any]:
    """The wait is over and nothing came.

    A separate verb from a zero payment on purpose: "they paid 0.00" and "the
    payment window closed with nothing in it" are different claims, and only the
    second one is grounds for anything.
    """
    if not reason.strip():
        raise CrosError(
            "say why it is considered missing - the brief's payment window, a "
            "statement that skipped it - because that sentence is the dispute",
            entity_type="payout",
            entity_id=str(payout_id),
        )

    with session_scope() as session:
        row = payout_store.get(session, payout_id)
        _require_payout_state(row, {PayoutState.EXPECTED})
        transition_service.transition(
            session,
            entity_type="payout",
            entity_id=payout_id,
            to_state=PayoutState.MISSING,
            expected_from=PayoutState.EXPECTED,
            actor=actor,
            reason=reason,
            event_type=EventType.PAYOUT_RECORDED,
            output=payout_store.snapshot(row),
        )
        snapshot = payout_store.snapshot(row)
        snapshot["state"] = PayoutState.MISSING.value

    logger.info("measurement.payment_missing", payout_id=str(payout_id))
    return snapshot


def open_dispute(payout_id: uuid.UUID, *, reason: str, actor: Actor) -> dict[str, Any]:
    """Contest what was paid, and mark the submission it belongs to as contested.

    Both rows move, because a dispute that lived only on the payout would leave
    the submission reading ACCEPTED - which is what the campaign said, and no
    longer what CROS accepts.
    """
    if not reason.strip():
        raise CrosError(
            "a dispute needs its argument written down; it is the whole artefact",
            entity_type="payout",
            entity_id=str(payout_id),
        )

    with session_scope() as session:
        row = payout_store.get(session, payout_id)
        transition_service.transition(
            session,
            entity_type="payout",
            entity_id=payout_id,
            to_state=PayoutState.DISPUTED,
            expected_from=PayoutState(row.state),
            actor=actor,
            reason=reason,
            event_type=EventType.DISPUTE_CREATED,
            output=payout_store.snapshot(row),
        )

        submission_id: str | None = None
        if row.submission_id is not None:
            submission = submission_store.get(session, row.submission_id)
            if submission.state != SubmissionState.DISPUTED.value:
                transition_service.transition(
                    session,
                    entity_type="submission",
                    entity_id=submission.id,
                    to_state=SubmissionState.DISPUTED,
                    expected_from=SubmissionState(submission.state),
                    actor=actor,
                    reason=f"The payout for it is disputed: {reason}",
                    event_type=EventType.DISPUTE_CREATED,
                )
            submission_id = str(submission.id)

    logger.info("measurement.disputed", payout_id=str(payout_id))
    return {
        "payout_id": str(payout_id),
        "submission_id": submission_id,
        "state": PayoutState.DISPUTED.value,
    }


# =============================================================================
# 4. Reconciliation - reads everything, changes nothing
# =============================================================================


def reconcile_campaign(campaign_id: uuid.UUID, *, now: datetime | None = None) -> Reconciliation:
    """Compare what was owed with what arrived, for every post of a campaign.

    Read-only by design. It opens no dispute and chases nobody: a report that
    acted on its own findings would be a system deciding to accuse a
    counterparty, and that is a person's decision made from the evidence this
    assembles.

    An id that names no campaign is **refused**, not reported on. Every number
    in this report would be zero and every one of them would be true of nothing,
    so "expected 0.00, received 0.00, nothing to report" reads as an all-clear
    for a campaign that is fine - which is exactly what a mistyped id, or a post
    id passed where a campaign id belongs, must not produce.
    """
    at = now or _clock.now()

    with session_scope() as session:
        if session.get(Campaign, campaign_id) is None:
            raise CrosError(
                "no campaign with that id",
                remediation=(
                    "Reconciliation is per campaign. A post id is not one: "
                    "python -m cros.cli.measure --live lists posts with their campaigns."
                ),
                entity_type="campaign",
                entity_id=str(campaign_id),
            )
        rules = _rules_for(session, campaign_id)
        outcomes: list[PostOutcome] = []

        for post in _posts_of(session, campaign_id):
            submission = submission_store.for_post(session, post.id)
            latest = metric_store.latest_for(session, post.id)
            credited = metric_store.latest_credited_views(session, post.id)
            paid: Money | None = None
            expected: ExpectedPayout

            if submission is not None:
                payout = payout_store.for_submission(session, submission.id)
                if payout is not None and payout.received_at is not None:
                    paid = payout_store.money_of(payout)

            if rules is None:
                expected = ExpectedPayout(None, "no parsed brief is on file for this campaign")
            else:
                expected = expected_for_post(
                    rules.payout,
                    credited_views=credited,
                    accepted=None
                    if submission is None
                    else submission.state == SubmissionState.ACCEPTED.value,
                )

            outcomes.append(
                PostOutcome(
                    post_id=post.id,
                    platform=post.platform,
                    published_at=post.published_at,
                    expected=expected,
                    observed_views=None if latest is None else latest.views,
                    credited_views=credited,
                    submission_state=None
                    if submission is None
                    else SubmissionState(submission.state),
                    submitted_views=None if submission is None else submission.submitted_views,
                    paid=paid,
                    payment_delay_days=None if rules is None else rules.payout.payment_delay_days,
                )
            )

        currency = "USD" if rules is None else rules.payout.currency
        result = reconcile(campaign_id, tuple(outcomes), now=at, currency=currency)

        audit_log.record(
            session,
            event_type=EventType.RECONCILIATION_RUN,
            entity_type=EntityType.CAMPAIGN,
            entity_id=campaign_id,
            actor=Actor.system("measurement"),
            reason=(
                f"Reconciled {len(outcomes)} post(s): {result.expected_total.display()} "
                f"expected, {result.paid_total.display()} received."
            ),
            decision={
                "actions": len(result.actions),
                "unverifiable_posts": result.unverifiable_posts,
            },
            output={
                "expected_total": str(result.expected_total.amount),
                "paid_total": str(result.paid_total.amount),
                "findings": [f.code for f in result.findings],
            },
        )

    logger.info(
        "measurement.reconciled",
        campaign_id=str(campaign_id),
        expected=str(result.expected_total.amount),
        paid=str(result.paid_total.amount),
        actions=len(result.actions),
    )
    return result


# =============================================================================
# Helpers
# =============================================================================


def _posts_of(session: Session, campaign_id: uuid.UUID) -> list[Post]:
    from sqlalchemy import select

    return list(
        session.execute(
            select(Post)
            .where(Post.campaign_id == campaign_id, Post.published_at.is_not(None))
            .order_by(Post.published_at)
        )
        .scalars()
        .all()
    )


def _rules_for(session: Session, campaign_id: uuid.UUID) -> RulesSpec | None:
    row = campaign_rules_store.current(session, campaign_id)
    if row is None:
        return None
    return campaign_rules_store.spec_of(row)


def _expected_for(
    session: Session, submission: Submission, credited_views: int | None
) -> ExpectedPayout:
    """Price one accepted submission from the brief that governs it.

    Credited views are taken from the argument first and from the recorded
    observations second: the operator reading a dashboard *now* knows something
    the table does not yet, and the table is the fallback rather than the
    authority.
    """
    rules = _rules_for(session, submission.campaign_id)
    if rules is None:
        return ExpectedPayout(None, "no parsed brief is on file for this campaign")

    views = credited_views
    if views is None:
        views = metric_store.latest_credited_views(session, submission.post_id)

    return expected_for_post(rules.payout, credited_views=views, accepted=True)


def _require_live(post: Post) -> None:
    if post.state != PostState.LIVE.value:
        raise CrosError(
            "this post is not live, so there is nothing to measure yet",
            entity_type="post",
            entity_id=str(post.id),
            expected=PostState.LIVE.value,
            actual=post.state,
            remediation="confirm the publication first: cros.cli.publish --confirm",
        )


def _require_payout_state(row: Payout, allowed: set[PayoutState]) -> None:
    if PayoutState(row.state) not in allowed:
        raise CrosError(
            "the payout is not in a state where that can be recorded",
            entity_type="payout",
            entity_id=str(row.id),
            expected=sorted(state.value for state in allowed),
            actual=row.state,
        )


def utc_now() -> datetime:
    """Exposed for the CLI, which stamps observations the operator does not date."""
    return datetime.now(UTC)


__all__ = [
    "open_dispute",
    "reconcile_campaign",
    "record_missing_payment",
    "record_observation",
    "record_payment",
    "record_removal",
    "record_submission_outcome",
    "submit_post",
    "utc_now",
]


# =============================================================================
# Automatic collection
# =============================================================================

#: The fallback per platform: what measures an account with no credential of
#: its own. Absent, a platform's posts are simply not swept - the honest
#: behaviour, because the alternative is a refusal logged per post per hour.
_metrics_providers: dict[str, MetricsProvider] = {}

#: One collector per *account*, for the accounts that have a credential.
#:
#: **A token reads its own account's posts and nothing else.** Instagram's
#: insights endpoint answers for media the token owns; TikTok's video query
#: returns the authorised creator's videos. So a process-wide collector asked
#: about a second account's post does not return a wrong number - it returns
#: nothing, and the post silently stops being measured while the sweep reports
#: success. That is worse than an error, because there is nothing to see.
_account_metrics: dict[uuid.UUID, MetricsProvider] = {}


def configure_metrics(*providers: MetricsProvider) -> None:
    """Declare which platforms can be measured without a human.

    One provider per platform, last registration wins - the fallback for every
    account that has not had its own credential wired.
    """
    for provider in providers:
        _metrics_providers[provider.platform] = provider


def configure_account_metrics(account_id: uuid.UUID, provider: MetricsProvider) -> None:
    """Register the collector holding *this account's* credential."""
    _account_metrics[account_id] = provider


def reset_metrics_providers() -> None:
    _metrics_providers.clear()
    _account_metrics.clear()


def _metrics_for(platform: str, account_id: uuid.UUID) -> MetricsProvider | None:
    """The collector for this account, or the platform's fallback, or nothing."""
    return _account_metrics.get(account_id) or _metrics_providers.get(platform)


def collect_metrics(*, now: datetime | None = None) -> dict[str, Any]:
    """Measure every live post that is due, on the platforms that allow it.

    **The whole point of Phase 2**, and the reason the ``metrics`` table held
    one row after three publications: nothing had ever read a number by itself.

    Three properties, each of which is a way this could otherwise corrupt the
    record it exists to build:

    * **Due-ness is decided from the observations themselves**
      (:mod:`cros.core.measurement.cadence`), not from a cursor. The record is
      the source of truth about what has been recorded.
    * **A catch-up records one observation, not nine.** A post published a week
      ago on a machine that was off does not get a week of manufactured
      history; it gets what it looks like now.
    * **A platform with no automatic provider is skipped silently.** TikTok and
      Instagram expose nothing to an ordinary account, and a sweep that logged
      that hourly would bury the failures that matter.
    """
    at = now or _clock.now()
    offsets = _measurement_offsets()

    with session_scope() as session:
        due = _due_posts(session, at=at, offsets=offsets)

    if not due:
        logger.info("metrics.sweep_idle", platforms=sorted(_metrics_providers))
        return {"due": 0, "observed": 0, "failed": 0, "platforms": {}}

    observed = 0
    failed = 0
    per_platform: dict[str, int] = {}
    # Grouped by account as well as platform, because a token reads its own
    # account's posts and nothing else. One collector asked about a second
    # account's post returns nothing rather than a wrong number, and the post
    # would drop out of measurement while the sweep went on reporting success.
    for (platform, account_id), posts in due.items():
        provider = _metrics_for(platform, account_id)
        if provider is None or not provider.supports_automatic_collection():
            continue
        try:
            snapshots = _snapshots_from(provider, posts)
        except CrosError as exc:
            # One account being unavailable must not lose the others. The posts
            # stay due and the next sweep tries again.
            failed += len(posts)
            logger.warning(
                "metrics.account_failed",
                platform=platform,
                account_id=str(account_id),
                posts=len(posts),
                error=str(exc),
            )
            continue

        for snapshot in snapshots:
            try:
                _store_snapshot(snapshot)
                observed += 1
            except CrosError as exc:
                failed += 1
                logger.warning(
                    "metrics.observation_rejected",
                    post_id=str(snapshot.post_id),
                    error=str(exc),
                )
        per_platform[platform] = per_platform.get(platform, 0) + len(snapshots)

    logger.info(
        "metrics.sweep_done",
        due=sum(len(posts) for posts in due.values()),
        observed=observed,
        failed=failed,
    )
    return {
        "due": sum(len(posts) for posts in due.values()),
        "observed": observed,
        "failed": failed,
        "platforms": per_platform,
    }


def _due_posts(
    session: Session, *, at: datetime, offsets: tuple[int, ...]
) -> dict[tuple[str, uuid.UUID], list[tuple[uuid.UUID, str]]]:
    """Live posts whose next measurement moment has passed, by account.

    Keyed by ``(platform, account_id)`` rather than by platform alone: the
    platform picks the fallback collector and the account picks the credential,
    and with more than one account linked those are different questions.
    """
    rows = (
        session.execute(
            select(Post).where(Post.state == PostState.LIVE.value).order_by(Post.published_at)
        )
        .scalars()
        .all()
    )

    due: dict[tuple[str, uuid.UUID], list[tuple[uuid.UUID, str]]] = {}
    for post in rows:
        if not post.external_post_id or post.published_at is None:
            continue
        observed = [
            row.observed_at
            for row in session.execute(select(Metric).where(Metric.post_id == post.id)).scalars()
        ]
        if not is_due(
            published_at=post.published_at,
            now=at,
            observed_at=observed,
            offsets_minutes=offsets,
        ):
            continue
        due.setdefault((post.platform, post.account_id), []).append(
            (post.id, post.external_post_id)
        )
    return due


def _snapshots_from(
    provider: MetricsProvider, posts: list[tuple[uuid.UUID, str]]
) -> list[MetricSnapshot]:
    """Ask the provider for every due post, in as few calls as it supports."""
    batch = getattr(provider, "fetch_many", None)
    if callable(batch):
        return list(batch(posts).result)
    return [provider.fetch(post_id, external).result for post_id, external in posts]


def _store_snapshot(snapshot: MetricSnapshot) -> None:
    """Write one observation through the same door a human's goes through.

    Deliberately ``record_observation`` rather than a direct insert: it is what
    validates that the post is live, that the observation does not predate it,
    and that at least one counter is present. An automatic source gets no
    exemption from the checks a typed number gets.
    """
    record_observation(
        snapshot.post_id,
        actor=_AUTOMATIC,
        evidence_source=snapshot.evidence_source,
        observed_at=snapshot.observed_at,
        views=snapshot.views,
        likes=snapshot.likes,
        comments=snapshot.comments,
        shares=snapshot.shares,
        saves=snapshot.saves,
        credited_views=snapshot.credited_views,
        visibility=snapshot.visibility,
        raw=dict(snapshot.raw),
    )


def _measurement_offsets() -> tuple[int, ...]:
    raw = get_settings().measurement_offsets_minutes.strip()
    if not raw:
        return DEFAULT_OFFSETS_MINUTES
    try:
        return parse_offsets(raw)
    except ValueError as exc:
        # A bad schedule falls back to the default rather than stopping the
        # sweep: the alternative is a typo silently ending all measurement.
        logger.warning("metrics.bad_schedule", error=str(exc), using="default offsets")
        return DEFAULT_OFFSETS_MINUTES


@celery_app.task(name="cros.default.collect_metrics")
def collect_metrics_task() -> dict[str, Any]:
    """Not a critical task: reading a public counter changes nothing.

    The kill switch stops work that acts on the world. Measuring what already
    happened is exactly what an operator still wants while everything else is
    stopped - it is how they find out whether stopping was the right call.
    """
    return collect_metrics()
