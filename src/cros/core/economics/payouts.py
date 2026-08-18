"""What a brief owes for one post (SPEC 27, SPEC 28, M7).

The scoring engine answers "is this campaign worth doing?" before anything is
posted. This answers the question that only arrives afterwards: **given what
the platform actually credited, how much should have been paid?** Same brief,
same terms, opposite direction - and it is the number a payout is reconciled
against, so it is arithmetic on the brief and nothing else.

**It returns ``None`` rather than a guess.** A brief whose payout model is
``UNKNOWN``, whose rate is missing, or whose ladder does not say how it is read
cannot price a post, and the honest output is "unquantifiable" carried as an
explicit reason. Reconciliation prints that reason instead of a shortfall,
because "they underpaid you" computed from a rate CROS invented is worse than
saying nothing: it is an accusation with no evidence behind it.

**Views are the platform's credited number, never CROS's observed one.** What
a campaign pays for is what its own dashboard credits; the views a post shows
publicly are evidence in a dispute, not the basis of the sum (V7 correction #6).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Final

from cros.core.domain.rules_spec import PayoutModel, PayoutTerms, TierBasis
from cros.core.economics.tiers import revenue_at
from cros.core.ports.usage import Money

#: A ``PER_THOUSAND_VIEWS`` rate is quoted per this many views.
VIEWS_PER_UNIT: Final[int] = 1000

#: Money is rounded to the cent, half up, at the very end of the calculation.
_CENTS: Final[Decimal] = Decimal("0.01")


@dataclass(frozen=True, slots=True)
class ExpectedPayout:
    """What the brief owes, or why the question cannot be answered.

    ``amount is None`` and ``reason`` set is a first-class answer, not an
    error: half the briefs this project sees state a payout model and no rate.
    """

    amount: Money | None
    reason: str | None = None
    #: Clauses of the brief that changed the number, in the order applied.
    adjustments: tuple[str, ...] = ()

    @property
    def is_quantified(self) -> bool:
        return self.amount is not None


def expected_for_post(
    payout: PayoutTerms,
    *,
    credited_views: int | None = None,
    accepted: bool | None = None,
) -> ExpectedPayout:
    """Price one post against the brief's own terms.

    Args:
        payout: the brief's payout terms.
        credited_views: what the campaign platform credited. ``None`` means
            nobody has told CROS yet, which is unquantifiable for every
            view-denominated model and irrelevant to the others.
        accepted: whether the submission was accepted, for
            ``PER_ACCEPTED_SUBMISSION``. ``None`` means undecided, which is
            again unquantifiable rather than zero - a submission awaiting a
            verdict is owed an unknown amount, not nothing.
    """
    if payout.model_type is PayoutModel.UNKNOWN:
        return ExpectedPayout(None, "the brief does not state how it pays")

    base = _base_amount(payout, credited_views, accepted)
    if isinstance(base, str):
        return ExpectedPayout(None, base)

    amount, adjustments = _apply_clauses(payout, base, credited_views)
    return ExpectedPayout(
        Money(amount.quantize(_CENTS, rounding=ROUND_HALF_UP), payout.currency),
        None,
        adjustments,
    )


def _base_amount(
    payout: PayoutTerms, credited_views: int | None, accepted: bool | None
) -> Decimal | str:
    """The headline sum, or a sentence saying why there is not one."""
    if payout.model_type is PayoutModel.TIERED:
        if payout.tier_basis is TierBasis.UNKNOWN or not payout.tiers:
            return (
                "the brief states a tiered payout without saying how the ladder "
                "is read, so the same views price two different ways"
            )
        if credited_views is None:
            return "no credited view count has been recorded for this post"
        return revenue_at(payout.tiers, payout.tier_basis, credited_views)

    if payout.rate is None:
        return "the brief states no rate"

    if payout.model_type is PayoutModel.PER_THOUSAND_VIEWS:
        if credited_views is None:
            return "no credited view count has been recorded for this post"
        return payout.rate * Decimal(credited_views) / Decimal(VIEWS_PER_UNIT)

    if payout.model_type is PayoutModel.FLAT_PER_POST:
        return payout.rate

    if payout.model_type is PayoutModel.PER_ACCEPTED_SUBMISSION:
        if accepted is None:
            return "the submission has not been accepted or rejected yet"
        return payout.rate if accepted else Decimal(0)

    return f"unsupported payout model {payout.model_type.value}"


def _apply_clauses(
    payout: PayoutTerms, base: Decimal, credited_views: int | None
) -> tuple[Decimal, tuple[str, ...]]:
    """The clauses that move the headline number, in the order a brief means them.

    Order matters and is not arbitrary. A view floor decides whether anything
    is owed at all, so it comes first; a per-creator cap is a ceiling on what
    the campaign will pay whatever the arithmetic says, so it comes last. The
    minimum-payout clause is deliberately **not** applied here: it withholds
    payment until an accrued total is reached, which is a fact about the
    campaign's balance rather than about this post, and folding it in would
    turn one unpaid post into a permanent shortfall in the reconciliation.
    """
    adjustments: list[str] = []
    amount = base

    if (
        payout.minimum_views is not None
        and credited_views is not None
        and credited_views < payout.minimum_views
    ):
        adjustments.append(
            f"{credited_views} credited views is below the brief's minimum of "
            f"{payout.minimum_views}, which pays nothing"
        )
        amount = Decimal(0)

    if payout.per_creator_cap is not None and amount > payout.per_creator_cap:
        adjustments.append(
            f"capped at the brief's per-creator maximum of {payout.per_creator_cap}"
        )
        amount = payout.per_creator_cap

    return amount, tuple(adjustments)


__all__ = ["VIEWS_PER_UNIT", "ExpectedPayout", "expected_for_post"]
