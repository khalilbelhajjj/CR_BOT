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
from cros.core.economics.ranking import rank_key, rank_key_of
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


class TestTheUnscored:
    """Where a campaign nobody has priced yet belongs.

    The sweeper asks this, and it is not the same question as "what does an
    ``UNSCOREABLE`` verdict rank?": one campaign has been looked at and could
    not be priced, the other has not been looked at. They are given the same
    tier deliberately, and these tests pin both halves of why.
    """

    def test_it_never_outranks_a_campaign_known_to_be_worth_doing(self) -> None:
        """Otherwise ignorance would be the cheapest way to the front."""
        assert rank_key(_score(margin="0.30")) < rank_key_of(None)

    def test_it_outranks_a_campaign_known_not_to_be(self) -> None:
        """It may still turn out to be the best one available - that is why the
        sweep is about to advance it."""
        assert rank_key_of(None) < rank_key(_score(verdict=ScoreVerdict.NOT_WORTHWHILE))

    def test_it_ranks_with_a_campaign_that_could_not_be_priced(self) -> None:
        """Same tier, and the unscored one sorts first inside it: the tie is
        broken by a content type it does not have, which sorts before every real
        one."""
        unscoreable = _score(verdict=ScoreVerdict.UNSCOREABLE)
        assert rank_key_of(None) < rank_key(unscoreable)
        assert rank_key_of(None)[0] == rank_key(unscoreable)[0]

    def test_a_score_is_ranked_exactly_as_rank_key_ranks_it(self) -> None:
        """The helper adds a case; it does not add an opinion."""
        score = _score(margin="0.30", capacity=4)
        assert rank_key_of(score) == rank_key(score)

    def test_two_unscored_campaigns_are_indistinguishable(self) -> None:
        """Which is what makes a stable sort leave them in age order."""
        assert rank_key_of(None) == rank_key_of(None)
