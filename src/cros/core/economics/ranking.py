"""Ordering scored campaigns (SPEC 46).

The question CROS exists to answer is "what is the best use of my next hour?",
and this is where that answer gets its order. It lives in ``core`` rather than in
the CLI because M5's approval queue must sort the same way the CLI does - a
recommendation list and a review list that disagree about what is best would be
two different opinions wearing one system's name.

**What this ordering is.** Cheapest to break even first. Campaigns whose margin
is known and positive lead, because a known margin beats an unknown one at any
size; then those needing the fewest views to cover their cost.

**What it is not.** A ranking by expected value. That would need a
views-per-post forecast, and CROS has none - so a per-post campaign paying a
known $2 margin and a per-view campaign breaking even at 400 views cannot be
compared on their merits, only on how much is known about each. Once M8's
calibration exists, this key is where a real EV ordering replaces the proxy, and
the two tiers below are what it should replace.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Final

from cros.core.domain.enums import ScoreVerdict
from cros.core.economics.models import CampaignScore

#: Sorts after every real break-even figure without pretending to be one.
_NO_BREAK_EVEN = Decimal("Infinity")

_VERDICT_ORDER = {
    ScoreVerdict.VIABLE: 0,
    # Above NOT_WORTHWHILE because it may yet turn out to be worth doing; below
    # VIABLE because nothing about it has been established.
    ScoreVerdict.UNSCOREABLE: 1,
    ScoreVerdict.NOT_WORTHWHILE: 2,
}


def rank_key(score: CampaignScore) -> tuple[Any, ...]:
    """Sort key, ascending: the smaller the tuple, the better the campaign.

    Every component is exact - ``int`` and ``Decimal`` only - so the order is
    total and reproducible rather than dependent on floating-point ties.
    """
    margin = score.margin_per_unit
    has_margin = margin is not None and Decimal(0) < margin.amount

    return (
        _VERDICT_ORDER[score.verdict],
        # Known margins first, largest first within them.
        0 if has_margin else 1,
        -margin.amount if has_margin and margin is not None else Decimal(0),
        # Then the cheapest reach to cover cost. A campaign with no break-even
        # figure at all sorts last rather than as though it needed zero views.
        Decimal(score.required_views) if score.required_views is not None else _NO_BREAK_EVEN,
        # Then the most work available. An unknown capacity ranks with none,
        # because neither can be planned against.
        -(score.capacity_posts or 0),
        # Deterministic tiebreak, so re-scoring the same set never reshuffles it.
        score.content_type.value,
    )


def rank(scores: tuple[CampaignScore, ...]) -> tuple[CampaignScore, ...]:
    """Best first. Stable, so equal campaigns keep the order they arrived in."""
    return tuple(sorted(scores, key=rank_key))


#: Where an entity whose campaign has never been scored sorts.
#:
#: The ``UNSCOREABLE`` tier, deliberately, and not a tier of its own. That tier
#: already carries exactly this argument - "above ``NOT_WORTHWHILE`` because it
#: may yet turn out to be worth doing; below ``VIABLE`` because nothing about it
#: has been established" - and an unscored campaign is the same statement about
#: an even earlier moment. Inventing a fourth tier here would be a second
#: opinion about the unknown, and the two would drift.
#:
#: The rest of the tuple is what "nothing is known" looks like in each of
#: :func:`rank_key`'s remaining components: no margin, no break-even, no
#: capacity, and a content type that sorts before every real one so the key is
#: total.
_UNSCORED_KEY: Final[tuple[Any, ...]] = (
    _VERDICT_ORDER[ScoreVerdict.UNSCOREABLE],
    1,
    Decimal(0),
    _NO_BREAK_EVEN,
    0,
    "",
)


def rank_key_of(score: CampaignScore | None) -> tuple[Any, ...]:
    """:func:`rank_key`, for a caller that may not have a score at all.

    The sweeper is that caller: it orders work by the campaign it belongs to,
    and a campaign at ``DISCOVERED`` has not been priced yet - being priced is
    what the sweep is about to do to it. Ranking those last would make the
    order self-fulfilling, because a campaign that is never advanced is never
    scored, and never learns it was the best one available.
    """
    return _UNSCORED_KEY if score is None else rank_key(score)
