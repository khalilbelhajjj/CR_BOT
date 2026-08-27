"""What a campaign's page said, written down and read back (SPEC 18).

Against a real database rather than a fake, for the reason the rest of the
storage tests are: the guarantees being claimed here are the table's, not the
class's. That a second reading does not overwrite the first is enforced by
there being no UPDATE anywhere; that an approval rate of 14 cannot be stored
where 0.14 was meant is enforced by a check constraint. Neither is visible in
a mock.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from cros.cli import market as market_cli
from cros.core.domain.enums import CampaignState, EvidenceSource
from cros.core.economics.market import MarketSnapshot, Reachability
from cros.core.ports.usage import Money
from cros.infrastructure.postgres.campaign_market import campaign_market_store
from cros.infrastructure.postgres.models import Campaign, CampaignMarket

pytestmark = pytest.mark.integration

NOW = datetime(2026, 8, 27, 12, 0, tzinfo=UTC)


def _money(amount: str) -> Money:
    return Money(amount=Decimal(amount), currency="USD")


@pytest.fixture
def campaign_id(db_session: Session) -> uuid.UUID:
    campaign = Campaign(
        source="test-source",
        external_id=f"ext-{uuid.uuid4().hex[:12]}",
        title="Boxer AI - Clipping",
        raw_brief=f"brief {uuid.uuid4().hex}",
        content_hash=uuid.uuid4().hex * 2,
        state=CampaignState.ACTIVE.value,
        discovered_at=NOW,
    )
    db_session.add(campaign)
    db_session.flush()
    return campaign.id


@pytest.fixture
def cli(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Point the CLI at the rolled-back session instead of a real scope."""

    @contextmanager
    def _scope() -> Iterator[Session]:
        yield db_session

    monkeypatch.setattr(market_cli, "session_scope", _scope)
    yield


class TestTheStore:
    def test_a_reading_comes_back_as_it_went_in(
        self, db_session: Session, campaign_id: uuid.UUID
    ) -> None:
        campaign_market_store.record(
            db_session,
            campaign_id,
            MarketSnapshot(
                approval_rate=Decimal("0.1400"),
                pool_total=_money("2000"),
                pool_spent=_money("1166"),
                submissions=594,
                top_submission_views=9_065,
                total_views=404_500,
            ),
            observed_at=NOW,
        )

        assert campaign_market_store.latest(db_session, campaign_id) == MarketSnapshot(
            approval_rate=Decimal("0.1400"),
            pool_total=_money("2000.000000"),
            pool_spent=_money("1166.000000"),
            submissions=594,
            top_submission_views=9_065,
            total_views=404_500,
        )

    def test_a_page_nobody_has_read_is_none_not_an_empty_snapshot(
        self, db_session: Session, campaign_id: uuid.UUID
    ) -> None:
        """Nobody looked, and the page said nothing, are different facts, and
        the assessment treats them differently."""
        assert campaign_market_store.latest(db_session, campaign_id) is None

    def test_a_second_reading_is_added_rather_than_replacing_the_first(
        self, db_session: Session, campaign_id: uuid.UUID
    ) -> None:
        """The whole point of the table: a pool 14% spent last week and 90%
        spent today has a history, and an UPDATE would have thrown it away."""
        campaign_market_store.record(
            db_session,
            campaign_id,
            MarketSnapshot(pool_total=_money("2000"), pool_spent=_money("280")),
            observed_at=NOW - timedelta(days=7),
        )
        campaign_market_store.record(
            db_session,
            campaign_id,
            MarketSnapshot(pool_total=_money("2000"), pool_spent=_money("1800")),
            observed_at=NOW,
        )

        rows = db_session.execute(
            select(CampaignMarket)
            .where(CampaignMarket.campaign_id == campaign_id)
            .order_by(CampaignMarket.observed_at)
        ).scalars()
        assert [row.pool_spent for row in rows] == [Decimal("280.000000"), Decimal("1800.000000")]

    def test_latest_is_the_newest_observation_not_the_newest_row(
        self, db_session: Session, campaign_id: uuid.UUID
    ) -> None:
        """Readings can be entered out of order - somebody types in yesterday's
        page today - and the answer must still be the newest thing observed."""
        campaign_market_store.record(
            db_session, campaign_id, MarketSnapshot(submissions=594), observed_at=NOW
        )
        campaign_market_store.record(
            db_session,
            campaign_id,
            MarketSnapshot(submissions=4),
            observed_at=NOW - timedelta(days=30),
        )

        latest = campaign_market_store.latest(db_session, campaign_id)
        assert latest is not None
        assert latest.submissions == 594

    def test_a_reading_is_human_entry_until_a_platform_publishes_one(
        self, db_session: Session, campaign_id: uuid.UUID
    ) -> None:
        """Whop has no endpoint for this and forbids scraping it, so every row
        in this table came off a screen somebody was looking at. The column has
        to say so rather than let a later reader assume an API produced it."""
        row = campaign_market_store.record(
            db_session, campaign_id, MarketSnapshot(submissions=4), observed_at=NOW
        )

        assert row.evidence_source == EvidenceSource.HUMAN_ENTRY.value

    def test_an_amount_cannot_be_stored_without_its_currency(
        self, db_session: Session, campaign_id: uuid.UUID
    ) -> None:
        """A pool of 2000 that does not say of what cannot be compared with
        anything, so the database refuses it rather than assuming dollars."""
        with pytest.raises(IntegrityError), db_session.begin_nested():
            db_session.add(
                CampaignMarket(
                    campaign_id=campaign_id,
                    observed_at=NOW,
                    evidence_source=EvidenceSource.HUMAN_ENTRY.value,
                    pool_total=Decimal("2000"),
                    currency=None,
                )
            )

    def test_a_percentage_stored_where_a_fraction_belongs_is_refused(
        self, db_session: Session, campaign_id: uuid.UUID
    ) -> None:
        """14 instead of 0.14 would make a campaign look fourteen times better
        than it is, so it is caught at the column and not only in Python."""
        with pytest.raises(IntegrityError), db_session.begin_nested():
            db_session.add(
                CampaignMarket(
                    campaign_id=campaign_id,
                    observed_at=NOW,
                    evidence_source=EvidenceSource.HUMAN_ENTRY.value,
                    approval_rate=Decimal("14"),
                )
            )


