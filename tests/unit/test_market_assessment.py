"""Reading a campaign page's numbers against the brief's own threshold.

Pure, and every case here is a real one the operator hit by hand before CROS
could do it.

The judgement this makes is the one that cost time: a campaign's *rate* is the
number everybody reads, and the number that decides whether it pays is the
payout threshold measured against what the field is actually achieving. Boxer
AI paid a sixth of AiXFunded and needed fifteen times the views, and the best
clipper on it was at 0.7% of the threshold with nobody paid.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from cros.core.economics.market import (
    MarketSnapshot,
    Reachability,
    assess,
)
from cros.core.ports.usage import Money

pytestmark = pytest.mark.unit


def _money(amount: str) -> Money:
    return Money(amount=Decimal(amount), currency="USD")


class TestTheCaseThisExistsFor:
    def test_boxer_ai_is_refused_on_its_own_published_numbers(self) -> None:
        """$1/1k, paid at 30,000 views, best clipper at 205. Nobody paid."""
        verdict = assess(
            MarketSnapshot(top_submission_views=205, submissions=4),
            minimum_views=30_000,
            rate_per_thousand=Decimal("1"),
        )

        assert verdict.reachability is Reachability.UNREACHABLE
        assert not verdict.worth_attempting
        assert "0.7%" in verdict.reasons[0]

    def test_aixfunded_is_cleared_on_its_own_published_numbers(self) -> None:
        """$6/1k, paid at 2,000 views, best clipper at 10,847."""
        verdict = assess(
            MarketSnapshot(top_submission_views=10_847),
            minimum_views=2_000,
            rate_per_thousand=Decimal("6"),
        )

        assert verdict.reachability is Reachability.CLEARED
        assert verdict.worth_attempting

    def test_the_refusal_names_both_numbers(self) -> None:
        """An operator has to be able to check the arithmetic themselves."""
        verdict = assess(MarketSnapshot(top_submission_views=205), minimum_views=30_000)

        assert "205" in verdict.reasons[0]
        assert "30,000" in verdict.reasons[0]


class TestApprovalRate:
    def test_a_headline_rate_is_discounted_by_refusals(self) -> None:
        """$6 at a 14% approval rate is not a $6 campaign, and the arithmetic
        belongs in the score rather than in a footnote."""
        verdict = assess(
            MarketSnapshot(approval_rate=Decimal("0.14"), top_submission_views=5_000),
            minimum_views=2_000,
            rate_per_thousand=Decimal("6"),
        )

        assert verdict.approval_adjusted_rate == Decimal("0.8400")

    def test_no_published_rate_means_no_adjustment_rather_than_a_guess(self) -> None:
        verdict = assess(
            MarketSnapshot(top_submission_views=5_000),
            minimum_views=2_000,
            rate_per_thousand=Decimal("6"),
        )

        assert verdict.approval_adjusted_rate is None

    def test_an_impossible_approval_rate_is_refused_at_the_door(self) -> None:
        with pytest.raises(ValueError):
            MarketSnapshot(approval_rate=Decimal("14"))


class TestWhenThePageSaysNothing:
    def test_no_evidence_is_worth_attempting_rather_than_refused(self) -> None:
        """Absence of information is not bad information. Refusing on absence
        would reject every campaign whose page CROS has not been shown."""
        verdict = assess(MarketSnapshot(), minimum_views=2_000)

        assert verdict.reachability is Reachability.UNKNOWN
        assert verdict.worth_attempting

    def test_a_brief_with_no_threshold_has_nothing_to_reach(self) -> None:
        verdict = assess(MarketSnapshot(top_submission_views=500), minimum_views=None)

        assert verdict.reachability is Reachability.UNKNOWN
        assert "no payout threshold" in verdict.reasons[0]


class TestTheMiddleGround:
    def test_close_but_uncrossed_is_marginal_not_refused(self) -> None:
        """Half the threshold is a different fact from a fortieth of it, and
        collapsing them would refuse campaigns that one good clip clears."""
        verdict = assess(MarketSnapshot(top_submission_views=1_000), minimum_views=2_000)

        assert verdict.reachability is Reachability.MARGINAL
        assert verdict.worth_attempting


class TestThePool:
    def test_an_exhausted_pool_is_said_plainly(self) -> None:
        verdict = assess(
            MarketSnapshot(
                pool_total=_money("2000"),
                pool_spent=_money("2000"),
                top_submission_views=9_000,
            ),
            minimum_views=2_000,
        )

        assert any("exhausted" in reason for reason in verdict.reasons)

    def test_what_is_left_is_reported_as_a_share(self) -> None:
        verdict = assess(
            MarketSnapshot(
                pool_total=_money("2000"),
                pool_spent=_money("1166"),
                top_submission_views=9_000,
            ),
            minimum_views=2_000,
        )

        assert any("42%" in reason for reason in verdict.reasons)

    def test_a_half_known_pool_says_nothing_rather_than_guessing(self) -> None:
        snapshot = MarketSnapshot(pool_total=_money("2000"), top_submission_views=9_000)

        assert snapshot.pool_remaining is None


class TestTheFloorThePageStates:
    """The number Boxer AI put on its listing and left out of its brief."""

    def test_a_floor_read_off_the_page_is_part_of_the_reading(self) -> None:
        snapshot = MarketSnapshot(top_submission_views=205, minimum_views=30_000)

        assert not snapshot.is_empty
        assert snapshot.minimum_views == 30_000

    def test_a_page_stating_only_a_floor_is_still_a_reading(self) -> None:
        """Somebody looked and wrote down what pays. Storing nothing for that
        would be indistinguishable from nobody having looked."""
        assert not MarketSnapshot(minimum_views=30_000).is_empty

    def test_a_negative_floor_is_refused_at_the_door(self) -> None:
        with pytest.raises(ValueError):
            MarketSnapshot(minimum_views=-1)
