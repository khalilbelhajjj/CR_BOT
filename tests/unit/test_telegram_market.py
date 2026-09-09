"""Typing a campaign page's numbers in from the phone.

The gap this closes: the economic engine has always known what to do with an
approval rate, a payout floor and what the best submission actually reached,
and the only way to hand it those numbers was a CLI on the operator's laptop.
So the engine scored almost every campaign with ``market=None`` and reported
``acceptance_rate_unknown`` - a judgement withheld for want of a keyboard
nobody was sitting at, about a page being read on a phone.

These tests are about the parsing and the card, which is where a phone command
goes wrong: a mistyped key that records nothing, a floor dropped in silence, a
currency typed after the amount it applies to.
"""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest

from cros.control.render import market_card
from cros.control.views import MarketReadingView
from cros.core.economics.market import (
    MarketSnapshot,
    Reachability,
    approval_fraction,
    assess,
    brief_floor,
    hardest_floor,
)
from cros.infrastructure.telegram.updates import _market_reading

pytestmark = pytest.mark.unit


def _reading(argument: str) -> MarketSnapshot:
    snapshot, _ = _market_reading(argument.split())
    return snapshot


class TestReadingWhatTheOperatorTyped:
    def test_the_boxer_ai_line_as_it_would_be_typed(self) -> None:
        snapshot = _reading("approval=14 top=205 min=30000 pool=2000 spent=63 subs=4")

        assert snapshot.approval_rate == Decimal("0.14")
        assert snapshot.top_submission_views == 205
        assert snapshot.minimum_views == 30_000
        assert snapshot.submissions == 4
        assert snapshot.pool_remaining is not None
        assert snapshot.pool_remaining.amount == Decimal("1937")

    def test_an_approval_rate_is_a_percentage_not_a_fraction(self) -> None:
        """``14`` is what the page says. Recording 14 as the fraction would
        make the campaign look fourteen times better than it is."""
        assert _reading("approval=14").approval_rate == Decimal("0.14")

    def test_a_view_count_may_be_typed_with_separators(self) -> None:
        """Nobody copying 30,000 off a page retypes it without the comma."""
        assert _reading("min=30,000").minimum_views == 30_000

    def test_a_note_takes_the_rest_of_the_line(self) -> None:
        snapshot, note = _market_reading(["top=205", "note=nobody", "paid", "yet"])

        assert snapshot.top_submission_views == 205
        assert note == "nobody paid yet"

    def test_a_currency_typed_after_the_amount_still_applies_to_it(self) -> None:
        """A phone is not a place to learn about argument order."""
        snapshot = _reading("pool=2000 spent=63 currency=eur")

        assert snapshot.pool_total is not None
        assert snapshot.pool_total.currency == "EUR"
        assert snapshot.pool_spent is not None
        assert snapshot.pool_spent.currency == "EUR"


class TestRefusingRatherThanDropping:
    """An unknown key must not be recorded as nothing.

    The expensive direction: ``min=30000`` mistyped as ``minimum=30000`` and
    silently dropped leaves CROS scoring against no threshold at all, which
    reads as CLEARED - a silent yes on a campaign nobody is clearing.
    """

    def test_an_unknown_key_is_refused(self) -> None:
        with pytest.raises(ValueError, match="minimum"):
            _reading("minimum=30000")

    def test_a_bare_word_is_refused(self) -> None:
        with pytest.raises(ValueError, match="key=value"):
            _reading("30000")

    def test_a_view_count_that_is_not_a_number_is_refused(self) -> None:
        with pytest.raises(ValueError, match="whole number"):
            _reading("top=lots")

    def test_an_approval_rate_over_a_hundred_percent_is_refused(self) -> None:
        with pytest.raises(ValueError):
            _reading("approval=140")


class TestTheFloorTheVerdictIsJudgedAgainst:
    def test_the_page_and_the_brief_disagreeing_takes_the_harder(self) -> None:
        """The page routinely states a threshold the brief left out, and the
        one that flatters the campaign is never the one to use."""
        assert hardest_floor(30_000, 2_000) == 30_000

    def test_no_floor_anywhere_is_none_rather_than_zero(self) -> None:
        assert hardest_floor(None, None) is None

    def test_a_brief_stating_no_minimum_contributes_nothing(self) -> None:
        assert brief_floor(object()) is None

    def test_a_percentage_outside_the_range_is_refused_at_the_boundary(self) -> None:
        with pytest.raises(ValueError, match="between 0 and 100"):
            approval_fraction(-1)


class TestWhatComesBackToThePhone:
    def _card(self, snapshot: MarketSnapshot, *, floor: int | None) -> str:
        return market_card(
            MarketReadingView(
                campaign_id=uuid.UUID("00000000-0000-0000-0000-0000000000ff"),
                title="Boxer AI",
                snapshot=snapshot,
                verdict=assess(snapshot, minimum_views=floor, rate_per_thousand=Decimal("1")),
                floor=floor,
                score=None,
                moved_to="SCORING",
            )
        )

    def test_the_refusal_leads_and_says_why(self) -> None:
        card = self._card(MarketSnapshot(top_submission_views=205, submissions=4), floor=30_000)

        assert "NO UNREACHABLE" in card
        assert "0.7%" in card
        assert "would not spend a clip" in card

    def test_the_floor_it_judged_against_is_on_the_card(self) -> None:
        """A verdict about an unstated threshold is one nobody can check."""
        card = self._card(MarketSnapshot(top_submission_views=205), floor=30_000)

        assert "30,000 views" in card

    def test_a_reading_with_no_floor_says_so_rather_than_implying_one(self) -> None:
        card = self._card(MarketSnapshot(top_submission_views=205), floor=None)

        assert "No payout floor is on file" in card

    def test_an_unpriced_campaign_says_the_reading_is_kept(self) -> None:
        """Recorded before parsing is normal, and it is not an error."""
        card = self._card(MarketSnapshot(approval_rate=Decimal("0.14")), floor=None)

        assert "scoring will use it" in card

    def test_a_cleared_campaign_is_not_told_to_stand_down(self) -> None:
        card = self._card(MarketSnapshot(top_submission_views=10_847), floor=2_000)

        assert Reachability.CLEARED.value in card
        assert "would not spend a clip" not in card

    def test_the_id_is_on_the_card_so_the_next_command_can_use_it(self) -> None:
        card = self._card(MarketSnapshot(top_submission_views=205), floor=30_000)

        assert card.rstrip().endswith("id 00000000-0000-0000-0000-0000000000ff")