class TestTheCommand:
    def test_recording_boxer_ai_refuses_it_on_its_own_numbers(
        self,
        cli: None,
        campaign_id: uuid.UUID,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """The case the module exists for, end to end: $1 per thousand, paid at
        30,000 views, and the best clipper on the whole campaign at 205."""
        code = market_cli.main(
            [
                "--record",
                str(campaign_id),
                "--top-views",
                "205",
                "--min-views",
                "30000",
                "--submissions",
                "4",
            ]
        )

        out = capsys.readouterr().out
        assert code == 0
        assert Reachability.UNREACHABLE.value in out
        assert "205" in out
        assert "30,000" in out
        assert "would not spend a clip" in out

    def test_the_floor_typed_off_the_page_is_kept_and_not_just_printed(
        self,
        cli: None,
        db_session: Session,
        campaign_id: uuid.UUID,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Boxer AI stated its 30,000-view floor on the listing and nowhere in
        the brief. A floor used once for a printout and then dropped leaves
        scoring with the field's best attempt and nothing to hold it to."""
        market_cli.main(
            ["--record", str(campaign_id), "--top-views", "205", "--min-views", "30000"]
        )
        capsys.readouterr()

        latest = campaign_market_store.latest(db_session, campaign_id)
        assert latest is not None
        assert latest.minimum_views == 30_000

    def test_an_approval_rate_is_typed_as_a_percentage_and_stored_as_a_fraction(
        self,
        cli: None,
        db_session: Session,
        campaign_id: uuid.UUID,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Every campaign page writes 70%, so the conversion happens once at the
        boundary rather than in the head of whoever is typing."""
        market_cli.main(["--record", str(campaign_id), "--approval-rate", "70"])
        capsys.readouterr()

        latest = campaign_market_store.latest(db_session, campaign_id)
        assert latest is not None
        assert latest.approval_rate == Decimal("0.7000")

    def test_an_approval_rate_outside_0_to_100_is_refused_before_the_database(
        self, cli: None, campaign_id: uuid.UUID, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code = market_cli.main(["--record", str(campaign_id), "--approval-rate", "700"])

        assert code == 2
        assert "percentage" in capsys.readouterr().err

    def test_a_record_with_no_numbers_in_it_is_not_a_reading(
        self, cli: None, campaign_id: uuid.UUID, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Storing an empty row would turn nobody-has-looked into the-page-says-
        nothing, and those two are answered differently."""
        code = market_cli.main(["--record", str(campaign_id), "--note", "looked, saw nothing"])

        assert code == 2
        assert "nothing was given" in capsys.readouterr().err

    def test_showing_a_campaign_nobody_has_read_says_so_and_how_to_fix_it(
        self, cli: None, campaign_id: uuid.UUID, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code = market_cli.main(["--show", str(campaign_id)])

        out = capsys.readouterr().out
        assert code == 0
        assert "Nobody has recorded" in out
        assert "--record" in out

    def test_an_unknown_campaign_is_an_error_not_a_new_row(
        self, cli: None, db_session: Session, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Market readings hang off a campaign; one filed against an id that is
        not there would be unreachable data nobody ever reads back."""
        missing = uuid.uuid4()

        code = market_cli.main(["--record", str(missing), "--top-views", "205"])

        assert code == 1
        assert "campaign not found" in capsys.readouterr().err
        assert campaign_market_store.latest(db_session, missing) is None
