"""What the automation did, folded per campaign (phase 8).

The sweeper's ordering is a *claim*: this campaign is the best use of the next
hour. Nothing in CROS checked that claim against anything until this existed,
and a calibrated expected value - the thing that should eventually replace the
break-even proxy - cannot be built without it.

Two judgements are pinned here, and both are about refusing to flatten a
distinction: an unmeasured campaign has not earned zero, and an attempt with no
recorded outcome is not the same as one that moved.
"""

from __future__ import annotations

import uuid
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
from cros.core.economics.models import CampaignScore
from cros.core.ports.usage import Money
from cros.core.services.sweep_report import SweepTally, build

pytestmark = pytest.mark.unit

NOW = datetime(2026, 8, 27, 12, 0, tzinfo=UTC)


def _score(verdict: ScoreVerdict = ScoreVerdict.VIABLE, *, break_even: int | None = None):
    return CampaignScore(
        verdict=verdict,
        content_type=ContentType.CREATIVE_CLIP,
        payout_model=PayoutModel.PER_THOUSAND_VIEWS,
        currency="USD",
        cost_per_clip=Money(Decimal("0.10"), "USD"),
        revenue_per_unit=Money(Decimal("2"), "USD"),
        margin_per_unit=None,
        break_even_views=break_even,
        brief_minimum_views=None,
        capacity_posts=None,
        saturation=SaturationLevel.UNKNOWN,
        confidence=ConfidenceLevel.NO_DATA,
        observation_count=0,
        expected_value=None,
        factors=(),
        policy_version="test+000000000000",
        scored_at=NOW,
    )


def _tally(campaign_id, *, attempts: int, stalls: int = 0, last_stall: str | None = None):
    return SweepTally(
        entity_id=uuid.uuid4(),
        entity_type="clip",
        campaign_id=campaign_id,
        attempts=attempts,
        stalls=stalls,
        last_stall=last_stall,
    )


def _build(*tallies, titles=None, scores=None, earned=None):
    return build(
        tallies,
        days=7,
        titles=titles or {},
        scores=scores or {},
        earned=earned or {},
    )


class TestFolding:
    def test_every_entity_of_one_campaign_becomes_one_row(self) -> None:
        campaign = uuid.uuid4()

        report = _build(_tally(campaign, attempts=3), _tally(campaign, attempts=2, stalls=2))

        [row] = report.work
        assert row.entities == 2
        assert row.attempts == 5
        assert row.stalls == 2

    def test_work_with_no_campaign_is_kept_rather_than_dropped(self) -> None:
        """Footage ingested before anybody decided what it was for is still work
        the machine did. Hiding it would make the totals disagree with the log
        it was read from."""
        report = _build(_tally(None, attempts=4))

        [row] = report.work
        assert row.campaign_id is None
        assert row.attempts == 4
        assert report.attempts == 4

    def test_the_most_recent_stall_is_the_one_reported(self) -> None:
        """A reader wants "what is stopping this campaign", not a list of six."""
        campaign = uuid.uuid4()

        report = _build(_tally(campaign, attempts=1, stalls=1, last_stall="no transcriber"))

        assert report.work[0].last_stall == "no transcriber"


class TestMoved:
    def test_it_is_what_the_two_recorded_counts_leave_over(self) -> None:
        campaign = uuid.uuid4()

        report = _build(_tally(campaign, attempts=9, stalls=4))

        assert report.work[0].moved == 5
        assert report.moved == 5

    def test_a_campaign_that_never_moves_is_visible_as_such(self) -> None:
        """The sentence this whole feature exists to produce: near the top of
        the ranking, many attempts, nothing achieved."""
        campaign = uuid.uuid4()

        report = _build(
            _tally(campaign, attempts=6, stalls=6, last_stall="No transcription client"),
            scores={campaign: _score(break_even=400)},
        )

        row = report.work[0]
        assert (row.verdict, row.attempts, row.moved) == ("VIABLE", 6, 0)
        assert row.last_stall == "No transcription client"


class TestEarned:
    def test_a_campaign_nobody_has_measured_reports_nothing_not_zero(self) -> None:
        """Zero would be a claim about the campaign. ``None`` is a claim about
        the record, and the record is what is actually missing."""
        campaign = uuid.uuid4()

        report = _build(_tally(campaign, attempts=1))

        assert report.work[0].earned is None
        assert report.anything_measured is False

    def test_a_recorded_payout_is_carried_through(self) -> None:
        campaign = uuid.uuid4()

        report = _build(
            _tally(campaign, attempts=1),
            earned={campaign: Money(Decimal("12.50"), "USD")},
        )

        assert report.work[0].earned == Money(Decimal("12.50"), "USD")
        assert report.anything_measured is True


class TestOrder:
    def test_it_reads_in_the_order_the_sweeper_chose(self) -> None:
        """The same ranking key, so the report and the tick cannot disagree
        about which campaign was worth the hour."""
        viable, losing = uuid.uuid4(), uuid.uuid4()

        report = _build(
            _tally(losing, attempts=9),
            _tally(viable, attempts=1),
            scores={
                viable: _score(break_even=400),
                losing: _score(ScoreVerdict.NOT_WORTHWHILE),
            },
        )

        assert [row.campaign_id for row in report.work] == [viable, losing]

    def test_within_one_tier_the_busiest_campaign_comes_first(self) -> None:
        quiet, busy = uuid.uuid4(), uuid.uuid4()

        report = _build(_tally(quiet, attempts=1), _tally(busy, attempts=20))

        assert report.work[0].campaign_id == busy

    def test_reporting_nothing_is_not_an_error(self) -> None:
        report = _build()

        assert report.work == ()
        assert report.attempts == 0
        assert report.anything_measured is False
