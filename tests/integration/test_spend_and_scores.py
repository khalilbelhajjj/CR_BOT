"""Spend aggregation and score storage against a real database.

Both are aggregates, and an aggregate is exactly the kind of thing that reads
correctly and computes something else. Two properties matter:

**A spend total never crosses a currency.** There is no FX rate anywhere in
CROS, so a total that summed dollars and euros would be a fabricated number
dressed as bookkeeping. Rows in other currencies are excluded, not converted.

**Scores accumulate.** ``campaign_scores`` is append-only, so "the current
score" is the newest row rather than a flag that something has to remember to
clear.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.orm import Session

from cros.core.domain.enums import (
    ConfidenceLevel,
    ContentType,
    CostCategory,
    SaturationLevel,
    ScoreVerdict,
)
from cros.core.domain.rules_spec import PayoutModel
from cros.core.economics.models import CampaignScore, ScoreFactor, ScoreImpact
from cros.core.ports.usage import Money, Usage
from cros.infrastructure.postgres.costs import cost_store
from cros.infrastructure.postgres.models import Campaign
from cros.infrastructure.postgres.scores import score_store

pytestmark = pytest.mark.integration

#: The real clock, deliberately, where every other suite freezes time.
#:
#: ``spend_since`` totals ``costs`` rows whose ``occurred_at`` the database
#: stamps with *its* clock, and the windows below are relative to today. A
#: hardcoded instant therefore dates the whole class: pinned to 2026-08-16 it
#: passed on the day it was written and began failing the next midnight UTC,
#: because a spend recorded "now" had drifted past the "tomorrow" window that
#: was supposed to exclude it. Anything here that needs a *fixed* instant
#: should freeze its own, not re-pin this one.
NOW = datetime.now(UTC)
#: Seconds and microseconds zeroed too. Left in, a spend recorded in the first
#: seconds of a new day lands before "midnight" and drops out of the window.
MIDNIGHT = NOW.replace(hour=0, minute=0, second=0, microsecond=0)


def _campaign(session: Session) -> uuid.UUID:
    campaign = Campaign(
        source="test-source",
        external_id=f"ext-{uuid.uuid4().hex[:12]}",
        title="scored campaign",
        raw_brief=f"brief {uuid.uuid4().hex}",
        content_hash=uuid.uuid4().hex * 2,
        state="SCORING",
        discovered_at=NOW,
    )
    session.add(campaign)
    session.flush()
    return campaign.id


def _spend(
    session: Session,
    campaign_id: uuid.UUID,
    amount: str,
    *,
    currency: str = "USD",
    estimate: bool = False,
    request_id: str | None = None,
) -> None:
    cost_store.record(
        session,
        Usage(
            provider="test-provider",
            category=CostCategory.LLM,
            cost=Money.of(amount, currency),
            is_estimate=estimate,
            provider_request_id=request_id or uuid.uuid4().hex,
        ),
        campaign_id=campaign_id,
    )


def _score(**overrides: object) -> CampaignScore:
    fields: dict[str, object] = {
        "verdict": ScoreVerdict.VIABLE,
        "content_type": ContentType.CREATIVE_CLIP,
        "payout_model": PayoutModel.PER_THOUSAND_VIEWS,
        "currency": "USD",
        "cost_per_clip": Money.of("0.0135"),
        "revenue_per_unit": Money.of("2"),
        "margin_per_unit": None,
        "break_even_views": 7,
        "brief_minimum_views": None,
        "capacity_posts": None,
        "saturation": SaturationLevel.UNKNOWN,
        "confidence": ConfidenceLevel.NO_DATA,
        "observation_count": 0,
        "expected_value": None,
        "factors": (
            ScoreFactor(
                code="break_even_computed",
                label="Break-even at 7 views",
                impact=ScoreImpact.DISCLOSURE,
                detail="A threshold, not a forecast.",
            ),
        ),
        "policy_version": "1.0+abcdef123456",
        "scored_at": NOW,
    }
    fields.update(overrides)
    return CampaignScore(**fields)  # type: ignore[arg-type]


class TestSpendSince:
    """Asserted as deltas.

    ``spend_since`` is a total over the whole ``costs`` table, which is exactly
    what a daily budget needs and exactly what makes an absolute assertion here
    wrong: any other test that booked a spend today would change it. The delta
    is the property under test either way.
    """

    def test_actuals_and_estimates_are_both_counted(self, db_session: Session) -> None:
        """Waiting for actuals would read a day of estimated spend as no spend."""
        campaign_id = _campaign(db_session)
        before = cost_store.spend_since(db_session, MIDNIGHT, currency="USD")

        _spend(db_session, campaign_id, "0.40")
        _spend(db_session, campaign_id, "0.10", estimate=True)
        db_session.flush()

        after = cost_store.spend_since(db_session, MIDNIGHT, currency="USD")
        assert after - before == Money.of("0.50")

    def test_another_currency_is_excluded_not_converted(self, db_session: Session) -> None:
        campaign_id = _campaign(db_session)
        before = cost_store.spend_since(db_session, MIDNIGHT, currency="USD")

        _spend(db_session, campaign_id, "0.40")
        _spend(db_session, campaign_id, "100.00", currency="EUR")
        db_session.flush()

        after = cost_store.spend_since(db_session, MIDNIGHT, currency="USD")
        assert after - before == Money.of("0.40")

    def test_spend_before_the_window_does_not_count(self, db_session: Session) -> None:
        campaign_id = _campaign(db_session)
        tomorrow = MIDNIGHT + timedelta(days=1)
        before = cost_store.spend_since(db_session, tomorrow, currency="USD")

        _spend(db_session, campaign_id, "0.40")
        db_session.flush()

        assert cost_store.spend_since(db_session, tomorrow, currency="USD") == before

    def test_no_spend_is_zero_not_none(self, db_session: Session) -> None:
        """A budget with nothing spent against it must still be a Money."""
        total = cost_store.spend_since(db_session, MIDNIGHT + timedelta(days=365), currency="USD")
        assert total == Money.zero()


class TestScoreStore:
    def test_a_score_is_stored_as_the_engine_produced_it(self, db_session: Session) -> None:
        campaign_id = _campaign(db_session)
        row = score_store.record(
            db_session,
            campaign_id=campaign_id,
            rules_content_hash="a" * 64,
            score=_score(),
        )
        db_session.flush()

        assert row.verdict == ScoreVerdict.VIABLE.value
        assert row.cost_per_clip == Money.of("0.0135").amount
        assert row.break_even_views == 7
        # The absences survive the round trip. A zero here would be a claim.
        assert row.expected_value is None
        assert row.capacity_posts is None
        assert row.factors[0]["code"] == "break_even_computed"

    def test_the_current_score_is_the_newest(self, db_session: Session) -> None:
        campaign_id = _campaign(db_session)
        score_store.record(
            db_session,
            campaign_id=campaign_id,
            rules_content_hash="a" * 64,
            score=_score(policy_version="1.0+000000000000"),
        )
        score_store.record(
            db_session,
            campaign_id=campaign_id,
            rules_content_hash="a" * 64,
            score=_score(
                scored_at=NOW + timedelta(hours=1),
                policy_version="1.1+111111111111",
            ),
        )
        db_session.flush()

        current = score_store.current(db_session, campaign_id)
        assert current is not None
        assert current.policy_version == "1.1+111111111111"

    def test_an_earlier_score_is_not_erased_by_a_later_one(self, db_session: Session) -> None:
        """The score a past decision was taken under has to survive it."""
        campaign_id = _campaign(db_session)
        for hours in (0, 1, 2):
            score_store.record(
                db_session,
                campaign_id=campaign_id,
                rules_content_hash="a" * 64,
                score=_score(scored_at=NOW + timedelta(hours=hours)),
            )
        db_session.flush()

        assert len(score_store.recommended(db_session, limit=10)) >= 3

    def test_only_viable_scores_are_recommended(self, db_session: Session) -> None:
        campaign_id = _campaign(db_session)
        score_store.record(
            db_session,
            campaign_id=campaign_id,
            rules_content_hash="a" * 64,
            score=_score(verdict=ScoreVerdict.NOT_WORTHWHILE),
        )
        db_session.flush()

        assert all(
            row.verdict == ScoreVerdict.VIABLE.value
            for row in score_store.recommended(db_session, limit=50)
        )

    def test_there_is_no_score_before_one_is_taken(self, db_session: Session) -> None:
        assert score_store.current(db_session, _campaign(db_session)) is None
