"""What the campaign's own page says, and what it means for the money.

**The facts a brief never carries.** A brief states the terms - rate, minimum,
cap - and says nothing about whether anybody is actually clearing them. That
information is on the campaign's listing page: how much of the pool is spent,
how many creators submitted, what the best of them earned, and what fraction of
submissions get approved. It decides profitability more than the rate does, and
CROS had no place to put it.

The case this module exists for, in the operator's own numbers:

======================  ===============  ===============
                        Boxer AI         AiXFunded
======================  ===============  ===============
Rate                    $1 / 1k          $6 / 1k
Paid at                 30,000 views     2,000 views
Best creator so far     **205 views**    10,847 views
======================  ===============  ===============

Boxer AI's *best* clipper was at 0.7% of the threshold, and nobody had been
paid. Reading the rate alone makes it look like a sixth of AiXFunded; reading
the threshold against what the field is actually achieving makes it unworkable.
Working that out by hand took a person ten minutes and CROS could not do it at
all.

**Nothing here is estimated by a model.** Every input is a number somebody read
off a page or a number CROS measured itself, and the arithmetic between them is
in this file where it can be argued with.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum
from typing import Final

from cros.core.ports.usage import Money

#: Two decimals, for a ratio that is read as a percentage.
_RATIO = Decimal("0.0001")

#: Below this share of the payout threshold, the field is not clearing it and
#: neither will another clip. Not a probability - a statement about what the
#: best observed attempt achieved, which is the only evidence available before
#: posting.
UNREACHABLE_SHARE: Final[Decimal] = Decimal("0.25")

#: Above this, the threshold is being cleared routinely by others.
COMFORTABLE_SHARE: Final[Decimal] = Decimal("1.0")


class Reachability(StrEnum):
    """Whether the payout threshold is within reach at all."""

    #: Others are clearing it. The threshold is not the obstacle.
    CLEARED = "CLEARED"
    #: The best observed attempt is close but short.
    MARGINAL = "MARGINAL"
    #: The best observed attempt is nowhere near it.
    UNREACHABLE = "UNREACHABLE"
    #: Nobody has said what the field is achieving.
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True, slots=True)
class MarketSnapshot:
    """What the campaign's listing page said at one moment.

    Every field is optional because every one of them can genuinely be absent -
    a page that does not publish its approval rate is not a page reporting zero.
    Snapshotted rather than updated in place, for the reason ``metrics`` is: a
    pool that was 14% spent last week and 90% spent today is a fact about the
    campaign that a mutable row would erase.
    """

    #: What the platform says gets approved, as a fraction. ``0.14`` for 14%.
    approval_rate: Decimal | None = None
    #: The reward pool, and how much of it is gone.
    pool_total: Money | None = None
    pool_spent: Money | None = None
    #: How many creators have submitted at all.
    submissions: int | None = None
    #: Views on the best-performing submission the page shows. The single most
    #: informative number on the page, and the one no brief states.
    top_submission_views: int | None = None
    #: Total views the campaign has accumulated across everybody.
    total_views: int | None = None
    #: The payout floor the *page* states. Kept here rather than left to the
    #: brief because it is routinely on the page and absent from the document -
    #: Boxer AI's 30,000 was - and a floor nobody recorded is the one number
    #: whose absence makes the whole assessment silent.
    minimum_views: int | None = None

    def __post_init__(self) -> None:
        if self.approval_rate is not None and not (0 <= self.approval_rate <= 1):
            raise ValueError(
                f"approval_rate is a fraction between 0 and 1, got {self.approval_rate}"
            )
        for name in ("submissions", "top_submission_views", "total_views", "minimum_views"):
            value = getattr(self, name)
            if value is not None and value < 0:
                raise ValueError(f"{name} must be >= 0, got {value}")

    @property
    def pool_remaining(self) -> Money | None:
        if self.pool_total is None or self.pool_spent is None:
            return None
        return self.pool_total - self.pool_spent

    @property
    def is_empty(self) -> bool:
        """True when the page said nothing usable."""
        return all(
            value is None
            for value in (
                self.approval_rate,
                self.pool_total,
                self.submissions,
                self.top_submission_views,
                self.total_views,
                self.minimum_views,
            )
        )


@dataclass(frozen=True, slots=True)
class MarketVerdict:
    """What the page's numbers mean, with the reasoning attached."""

    reachability: Reachability
    #: The best observed submission as a share of the payout threshold. ``0.007``
    #: is the Boxer AI case: the best clipper reached 0.7% of what pays.
    best_share: Decimal | None
    #: What one submission is worth once approval is priced in, or ``None``
    #: when the page did not say.
    approval_adjusted_rate: Decimal | None
    reasons: tuple[str, ...]

    @property
    def worth_attempting(self) -> bool:
        """False only when the evidence says the threshold is not being cleared.

        ``UNKNOWN`` is deliberately worth attempting: no information is not the
        same as bad information, and refusing on absence would reject every
        campaign whose page CROS has not been shown.
        """
        return self.reachability is not Reachability.UNREACHABLE


