"""Pricing a payout ladder (SPEC 18, Known gaps #6).

``PayoutModel.TIERED`` existed in the enum from M1 and could not be represented:
``PayoutTerms`` had one rate and no rungs, so the engine refused every tiered
brief rather than pricing a ladder as if it were flat. The refusal was right and
permanent - every tiered campaign went to a human to do by hand.

The number these tests keep honest is the one in the module docstring: the same
ladder pays 125 or 225 for the same 150k views depending on which reading the
brief means. A test suite that only ever exercised one basis would let the other
rot into whatever the code happened to do.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from cros.core.domain.rules_spec import PayoutModel, PayoutTerms, PayoutTier, TierBasis
from cros.core.economics.tiers import (
    break_even_views,
    describe,
    effective_rate,
    revenue_at,
)

pytestmark = pytest.mark.unit

#: "0.50 per thousand up to 100k, 1.50 per thousand after that."
LADDER = (
    PayoutTier(min_views=0, rate=Decimal("0.50")),
    PayoutTier(min_views=100_000, rate=Decimal("1.50")),
)


# =============================================================================
# The two readings, and the distance between them
# =============================================================================


def test_a_marginal_ladder_pays_each_band_its_own_rate() -> None:
    """100k at 0.50 plus 50k at 1.50."""
    assert revenue_at(LADDER, TierBasis.MARGINAL, 150_000) == Decimal("125")


def test_a_whole_amount_ladder_reprices_every_view() -> None:
    """All 150k at the 1.50 the top band unlocked."""
    assert revenue_at(LADDER, TierBasis.WHOLE_AMOUNT, 150_000) == Decimal("225")


def test_the_two_readings_differ_by_most_of_the_answer() -> None:
    """The reason ``tier_basis`` has no default worth having.

    If these ever converge, the module's whole justification has gone and the
    refusal it costs the operator is no longer worth paying.
    """
    marginal = revenue_at(LADDER, TierBasis.MARGINAL, 150_000)
    whole = revenue_at(LADDER, TierBasis.WHOLE_AMOUNT, 150_000)

    assert whole > marginal * Decimal("1.5")


def test_inside_the_first_band_the_readings_agree() -> None:
    """They only diverge once a higher band has been reached, which is why a
    brief can look unambiguous on small numbers and not be."""
    for basis in (TierBasis.MARGINAL, TierBasis.WHOLE_AMOUNT):
        assert revenue_at(LADDER, basis, 50_000) == Decimal("25")


# =============================================================================
# Edges
# =============================================================================


def test_views_below_the_first_rung_earn_nothing() -> None:
    """A ladder starting at 10k is a brief saying the first 10k are unpaid."""
    ladder = (PayoutTier(min_views=10_000, rate=Decimal("1")),)

    assert revenue_at(ladder, TierBasis.MARGINAL, 9_999) == Decimal("0")
    assert revenue_at(ladder, TierBasis.MARGINAL, 20_000) == Decimal("10")


def test_an_absent_ladder_pays_nothing_rather_than_raising() -> None:
    """A caller who forgot to check gets an obviously wrong answer instead of a
    plausible one."""
    assert revenue_at((), TierBasis.MARGINAL, 1_000_000) == Decimal("0")


@pytest.mark.parametrize("views", [0, -1])
def test_no_views_earn_nothing(views: int) -> None:
    assert revenue_at(LADDER, TierBasis.MARGINAL, views) == Decimal("0")


def test_exactly_at_a_threshold_the_higher_band_has_not_been_earned_yet() -> None:
    """100k views is the whole of the first band and none of the second."""
    assert revenue_at(LADDER, TierBasis.MARGINAL, 100_000) == Decimal("50")


# =============================================================================
# Break-even
# =============================================================================


def test_break_even_inside_the_first_band() -> None:
    """1.35 cents at 0.50 per thousand."""
    assert break_even_views(LADDER, TierBasis.MARGINAL, Decimal("0.0135")) == 27


def test_break_even_that_has_to_cross_a_band() -> None:
    """A cost the first band alone cannot cover.

    The first 100k earns 50. A cost of 80 needs the remaining 30 from the
    second band at 1.50 per thousand, which is another 20k views.
    """
    assert break_even_views(LADDER, TierBasis.MARGINAL, Decimal("80")) == 120_000


def test_a_whole_amount_ladder_can_break_even_lower_than_a_marginal_one() -> None:
    """Because reaching a band reprices everything under it.

    Under WHOLE_AMOUNT a cost of 80 is covered the moment 1.50 applies to the
    whole count, which happens at the 100k threshold: 100 x 1.50 = 150.
    """
    whole = break_even_views(LADDER, TierBasis.WHOLE_AMOUNT, Decimal("80"))
    marginal = break_even_views(LADDER, TierBasis.MARGINAL, Decimal("80"))

    assert whole == 100_000
    assert marginal is not None and whole is not None
    assert whole < marginal


def test_a_ladder_that_pays_nothing_never_breaks_even() -> None:
    """``None``, not zero. "No views are needed" and "no number of views is
    enough" are opposite claims and the caller must be able to tell them apart.
    """
    free = (PayoutTier(min_views=0, rate=Decimal("0")),)

    assert break_even_views(free, TierBasis.MARGINAL, Decimal("1")) is None
    assert break_even_views(free, TierBasis.WHOLE_AMOUNT, Decimal("1")) is None


def test_an_empty_ladder_never_breaks_even() -> None:
    assert break_even_views((), TierBasis.MARGINAL, Decimal("1")) is None


def test_work_that_costs_nothing_breaks_even_immediately() -> None:
    assert break_even_views(LADDER, TierBasis.MARGINAL, Decimal("0")) == 0


def test_a_whole_amount_band_that_cannot_be_reached_is_not_offered() -> None:
    """Its own rate would cover the cost, but only at a view count that has
    already moved the clip into the next band, where that rate no longer
    applies. Reporting it would promise money the brief does not offer.
    """
    ladder = (
        PayoutTier(min_views=0, rate=Decimal("0.01")),
        PayoutTier(min_views=1_000, rate=Decimal("10")),
    )
    # At 0.01 per thousand, covering 1 costs 100k views - long past the 1k
    # threshold where the rate becomes 10.
    assert break_even_views(ladder, TierBasis.WHOLE_AMOUNT, Decimal("1")) == 1_000


def test_break_even_is_exact_rather_than_floated() -> None:
    """A cent of drift in a break-even is a cent of drift in a decision."""
    ladder = (PayoutTier(min_views=0, rate=Decimal("0.30")),)

    # 0.10 / 0.30 * 1000 = 333.33..., and a clip cannot have a third of a view.
    assert break_even_views(ladder, TierBasis.MARGINAL, Decimal("0.10")) == 334


# =============================================================================
# The blended rate
# =============================================================================


def test_the_effective_rate_is_blended_not_the_top_band() -> None:
    """125 earned over 150k views is 0.833 per thousand, not the 1.50 the top
    band pays. A card showing 1.50 beside a total computed from both bands
    would invite the reader to multiply two numbers that do not go together."""
    blended = effective_rate(LADDER, TierBasis.MARGINAL, 150_000)

    assert blended is not None
    assert Decimal("0.83") < blended < Decimal("0.84")


def test_the_effective_rate_of_no_views_is_unknown_rather_than_zero() -> None:
    assert effective_rate(LADDER, TierBasis.MARGINAL, 0) is None


def test_a_ladder_describes_itself_with_its_basis() -> None:
    """The basis belongs in the sentence: without it the ladder is ambiguous
    in exactly the way the parse had to resolve."""
    text = describe(LADDER, TierBasis.MARGINAL)

    assert "MARGINAL" in text
    assert "100000" in text


def test_an_empty_ladder_says_so() -> None:
    assert describe((), TierBasis.MARGINAL) == "no tiers stated"


# =============================================================================
# What the spec itself refuses
# =============================================================================


def test_a_ladder_must_ascend() -> None:
    """Unsorted rungs would make ``revenue_at`` walk them in the wrong order
    and return a number nobody could reproduce from the brief."""
    with pytest.raises(ValueError, match="ascending"):
        PayoutTerms(
            model_type=PayoutModel.TIERED,
            tier_basis=TierBasis.MARGINAL,
            tiers=(
                PayoutTier(min_views=100_000, rate=Decimal("1.50")),
                PayoutTier(min_views=0, rate=Decimal("0.50")),
            ),
        )


def test_a_ladder_may_not_repeat_a_threshold() -> None:
    with pytest.raises(ValueError, match="ascending"):
        PayoutTerms(
            model_type=PayoutModel.TIERED,
            tier_basis=TierBasis.MARGINAL,
            tiers=(
                PayoutTier(min_views=0, rate=Decimal("0.50")),
                PayoutTier(min_views=0, rate=Decimal("1.50")),
            ),
        )


def test_a_flat_payout_may_not_carry_a_ladder() -> None:
    """Two contradictory statements of what the campaign pays, and silently
    picking one is the guess this project refuses."""
    with pytest.raises(ValueError, match="only meaningful for TIERED"):
        PayoutTerms(
            model_type=PayoutModel.PER_THOUSAND_VIEWS,
            rate=Decimal("2"),
            tiers=LADDER,
        )


# =============================================================================
# Quantification
# =============================================================================


def test_a_ladder_with_a_basis_is_quantified_without_a_flat_rate() -> None:
    """The rungs *are* the rate. Requiring ``rate`` as well would keep every
    tiered brief unquantified, which is the gap this closes."""
    terms = PayoutTerms(
        model_type=PayoutModel.TIERED, tiers=LADDER, tier_basis=TierBasis.MARGINAL
    )

    assert terms.is_quantified
    assert terms.rate is None


def test_a_ladder_without_a_basis_is_not_quantified() -> None:
    terms = PayoutTerms(model_type=PayoutModel.TIERED, tiers=LADDER)

    assert not terms.is_quantified


def test_a_tiered_brief_with_no_rungs_is_not_quantified() -> None:
    terms = PayoutTerms(model_type=PayoutModel.TIERED, tier_basis=TierBasis.MARGINAL)

    assert not terms.is_quantified


def test_a_ladder_does_not_make_other_models_quantified() -> None:
    """The change must not have loosened anything for the flat models."""
    assert not PayoutTerms(model_type=PayoutModel.PER_THOUSAND_VIEWS).is_quantified
    assert PayoutTerms(
        model_type=PayoutModel.PER_THOUSAND_VIEWS, rate=Decimal("2")
    ).is_quantified
