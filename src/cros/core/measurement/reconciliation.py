"""Reconciliation: what was owed against what arrived (SPEC 28, SPEC 34, M7).

Pure. Given what CROS observed, what the campaign platform credited, what was
submitted and what was paid, this says where those four numbers disagree - and
nothing else. It opens no dispute, sends no message and writes no row, because
every one of those is a decision a person makes from what this returns.

**The four numbers are four different claims and are never conflated:**

* *observed views* - what the post shows publicly, measured by us. Evidence.
* *credited views* - what the campaign's dashboard says it will pay for. The
  basis of the money, and usually smaller (V7 correction #6).
* *submitted views* - what was claimed at submission time, which ages the
  moment the post keeps growing.
* *paid* - money that actually arrived.

A gap between the first two is normal and reported as a note; a gap between
what the brief owes and what arrived is the finding worth a person's evening.

**Silence is never read as zero.** A post nobody has measured, a brief that
states no rate, a submission still awaiting a verdict: each produces a finding
that says the question cannot be answered yet, and is excluded from the totals.
A reconciliation that quietly counted unknowns as zeros would produce a
shortfall report that is indistinguishable from a real one.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Final
from uuid import UUID

from cros.core.domain.enums import SubmissionState
from cros.core.economics.payouts import ExpectedPayout
from cros.core.ports.usage import Money

#: Money differences at or below this are rounding, not a discrepancy. A
#: per-thousand-views rate produces fractions of a cent that neither side of a
#: payment rounds the same way, and a "shortfall" of 0.004 is noise that would
#: teach an operator to ignore the report.
DEFAULT_TOLERANCE: Final[Decimal] = Decimal("0.01")

#: How long a post may sit live and unsubmitted before it is worth mentioning.
#: A campaign is not paid for work nobody claimed.
DEFAULT_SUBMISSION_GRACE_DAYS: Final[int] = 3


class Severity(StrEnum):
    """What the reader is supposed to do about a finding."""

    #: Nothing. The numbers agree.
    OK = "OK"
    #: Worth knowing, no action implied.
    NOTE = "NOTE"
    #: A person has to do something: chase, submit, or dispute.
    ACTION = "ACTION"
    #: The question cannot be answered from what is recorded.
    UNVERIFIABLE = "UNVERIFIABLE"


@dataclass(frozen=True, slots=True)
class PostOutcome:
    """Everything known about one published post, as facts rather than opinions."""

    post_id: UUID
    platform: str
    published_at: datetime | None
    expected: ExpectedPayout
    observed_views: int | None = None
    credited_views: int | None = None
    submission_state: SubmissionState | None = None
    submitted_views: int | None = None
    paid: Money | None = None
    #: The brief's stated wait before money is due, if it states one.
    payment_delay_days: int | None = None


@dataclass(frozen=True, slots=True)
class Finding:
    """One disagreement, named so it can be counted and searched for."""

    code: str
    severity: Severity
    post_id: UUID
    summary: str
    detail: str
    #: Filled only where both sides of the comparison are known.
    delta: Money | None = None


@dataclass(frozen=True, slots=True)
class Reconciliation:
    """The whole campaign, and what it adds up to.

    The totals cover only the posts that could be priced *and* answered. That
    is the point of keeping ``unverifiable`` separate: "we are owed 40.00" and
    "we are owed 40.00 plus six posts nobody can price" are different sentences,
    and only the second one is true.
    """

    campaign_id: UUID
    at: datetime
    expected_total: Money
    paid_total: Money
    findings: tuple[Finding, ...] = ()
    priced_posts: int = 0
    unverifiable_posts: int = 0
    #: Every published post looked at, including the ones that are neither
    #: priced nor unverifiable - a post that is live and still inside its
    #: submission grace period is both, correctly, uncounted. Without this the
    #: caller cannot tell "no posts" from "posts, nothing to say yet", and the
    #: report said the first while the second was true.
    posts: int = 0

    @property
    def difference(self) -> Money:
        """Positive means money is outstanding."""
        return self.expected_total - self.paid_total

    @property
    def actions(self) -> tuple[Finding, ...]:
        return tuple(f for f in self.findings if f.severity is Severity.ACTION)

    @property
    def is_settled(self) -> bool:
        """Every priced post agrees, and nothing is waiting on an answer."""
        return not self.actions and self.unverifiable_posts == 0


@dataclass
class _Totals:
    expected: Money
    paid: Money
    priced: int = 0
    unverifiable: int = 0
    findings: list[Finding] = field(default_factory=list)


def reconcile(
    campaign_id: UUID,
    outcomes: tuple[PostOutcome, ...],
    *,
    now: datetime,
    currency: str = "USD",
    tolerance: Decimal = DEFAULT_TOLERANCE,
    submission_grace_days: int = DEFAULT_SUBMISSION_GRACE_DAYS,
) -> Reconciliation:
    """Compare, post by post. Same inputs, same answer, always."""
    totals = _Totals(expected=Money.zero(currency), paid=Money.zero(currency))

    for outcome in outcomes:
        _one_post(outcome, totals, now, tolerance, submission_grace_days)

    return Reconciliation(
        campaign_id=campaign_id,
        at=now,
        expected_total=totals.expected,
        paid_total=totals.paid,
        findings=tuple(totals.findings),
        priced_posts=totals.priced,
        unverifiable_posts=totals.unverifiable,
        posts=len(outcomes),
    )


def _one_post(
    outcome: PostOutcome,
    totals: _Totals,
    now: datetime,
    tolerance: Decimal,
    grace_days: int,
) -> None:
    _view_notes(outcome, totals)

    if outcome.submission_state is None:
        _unsubmitted(outcome, totals, now, grace_days)
        return

    if outcome.submission_state is SubmissionState.REJECTED:
        totals.findings.append(
            Finding(
                code="submission_rejected",
                severity=Severity.NOTE,
                post_id=outcome.post_id,
                summary="The campaign rejected this submission",
                detail=(
                    "Nothing is owed for it unless the rejection is contested. "
                    "Recorded so the acceptance rate this campaign actually has "
                    "is measured rather than assumed."
                ),
            )
        )
        return

    if outcome.submission_state in (SubmissionState.PENDING, SubmissionState.SUBMITTED):
        totals.findings.append(
            Finding(
                code="awaiting_verdict",
                severity=Severity.NOTE,
                post_id=outcome.post_id,
                summary="Submitted, no answer yet",
                detail="The campaign has not accepted or rejected it, so nothing is due.",
            )
        )
        return

    if not outcome.expected.is_quantified:
        totals.unverifiable += 1
        totals.findings.append(
            Finding(
                code="unquantifiable",
                severity=Severity.UNVERIFIABLE,
                post_id=outcome.post_id,
                summary="This post cannot be priced",
                detail=(
                    f"{outcome.expected.reason}. "
                    + (
                        f"{outcome.paid.display()} was received against it. "
                        if outcome.paid is not None
                        else "Nothing has been paid against it. "
                    )
                    + "Either way it is left out of the totals rather than compared "
                    "with a number nobody can derive from the brief - which is why "
                    "the count of unverifiable posts is reported beside them."
                ),
            )
        )
        return

    _compare_money(outcome, totals, tolerance)


def _view_notes(outcome: PostOutcome, totals: _Totals) -> None:
    """The gap between what we saw and what the campaign credits."""
    if outcome.observed_views is None or outcome.credited_views is None:
        return
    if outcome.credited_views >= outcome.observed_views:
        return

    shortfall = outcome.observed_views - outcome.credited_views
    share = shortfall * 100 // max(outcome.observed_views, 1)
    totals.findings.append(
        Finding(
            code="credited_below_observed",
            severity=Severity.NOTE,
            post_id=outcome.post_id,
            summary=f"{share}% of observed views were not credited",
            detail=(
                f"{outcome.observed_views} observed, {outcome.credited_views} credited "
                f"({shortfall} short). Campaigns credit only views that meet their own "
                "rules, so this is normal until it is large or sudden - and it is "
                "recorded because the pattern is the evidence in a dispute."
            ),
        )
    )


def _unsubmitted(
    outcome: PostOutcome, totals: _Totals, now: datetime, grace_days: int
) -> None:
    """Live, and never claimed. The one failure that costs money silently."""
    if outcome.published_at is None:
        return

    waiting = now - outcome.published_at
    if waiting < timedelta(days=grace_days):
        return

    totals.findings.append(
        Finding(
            code="never_submitted",
            severity=Severity.ACTION,
            post_id=outcome.post_id,
            summary=f"Live for {waiting.days} days and never submitted",
            detail=(
                "A campaign pays for what was claimed. Nothing here will chase it, "
                "and the deadline in the brief will not wait."
            ),
        )
    )


def _compare_money(outcome: PostOutcome, totals: _Totals, tolerance: Decimal) -> None:
    expected = outcome.expected.amount
    assert expected is not None  # guarded by the caller

    totals.priced += 1
    totals.expected = totals.expected + expected

    if outcome.paid is None:
        if expected.is_zero:
            totals.findings.append(
                Finding(
                    code="nothing_owed",
                    severity=Severity.OK,
                    post_id=outcome.post_id,
                    summary="Accepted, and the brief owes nothing for it",
                    detail=" ".join(outcome.expected.adjustments) or "The terms price it at zero.",
                )
            )
            return
        totals.findings.append(
            Finding(
                code="unpaid",
                severity=Severity.ACTION,
                post_id=outcome.post_id,
                summary=f"Accepted and unpaid: {expected.display()}",
                detail=(
                    "The campaign accepted this submission and no payment has been "
                    "recorded against it."
                    + (
                        f" The brief states a {outcome.payment_delay_days}-day payment "
                        "delay, so check that has passed before chasing it."
                        if outcome.payment_delay_days
                        else ""
                    )
                ),
                delta=expected,
            )
        )
        return

    totals.paid = totals.paid + outcome.paid
    delta = expected - outcome.paid

    if abs(delta.amount) <= tolerance:
        totals.findings.append(
            Finding(
                code="matched",
                severity=Severity.OK,
                post_id=outcome.post_id,
                summary=f"Paid as expected: {outcome.paid.display()}",
                detail="Within rounding of what the brief's own terms price it at.",
            )
        )
        return

    if delta.amount > 0:
        totals.findings.append(
            Finding(
                code="short_paid",
                severity=Severity.ACTION,
                post_id=outcome.post_id,
                summary=f"Paid {outcome.paid.display()}, expected {expected.display()}",
                detail=(
                    "Short by "
                    f"{delta.display()}. The expectation is arithmetic on the brief's "
                    "own terms and the campaign's own credited views - which is what "
                    "makes it worth disputing."
                ),
                delta=delta,
            )
        )
        return

    totals.findings.append(
        Finding(
            code="over_paid",
            severity=Severity.NOTE,
            post_id=outcome.post_id,
            summary=f"Paid {outcome.paid.display()}, expected {expected.display()}",
            detail=(
                "More than the brief's terms account for. Recorded rather than "
                "celebrated: an overpayment is usually a term CROS read wrongly, and "
                "it is the cheapest possible warning that the parse is off."
            ),
            delta=delta,
        )
    )


__all__ = [
    "DEFAULT_SUBMISSION_GRACE_DAYS",
    "DEFAULT_TOLERANCE",
    "Finding",
    "PostOutcome",
    "Reconciliation",
    "Severity",
    "reconcile",
]
