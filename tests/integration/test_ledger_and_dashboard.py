"""The money page, against a real database.

:mod:`tests.unit.test_ledger` covers the arithmetic. This covers the reading -
the part that cannot be tested against a fake, because every property worth
holding down here is a property of a ``GROUP BY``:

* an estimated cost and a billed one are summed into different columns;
* a ``PARTIAL`` payout's ``amount`` is what arrived while its
  ``expected_amount`` is what was claimed, and reading the wrong one turns a
  half-paid campaign into one that owes half;
* credited views come from the newest observation that *carries* one, over
  every post at once rather than one query per post;
* and a campaign nobody has measured comes back with ``None``, not ``0``.

The faults half is here too, for the same reason: ``AttentionStore.broken``
counts seven states across six tables, and a mistyped state string would return
a confident zero rather than an error.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy.orm import Session

from cros.core.domain.enums import (
    AssetState,
    ClipState,
    CostCategory,
    EvidenceSource,
    PayoutState,
    PostState,
)
from cros.core.ports.usage import Money, Usage
from cros.infrastructure.postgres.attention import attention_store
from cros.infrastructure.postgres.costs import cost_store
from cros.infrastructure.postgres.ledger import ledger_store
from cros.infrastructure.postgres.models import Account, Asset, Campaign, Clip, Metric, Payout, Post

pytestmark = pytest.mark.integration

NOW = datetime.now(UTC)


# --- Fixtures built by hand, because the shapes matter ----------------------


def _campaign(session: Session, title: str = "a campaign") -> uuid.UUID:
    row = Campaign(
        source="test-source",
        external_id=f"ext-{uuid.uuid4().hex[:12]}",
        title=title,
        raw_brief=f"brief {uuid.uuid4().hex}",
        content_hash=uuid.uuid4().hex * 2,
        state="ACTIVE",
        discovered_at=NOW,
    )
    session.add(row)
    session.flush()
    return row.id


def _spend(
    session: Session,
    campaign_id: uuid.UUID | None,
    amount: str,
    *,
    estimate: bool = False,
) -> None:
    cost_store.record(
        session,
        Usage(
            provider="test-provider",
            category=CostCategory.LLM,
            cost=Money.of(amount),
            is_estimate=estimate,
            provider_request_id=uuid.uuid4().hex,
        ),
        campaign_id=campaign_id,
    )


def _asset(session: Session, *, state: str, changed_at: datetime | None = None) -> uuid.UUID:
    row = Asset(
        source_url=f"https://example.com/{uuid.uuid4().hex}",
        media_type="video/mp4",
        state=state,
        state_changed_at=changed_at or NOW,
    )
    session.add(row)
    session.flush()
    return row.id


def _clip(session: Session, campaign_id: uuid.UUID | None, *, state: str) -> uuid.UUID:
    row = Clip(
        campaign_id=campaign_id,
        content_type="A_DIRECT_CLIP",
        state=state,
        state_changed_at=NOW,
    )
    session.add(row)
    session.flush()
    return row.id


def _account(session: Session) -> uuid.UUID:
    row = Account(platform="youtube", handle=f"@t{uuid.uuid4().hex[:8]}", health="HEALTHY")
    session.add(row)
    session.flush()
    return row.id


def _post(
    session: Session,
    campaign_id: uuid.UUID,
    account_id: uuid.UUID,
    *,
    state: str = PostState.LIVE.value,
) -> uuid.UUID:
    row = Post(
        clip_id=_clip(session, campaign_id, state=ClipState.PUBLISHED.value),
        account_id=account_id,
        campaign_id=campaign_id,
        platform="youtube",
        mode="OFFICIAL_API",
        state=state,
        state_changed_at=NOW,
        published_at=NOW,
        idempotency_key=uuid.uuid4().hex,
    )
    session.add(row)
    session.flush()
    return row.id


#: ``views=`` left alone means "the platform saw what the campaign credited",
#: which is the shorthand most of these tests want. The cases that care about
#: the two disagreeing - which is the normal state of a live post - say so.
_SAME_AS_CREDITED: Any = object()


def _metric(
    session: Session,
    post_id: uuid.UUID,
    *,
    credited: int | None,
    observed_at: datetime,
    views: Any = _SAME_AS_CREDITED,
) -> None:
    session.add(
        Metric(
            post_id=post_id,
            observed_at=observed_at,
            evidence_source=EvidenceSource.HUMAN_ENTRY.value,
            views=credited if views is _SAME_AS_CREDITED else views,
            credited_views=credited,
        )
    )
    session.flush()


def _payout(
    session: Session,
    campaign_id: uuid.UUID,
    *,
    amount: str,
    expected: str | None,
    state: str,
) -> None:
    session.add(
        Payout(
            campaign_id=campaign_id,
            amount=Money.of(amount).amount,
            expected_amount=Money.of(expected).amount if expected is not None else None,
            evidence_source=EvidenceSource.HUMAN_ENTRY.value,
            state=state,
            state_changed_at=NOW,
            idempotency_key=uuid.uuid4().hex,
        )
    )
    session.flush()


def _line_for(session: Session, campaign_id: uuid.UUID):  # type: ignore[no-untyped-def]
    ledger = ledger_store.ledger(session)
    matching = [line for line in ledger.campaigns if line.campaign_id == campaign_id]
    assert matching, f"campaign {campaign_id} is missing from the ledger"
    return matching[0]


class TestSpendIsSplitByHowWellItIsKnown:
    def test_billed_and_estimated_land_in_different_columns(self, db_session: Session) -> None:
        campaign_id = _campaign(db_session)
        _spend(db_session, campaign_id, "1.00")
        _spend(db_session, campaign_id, "0.25", estimate=True)

        line = _line_for(db_session, campaign_id)

        assert line.spend.actual == Money.of("1.00")
        assert line.spend.estimated == Money.of("0.25")
        assert not line.spend.is_measured

    def test_a_cost_with_no_campaign_is_unattributed_rather_than_dropped(
        self, db_session: Session
    ) -> None:
        """Footage indexed before a brief claimed it cost real money, and a
        total that quietly omitted it would understate the operation.

        Attached to an asset and to no campaign, because that is the shape the
        situation actually has - and because ``cost_store`` refuses a cost with
        no entity at all, which is the right refusal and not the case here.
        """
        before = ledger_store.ledger(db_session).unattributed.actual
        cost_store.record(
            db_session,
            Usage(
                provider="test-provider",
                category=CostCategory.TRANSCRIPTION,
                cost=Money.of("0.40"),
                provider_request_id=uuid.uuid4().hex,
            ),
            asset_id=_asset(db_session, state=AssetState.INDEXED.value),
        )

        after = ledger_store.ledger(db_session).unattributed.actual

        assert after == before + Money.of("0.40")


class TestPayoutsAreReadTheRightWayRound:
    def test_expected_comes_from_the_claim_and_received_from_what_arrived(
        self, db_session: Session
    ) -> None:
        campaign_id = _campaign(db_session)
        _payout(
            db_session,
            campaign_id,
            amount="15.00",
            expected="40.00",
            state=PayoutState.PARTIAL.value,
        )

        line = _line_for(db_session, campaign_id)

        assert line.expected == Money.of("40.00")
        assert line.received == Money.of("15.00")
        assert line.outstanding == Money.of("25.00")

    def test_money_that_never_arrived_is_claimed_and_not_received(
        self, db_session: Session
    ) -> None:
        campaign_id = _campaign(db_session)
        _payout(
            db_session,
            campaign_id,
            amount="30.00",
            expected="30.00",
            state=PayoutState.MISSING.value,
        )

        line = _line_for(db_session, campaign_id)

        assert line.expected == Money.of("30.00")
        assert line.received == Money.zero()
        assert line.net == Money.of("0.00") - line.spend.total


class TestCreditedViews:
    def test_the_newest_observation_that_carries_a_number_wins(
        self, db_session: Session
    ) -> None:
        """A public view count read an hour ago carries no credited figure, and
        letting its silence overwrite yesterday's credited 1,200 would turn
        "they credited 1,200" back into "nobody has told us"."""
        campaign_id = _campaign(db_session)
        post_id = _post(db_session, campaign_id, _account(db_session))
        _metric(db_session, post_id, credited=1200, observed_at=NOW - timedelta(days=1))
        _metric(db_session, post_id, credited=None, observed_at=NOW)

        assert _line_for(db_session, campaign_id).views == 1200

    def test_a_campaign_nobody_measured_has_no_views(self, db_session: Session) -> None:
        campaign_id = _campaign(db_session)
        _spend(db_session, campaign_id, "0.10")

        line = _line_for(db_session, campaign_id)

        assert line.views is None
        assert not line.is_measured

    def test_views_add_up_across_a_campaigns_posts(self, db_session: Session) -> None:
        campaign_id = _campaign(db_session)
        account_id = _account(db_session)
        for credited in (100, 250):
            post_id = _post(db_session, campaign_id, account_id)
            _metric(db_session, post_id, credited=credited, observed_at=NOW)

        assert _line_for(db_session, campaign_id).views == 350


class TestViewsSeenOnThePlatform:
    """The count that exists first, and for weeks is the only one there is."""

    def test_a_post_read_but_never_credited_still_has_views(
        self, db_session: Session
    ) -> None:
        """The defect this was written for. Three live posts had been polled
        every ten minutes for two days, 235 views on file between them, and the
        page said "nothing measured yet" - because it summed the column only a
        campaign platform fills."""
        campaign_id = _campaign(db_session)
        post_id = _post(db_session, campaign_id, _account(db_session))
        _metric(db_session, post_id, credited=None, views=195, observed_at=NOW)

        line = _line_for(db_session, campaign_id)

        assert line.observed_views == 195
        assert line.views is None

    def test_the_newest_reading_that_carries_a_view_count_wins(
        self, db_session: Session
    ) -> None:
        """The mirror of the credited rule, and needed for the same reason: a
        human typing a credited figure in writes a row with no view count, and
        its silence must not erase what the platform said an hour earlier."""
        campaign_id = _campaign(db_session)
        post_id = _post(db_session, campaign_id, _account(db_session))
        _metric(db_session, post_id, credited=None, views=195, observed_at=NOW - timedelta(hours=1))
        _metric(db_session, post_id, credited=40, views=None, observed_at=NOW)

        line = _line_for(db_session, campaign_id)

        assert line.observed_views == 195
        assert line.views == 40

    def test_views_seen_add_up_across_a_campaigns_posts(self, db_session: Session) -> None:
        campaign_id = _campaign(db_session)
        account_id = _account(db_session)
        for seen in (195, 35, 5):
            post_id = _post(db_session, campaign_id, account_id)
            _metric(db_session, post_id, credited=None, views=seen, observed_at=NOW)

        assert _line_for(db_session, campaign_id).observed_views == 235

    def test_a_campaign_nobody_looked_at_has_no_view_count(self, db_session: Session) -> None:
        campaign_id = _campaign(db_session)
        _spend(db_session, campaign_id, "0.10")

        assert _line_for(db_session, campaign_id).observed_views is None


class TestWorkCounts:
    def test_live_posts_are_counted_apart_from_all_posts(self, db_session: Session) -> None:
        campaign_id = _campaign(db_session)
        account_id = _account(db_session)
        _post(db_session, campaign_id, account_id, state=PostState.LIVE.value)
        _post(db_session, campaign_id, account_id, state=PostState.FAILED.value)

        line = _line_for(db_session, campaign_id)

        assert line.posts == 2
        assert line.live_posts == 1


class TestBrokenCountsRealRows:
    """Seven terminal states over six tables. A mistyped state string here
    would return a confident zero rather than raising, which is the failure
    mode this whole feature exists to end."""

    def test_a_failed_asset_is_counted(self, db_session: Session) -> None:
        before = attention_store.broken(db_session).assets.count
        _asset(db_session, state=AssetState.FAILED.value)

        assert attention_store.broken(db_session).assets.count == before + 1

    def test_a_clip_that_failed_qc_is_counted(self, db_session: Session) -> None:
        before = attention_store.broken(db_session).clips.count
        _clip(db_session, _campaign(db_session), state=ClipState.QC_FAILED.value)

        assert attention_store.broken(db_session).clips.count == before + 1

    def test_a_post_the_platform_refused_is_counted(self, db_session: Session) -> None:
        before = attention_store.broken(db_session).posts.count
        _post(
            db_session,
            _campaign(db_session),
            _account(db_session),
            state=PostState.FAILED.value,
        )

        assert attention_store.broken(db_session).posts.count == before + 1

    def test_money_that_stopped_moving_is_counted(self, db_session: Session) -> None:
        before = attention_store.broken(db_session).payouts.count
        campaign_id = _campaign(db_session)
        _payout(
            db_session,
            campaign_id,
            amount="30.00",
            expected="30.00",
            state=PayoutState.MISSING.value,
        )

        assert attention_store.broken(db_session).payouts.count == before + 1

    def test_a_part_payment_is_not_a_fault(self, db_session: Session) -> None:
        """The campaign is still paying, and reconciliation explains the number.
        Counting it as broken would put an ordinary event in the panel the
        operator is meant to trust as exceptional."""
        before = attention_store.broken(db_session).payouts.count
        _payout(
            db_session,
            _campaign(db_session),
            amount="15.00",
            expected="40.00",
            state=PayoutState.PARTIAL.value,
        )

        assert attention_store.broken(db_session).payouts.count == before

    def test_a_fault_carries_how_long_it_has_been_one(self, db_session: Session) -> None:
        _asset(db_session, state=AssetState.FAILED.value, changed_at=NOW - timedelta(days=9))

        broken = attention_store.broken(db_session)

        assert broken.assets.since is not None
        assert broken.assets.days_waiting(NOW) is not None
        assert broken.assets.days_waiting(NOW) >= 9
