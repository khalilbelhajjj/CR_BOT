"""The pure half of M7: what a history says, and what a brief owes.

Both modules exist to keep a number honest, so the tests are mostly about what
they *refuse* to produce - a median over an unmeasured post, a price from a
brief that states no rate, a shortfall computed against an expectation nobody
could derive.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from cros.core.domain.rules_spec import PayoutModel, PayoutTerms, PayoutTier, TierBasis
from cros.core.economics.payouts import expected_for_post
from cros.core.measurement import NO_HISTORY, ViewHistory, summarise

pytestmark = pytest.mark.unit


# =============================================================================
# View history
# =============================================================================


class TestViewHistory:
    def test_no_observations_is_no_median(self) -> None:
        assert summarise([]) == NO_HISTORY
        assert not NO_HISTORY.is_measured

    def test_the_median_not_the_mean(self) -> None:
        """One post that went wide must not become the expectation for the next.

        Mean of these is 220,050; median is 300. A system that multiplied a
        payout rate by the first number would talk itself into work on the
        strength of a single fluke.
        """
        history = summarise([100, 300, 400, 1_000_000, 450])

        assert history.median_views == 400
        assert history.count == 5

    def test_an_even_sample_rounds_down(self) -> None:
        """Between two equally supported answers, the lower one cannot
        overstate what a post earns."""
        assert summarise([100, 200]).median_views == 100

    def test_a_history_cannot_claim_a_median_without_observations(self) -> None:
        with pytest.raises(ValueError, match="exactly when"):
            ViewHistory(count=0, median_views=5_000)

    def test_a_history_cannot_hide_observations_behind_a_missing_median(self) -> None:
        with pytest.raises(ValueError, match="exactly when"):
            ViewHistory(count=3, median_views=None)

    def test_negative_views_are_refused(self) -> None:
        with pytest.raises(ValueError, match=">= 0"):
            summarise([100, -1])


# =============================================================================
# What the brief owes
# =============================================================================


def _terms(**overrides: object) -> PayoutTerms:
    fields: dict[str, object] = {
        "model_type": PayoutModel.PER_THOUSAND_VIEWS,
        "rate": Decimal("0.50"),
    }
    fields.update(overrides)
    return PayoutTerms(**fields)  # type: ignore[arg-type]


class TestExpectedPayout:
    def test_per_thousand_views_is_arithmetic_on_credited_views(self) -> None:
        result = expected_for_post(_terms(), credited_views=12_345)

        assert result.amount is not None
        assert result.amount.amount == Decimal("6.17")

    def test_a_view_denominated_brief_cannot_be_priced_without_a_credited_number(self) -> None:
        """The gap M7 exists to close, and the one it must not paper over.

        Falling back to the *observed* view count here would price a post
        against a number the campaign never agreed to pay for.
        """
        result = expected_for_post(_terms(), credited_views=None)

        assert not result.is_quantified
        assert result.reason is not None
        assert "credited" in result.reason

    def test_flat_per_post_ignores_views_entirely(self) -> None:
        result = expected_for_post(
            _terms(model_type=PayoutModel.FLAT_PER_POST, rate=Decimal("25")),
            credited_views=None,
        )

        assert result.amount is not None
        assert result.amount.amount == Decimal("25.00")

    def test_an_undecided_submission_is_unquantifiable_not_zero(self) -> None:
        """A submission awaiting a verdict is owed an unknown amount. Zero is a
        different claim and would read as a settled debt of nothing."""
        result = expected_for_post(
            _terms(model_type=PayoutModel.PER_ACCEPTED_SUBMISSION, rate=Decimal("10")),
            accepted=None,
        )

        assert not result.is_quantified

    def test_a_rejected_submission_is_owed_nothing(self) -> None:
        result = expected_for_post(
            _terms(model_type=PayoutModel.PER_ACCEPTED_SUBMISSION, rate=Decimal("10")),
            accepted=False,
        )

        assert result.amount is not None
        assert result.amount.is_zero

    def test_a_ladder_that_does_not_say_how_it_is_read_is_refused(self) -> None:
        """The trap the payout-ladder work was built around: the same ladder
        pays 125 or 225 for the same views depending on the basis."""
        terms = _terms(
            model_type=PayoutModel.TIERED,
            rate=None,
            tiers=(
                PayoutTier(min_views=0, rate=Decimal("0.50")),
                PayoutTier(min_views=100_000, rate=Decimal("1.50")),
            ),
            tier_basis=TierBasis.UNKNOWN,
        )

        result = expected_for_post(terms, credited_views=150_000)

        assert not result.is_quantified
        assert result.reason is not None
        assert "how the ladder" in result.reason

    def test_a_ladder_that_does_say_is_priced_by_the_same_arithmetic_as_scoring(self) -> None:
        terms = _terms(
            model_type=PayoutModel.TIERED,
            rate=None,
            tiers=(
                PayoutTier(min_views=0, rate=Decimal("0.50")),
                PayoutTier(min_views=100_000, rate=Decimal("1.50")),
            ),
            tier_basis=TierBasis.MARGINAL,
        )

        result = expected_for_post(terms, credited_views=150_000)

        assert result.amount is not None
        assert result.amount.amount == Decimal("125.00")

    def test_a_brief_that_does_not_say_how_it_pays_prices_nothing(self) -> None:
        result = expected_for_post(PayoutTerms(), credited_views=50_000)

        assert not result.is_quantified
        assert result.reason == "the brief does not state how it pays"

    def test_below_the_brief_s_minimum_views_it_pays_nothing_and_says_so(self) -> None:
        result = expected_for_post(_terms(minimum_views=10_000), credited_views=9_000)

        assert result.amount is not None
        assert result.amount.is_zero
        assert any("below the brief's minimum" in note for note in result.adjustments)

    def test_the_per_creator_cap_is_a_ceiling_on_the_arithmetic(self) -> None:
        result = expected_for_post(
            _terms(per_creator_cap=Decimal("20")), credited_views=1_000_000
        )

        assert result.amount is not None
        assert result.amount.amount == Decimal("20.00")
        assert any("capped" in note for note in result.adjustments)

    def test_the_minimum_payout_clause_is_deliberately_not_applied(self) -> None:
        """It withholds payment until a *balance* is reached, which is a fact
        about the campaign rather than about this post. Folding it in here would
        turn one small post into a permanent shortfall in the reconciliation."""
        result = expected_for_post(
            _terms(minimum_payout=Decimal("50")), credited_views=10_000
        )

        assert result.amount is not None
        assert result.amount.amount == Decimal("5.00")
