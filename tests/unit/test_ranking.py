"""Ordering scored campaigns.

The ranking is a proxy and has to behave like one. It puts known margins above
unknown ones and cheap break-even above expensive, because those are the only
comparisons available without a views forecast. What it must never do is let a
campaign nothing is known about outrank one that has been fully scored - that
would turn missing information into an advantage.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from cros.core.domain.enums import (
    ConfidenceLevel,
    ContentType,
    SaturationLevel,
    ScoreVerdict,
)
from cros.core.domain.rules_spec import PayoutModel
from cros.core.economics import rank
from cros.core.economics.models import CampaignScore
from cros.core.ports.usage import Money

pytestmark = pytest.mark.unit

NOW = datetime(2026, 8, 16, 12, 0, tzinfo=UTC)


def _score(
    *,
    verdict: ScoreVerdict = ScoreVerdict.VIABLE,
    content_type: ContentType = ContentType.CREATIVE_CLIP,
    margin: str | None = None,
    break_even: int | None = None,
    brief_minimum: int | None = None,
    capacity: int | None = None,
) -> CampaignScore:
    return CampaignScore(
        verdict=verdict,
        content_type=content_type,
        payout_model=PayoutModel.PER_THOUSAND_VIEWS,
        currency="USD",
        cost_per_clip=Money(Decimal("0.10"), "USD"),
        revenue_per_unit=Money(Decimal("2"), "USD"),
        margin_per_unit=None if margin is None else Money(Decimal(margin), "USD"),
        break_even_views=break_even,
        brief_minimum_views=brief_minimum,
        capacity_posts=capacity,
        saturation=SaturationLevel.UNKNOWN,
        confidence=ConfidenceLevel.NO_DATA,
        observation_count=0,
        expected_value=None,
        factors=(),
        policy_version="test+000000000000",
        scored_at=NOW,
    )


class TestOrdering:
    def test_a_known_margin_beats_an_unknown_one(self) -> None:
        """At any size: a number beats the absence of one."""
        known = _score(margin="0.30")
        unknown = _score(break_even=1)
        assert rank((unknown, known)) == (known, unknown)

    def test_larger_margins_come_first(self) -> None:
        big = _score(margin="5.00", content_type=ContentType.CREATIVE_CLIP)
        small = _score(margin="0.50", content_type=ContentType.CAMPAIGN_SPECIFIC)
        assert rank((small, big)) == (big, small)

    def test_cheapest_to_break_even_first(self) -> None:
        cheap = _score(break_even=50, content_type=ContentType.CREATIVE_CLIP)
        dear = _score(break_even=5_000, content_type=ContentType.CAMPAIGN_SPECIFIC)
        assert rank((dear, cheap)) == (cheap, dear)

    def test_the_brief_floor_counts_towards_the_reach_required(self) -> None:
        """What matters is the views a clip must actually reach, not the cheaper
        of the two numbers printed beside it."""
        cheap_but_gated = _score(break_even=50, brief_minimum=9_000)
        plain = _score(break_even=100, content_type=ContentType.CAMPAIGN_SPECIFIC)
        assert rank((cheap_but_gated, plain)) == (plain, cheap_but_gated)

    def test_no_break_even_figure_sorts_last_not_as_zero(self) -> None:
        nothing_known = _score(break_even=None)
        known = _score(break_even=40_000, content_type=ContentType.CAMPAIGN_SPECIFIC)
        assert rank((nothing_known, known)) == (known, nothing_known)

    def test_more_capacity_breaks_a_tie(self) -> None:
        many = _score(break_even=50, capacity=100)
        few = _score(break_even=50, capacity=2, content_type=ContentType.CAMPAIGN_SPECIFIC)
        assert rank((few, many)) == (many, few)

    def test_unknown_capacity_ranks_with_none(self) -> None:
        """Neither can be planned against, so neither earns a place."""
        known = _score(break_even=50, capacity=5)
        unknown = _score(break_even=50, capacity=None, content_type=ContentType.CAMPAIGN_SPECIFIC)
        assert rank((unknown, known)) == (known, unknown)


class TestVerdictTiers:
    def test_an_unscoreable_campaign_never_outranks_a_scored_one(self) -> None:
        parked = _score(verdict=ScoreVerdict.UNSCOREABLE, margin="99.00")
        viable = _score(break_even=49_000, content_type=ContentType.CAMPAIGN_SPECIFIC)
        assert rank((parked, viable)) == (viable, parked)

    def test_the_terminal_verdict_sorts_last(self) -> None:
        dead = _score(verdict=ScoreVerdict.NOT_WORTHWHILE, margin="99.00")
        parked = _score(
            verdict=ScoreVerdict.UNSCOREABLE, content_type=ContentType.CAMPAIGN_SPECIFIC
        )
        assert rank((dead, parked)) == (parked, dead)

    def test_a_negative_margin_is_not_treated_as_a_known_good_one(self) -> None:
        losing = _score(verdict=ScoreVerdict.NOT_WORTHWHILE, margin="-1.00")
        assert rank((losing,)) == (losing,)


class TestStability:
    def test_the_order_is_total_and_reproducible(self) -> None:
        scores = (
            _score(margin="0.30"),
            _score(break_even=50, content_type=ContentType.CAMPAIGN_SPECIFIC),
            _score(verdict=ScoreVerdict.UNSCOREABLE, content_type=ContentType.AI_UGC),
            _score(break_even=None, content_type=ContentType.NO_MODIFICATION),
        )
        assert rank(scores) == rank(tuple(reversed(scores)))

    def test_equal_campaigns_keep_the_order_they_arrived_in(self) -> None:
        first = _score(break_even=50)
        second = _score(break_even=50)
        assert rank((first, second)) == (first, second)

    def test_ranking_nothing_is_not_an_error(self) -> None:
        assert rank(()) == ()