def assess(
    snapshot: MarketSnapshot,
    *,
    minimum_views: int | None,
    rate_per_thousand: Decimal | None = None,
) -> MarketVerdict:
    """Read the page's numbers against the brief's threshold.

    ``minimum_views`` is the brief's own payout floor - the number of views a
    post must reach before it earns anything. Comparing it with what the best
    creator on the page has managed is the whole judgement: a threshold nobody
    is clearing is not a threshold this operator will clear either, whatever
    the rate says.
    """
    reasons: list[str] = []

    adjusted = _approval_adjusted(snapshot, rate_per_thousand, reasons)
    share = _best_share(snapshot, minimum_views)

    if share is None:
        if minimum_views is None:
            reasons.append("The brief states no payout threshold, so nothing to reach.")
        else:
            reasons.append(
                "Nobody has recorded what the field is achieving, so the threshold "
                "cannot be read against anything."
            )
        return MarketVerdict(Reachability.UNKNOWN, None, adjusted, tuple(reasons))

    percent = (share * 100).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
    best = snapshot.top_submission_views
    if share >= COMFORTABLE_SHARE:
        reasons.append(
            f"The best submission on the page is at {percent}% of the {minimum_views:,}-view "
            "threshold, so it is being cleared."
        )
        reachability = Reachability.CLEARED
    elif share >= UNREACHABLE_SHARE:
        reasons.append(
            f"The best submission reached {best:,} views against a {minimum_views:,}-view "
            f"threshold - {percent}% of it. Close, and nobody has crossed it."
        )
        reachability = Reachability.MARGINAL
    else:
        reasons.append(
            f"The best submission on this campaign reached {best:,} views and the "
            f"threshold is {minimum_views:,} - {percent}% of it. The field is not "
            "clearing this, and one more clip does not change that."
        )
        reachability = Reachability.UNREACHABLE

    _pool_reason(snapshot, reasons)
    return MarketVerdict(reachability, share, adjusted, tuple(reasons))


def _best_share(snapshot: MarketSnapshot, minimum_views: int | None) -> Decimal | None:
    if not minimum_views or snapshot.top_submission_views is None:
        return None
    return (Decimal(snapshot.top_submission_views) / Decimal(minimum_views)).quantize(_RATIO)


def _approval_adjusted(
    snapshot: MarketSnapshot, rate_per_thousand: Decimal | None, reasons: list[str]
) -> Decimal | None:
    """The rate once the odds of being approved are priced in.

    A campaign paying $6 with a 14% approval rate is not a $6 campaign. It is
    what the operator learned by hand on the first one, and it belongs in the
    arithmetic rather than in a footnote.
    """
    if rate_per_thousand is None or snapshot.approval_rate is None:
        return None
    adjusted = (rate_per_thousand * snapshot.approval_rate).quantize(Decimal("0.0001"))
    percent = (snapshot.approval_rate * 100).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
    reasons.append(
        f"At a {percent}% approval rate the headline {rate_per_thousand} per thousand "
        f"is worth {adjusted} once refusals are counted."
    )
    return adjusted


def _pool_reason(snapshot: MarketSnapshot, reasons: list[str]) -> None:
    remaining = snapshot.pool_remaining
    if remaining is None or snapshot.pool_total is None:
        return
    if remaining.amount <= 0:
        reasons.append("The reward pool is exhausted; nothing is left to pay out.")
        return
    share = (remaining.amount / snapshot.pool_total.amount * 100).quantize(
        Decimal("1"), rounding=ROUND_HALF_UP
    )
    reasons.append(f"{share}% of the reward pool is unspent.")


def approval_fraction(percent: object) -> Decimal | None:
    """``14`` on the page becomes ``0.14`` in the record.

    Taken as a percentage because that is how every campaign page writes it,
    and converting at the boundary means nobody downstream has to remember
    which of the two forms a column holds. Lives here rather than in a
    transport because the CLI and the phone must agree about what "14" means -
    the same number read two ways is a campaign scored two ways.
    """
    if percent is None:
        return None
    value = Decimal(str(percent)) / Decimal(100)
    if not 0 <= value <= 1:
        raise ValueError(f"an approval rate is a percentage between 0 and 100, got {percent}")
    return value


def brief_floor(payout: object) -> int | None:
    """The payout floor the brief itself stated, when it stated one."""
    minimum = getattr(payout, "minimum_views", None)
    return int(minimum) if minimum else None


def hardest_floor(*floors: int | None) -> int | None:
    """The floor a clip actually has to clear: the highest anybody stated.

    The page and the brief routinely disagree, and they disagree in one
    direction that matters - the page states a threshold the document left out.
    Taking the highest is the only reading that cannot flatter a campaign.

    Scoring compares against break-even as well, which the market assessment
    cannot see. So a campaign cleared here can still be refused there - never
    the reverse.
    """
    known = [floor for floor in floors if floor is not None]
    return max(known) if known else None


__all__ = [
    "COMFORTABLE_SHARE",
    "UNREACHABLE_SHARE",
    "MarketSnapshot",
    "MarketVerdict",
    "Reachability",
    "approval_fraction",
    "assess",
    "brief_floor",
    "hardest_floor",
]
