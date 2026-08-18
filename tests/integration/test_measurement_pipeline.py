"""M7 against a real database: observe, claim, get paid, reconcile.

The property the milestone rests on, and the reason these tests exist against
Postgres rather than fakes: **every number in ``metrics``, ``submissions`` and
``payouts`` was put there by a person who saw it.** Nothing in the pipeline
estimates a view count, infers a verdict from silence, or reads a missing
payment as a payment of zero - and the only way to show that is to drive the
whole thing and look at what the tables end up holding.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import Engine, delete
from sqlalchemy.orm import Session, sessionmaker

from cros.core.domain.enums import (
    AccountHealth,
    CampaignState,
    ClipState,
    EvidenceSource,
    PayoutState,
    PostState,
    PublishMode,
    SubmissionState,
)
from cros.core.domain.events import Actor
from cros.core.domain.rules_spec import PayoutModel, PayoutTerms, RulesSpec
from cros.core.errors import CrosError
from cros.core.ports.brief_parser import ParseResult
from cros.core.ports.usage import Money
from cros.infrastructure.postgres import session as session_module
from cros.infrastructure.postgres.campaign_rules import campaign_rules_store
from cros.infrastructure.postgres.metrics import metric_store
from cros.infrastructure.postgres.models import (
    Account,
    Campaign,
    Clip,
    Metric,
    Payout,
    Post,
    Submission,
)
from cros.infrastructure.postgres.payouts import payout_store
from cros.infrastructure.workers import measurement_tasks

pytestmark = pytest.mark.integration

NOW = datetime(2026, 8, 18, 12, 0, tzinfo=UTC)
PUBLISHED = NOW - timedelta(days=30)
OPERATOR = Actor.human("tests")


@pytest.fixture
def factory(db_engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=db_engine, expire_on_commit=False, future=True)


@pytest.fixture
def wired(
    db_engine: Engine,
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    """The tasks commit for real, so they need the real session scope."""
    monkeypatch.setattr(session_module, "_engine", db_engine)
    monkeypatch.setattr(session_module, "_session_factory", factory)
    yield


@pytest.fixture
def cleanup(factory: sessionmaker[Session]) -> Iterator[list[uuid.UUID]]:
    created: list[uuid.UUID] = []
    yield created

    session = factory()
    try:
        if created:
            posts = [
                row.id
                for row in session.query(Post).filter(Post.clip_id.in_(created)).all()
            ]
            ids = created + posts
            session.execute(delete(Metric).where(Metric.post_id.in_(ids)))
            session.execute(delete(Payout).where(Payout.campaign_id.in_(ids)))
            session.execute(delete(Submission).where(Submission.post_id.in_(ids)))
            session.execute(delete(Post).where(Post.id.in_(ids)))
            session.execute(delete(Post).where(Post.account_id.in_(ids)))
            session.execute(delete(Clip).where(Clip.id.in_(ids)))
            session.execute(delete(Account).where(Account.id.in_(ids)))
            session.execute(delete(Campaign).where(Campaign.id.in_(ids)))
        session.commit()
    finally:
        session.close()


# =============================================================================
# Fixtures that build a published post, because M7 starts where M6 stops
# =============================================================================


def _campaign(
    factory: sessionmaker[Session],
    created: list[uuid.UUID],
    payout: PayoutTerms | None = None,
) -> uuid.UUID:
    session = factory()
    try:
        campaign = Campaign(
            source="test-source",
            external_id=f"ext-{uuid.uuid4().hex[:12]}",
            title="Measurement test campaign",
            raw_brief=f"brief {uuid.uuid4().hex}",
            content_hash=uuid.uuid4().hex * 2,
            state=CampaignState.ACTIVE.value,
            discovered_at=NOW,
        )
        session.add(campaign)
        session.flush()
        if payout is not None:
            campaign_rules_store.save(
                session,
                campaign_id=campaign.id,
                result=ParseResult(
                    rules=RulesSpec(advertiser="Acme", summary="x", payout=payout),
                    parser_version="test-parser",
                    model_id=None,
                    content_hash=uuid.uuid4().hex,
                ),
            )
        session.commit()
        created.append(campaign.id)
        return campaign.id
    finally:
        session.close()


def _live_post(
    factory: sessionmaker[Session],
    created: list[uuid.UUID],
    *,
    campaign_id: uuid.UUID | None,
    published_at: datetime = PUBLISHED,
    platform: str = "tiktok",
) -> uuid.UUID:
    """A post as ``cros.cli.publish --confirm`` leaves it."""
    session = factory()
    try:
        account = Account(
            platform=platform,
            handle=f"@m7-{uuid.uuid4().hex[:8]}",
            health=AccountHealth.HEALTHY.value,
            health_changed_at=NOW,
        )
        clip = Clip(
            content_type="B_CREATIVE_CLIP",
            state=ClipState.PUBLISHED.value,
            campaign_id=campaign_id,
            storage_key="clips/x/clip.mp4",
            duration_s=29.5,
            width=1080,
            height=1920,
        )
        session.add_all([account, clip])
        session.flush()
        post = Post(
            clip_id=clip.id,
            account_id=account.id,
            campaign_id=campaign_id,
            platform=platform,
            mode=PublishMode.ASSISTED.value,
            state=PostState.LIVE.value,
            url="https://example.test/p/1",
            published_at=published_at,
            idempotency_key=f"key-{uuid.uuid4().hex}",
        )
        session.add(post)
        session.commit()
        created.extend([account.id, clip.id, post.id])
        return post.id
    finally:
        session.close()


def _row(factory: sessionmaker[Session], model: type, entity_id: uuid.UUID) -> object:
    session = factory()
    try:
        return session.get(model, entity_id)
    finally:
        session.close()


def _per_thousand(rate: str = "0.50") -> PayoutTerms:
    return PayoutTerms(model_type=PayoutModel.PER_THOUSAND_VIEWS, rate=Decimal(rate))


# =============================================================================


@pytest.mark.usefixtures("wired")
class TestObserving:
    def test_an_observation_lands_as_its_own_row(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        campaign_id = _campaign(factory, cleanup, _per_thousand())
        post_id = _live_post(factory, cleanup, campaign_id=campaign_id)

        measurement_tasks.record_observation(
            post_id,
            actor=OPERATOR,
            evidence_source=EvidenceSource.HUMAN_ENTRY,
            views=12_000,
            credited_views=9_000,
        )
        measurement_tasks.record_observation(
            post_id,
            actor=OPERATOR,
            evidence_source=EvidenceSource.HUMAN_ENTRY,
            views=15_000,
        )

        session = factory()
        try:
            history = metric_store.history_for(session, post_id)
            assert [row.views for row in history] == [12_000, 15_000]
            # The newest row has no credited number; the newest one that *does*
            # is what a payout is priced from.
            assert metric_store.latest_credited_views(session, post_id) == 9_000
        finally:
            session.close()

    def test_an_empty_observation_is_refused(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """Not a measurement of a quiet post - a person who typed nothing."""
        post_id = _live_post(factory, cleanup, campaign_id=None)

        with pytest.raises(CrosError, match="at least one number"):
            measurement_tasks.record_observation(
                post_id, actor=OPERATOR, evidence_source=EvidenceSource.HUMAN_ENTRY
            )

    def test_an_observation_cannot_predate_the_post(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        post_id = _live_post(factory, cleanup, campaign_id=None)

        with pytest.raises(CrosError, match="predate"):
            measurement_tasks.record_observation(
                post_id,
                actor=OPERATOR,
                evidence_source=EvidenceSource.HUMAN_ENTRY,
                observed_at=PUBLISHED - timedelta(days=1),
                views=10,
            )

    def test_a_takedown_quarantines_the_channel_it_happened_on(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """The system may stop trusting a channel by itself; only a person may
        start again."""
        post_id = _live_post(factory, cleanup, campaign_id=None)

        result = measurement_tasks.record_removal(
            post_id, reason="Removed for music rights.", actor=OPERATOR
        )

        post = _row(factory, Post, post_id)
        account = _row(factory, Account, uuid.UUID(result["account_id"]))
        assert post.state == PostState.REMOVED.value
        assert account.health == AccountHealth.QUARANTINE.value
        assert "music rights" in (account.health_reason or "")


@pytest.mark.usefixtures("wired")
class TestClaimingAndBeingPaid:
    def test_the_whole_way_through(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        campaign_id = _campaign(factory, cleanup, _per_thousand("0.50"))
        post_id = _live_post(factory, cleanup, campaign_id=campaign_id)
        measurement_tasks.record_observation(
            post_id,
            actor=OPERATOR,
            evidence_source=EvidenceSource.HUMAN_ENTRY,
            views=50_000,
            credited_views=40_000,
        )

        submission = measurement_tasks.submit_post(
            post_id, actor=OPERATOR, submitted_views=50_000
        )
        outcome = measurement_tasks.record_submission_outcome(
            uuid.UUID(submission["submission_id"]),
            accepted=True,
            reason="Accepted on the dashboard.",
            actor=OPERATOR,
        )

        # 40,000 credited at 0.50 per thousand.
        payout_id = uuid.UUID(outcome["payout_id"])
        payout = _row(factory, Payout, payout_id)
        assert payout.expected_amount == Decimal("20.000000")
        assert payout.state == PayoutState.EXPECTED.value

        paid = measurement_tasks.record_payment(
            payout_id, amount=Money(Decimal("20.00")), actor=OPERATOR
        )
        assert paid["state"] == PayoutState.RECEIVED.value

        result = measurement_tasks.reconcile_campaign(campaign_id, now=NOW)
        assert result.expected_total.amount == Decimal("20.000000")
        assert result.paid_total.amount == Decimal("20.000000")
        assert result.is_settled

    def test_short_payment_is_partial_and_keeps_both_numbers(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        campaign_id = _campaign(factory, cleanup, _per_thousand("0.50"))
        post_id = _live_post(factory, cleanup, campaign_id=campaign_id)
        measurement_tasks.record_observation(
            post_id,
            actor=OPERATOR,
            evidence_source=EvidenceSource.HUMAN_ENTRY,
            credited_views=40_000,
        )
        submission = measurement_tasks.submit_post(post_id, actor=OPERATOR)
        outcome = measurement_tasks.record_submission_outcome(
            uuid.UUID(submission["submission_id"]),
            accepted=True,
            reason="Accepted.",
            actor=OPERATOR,
        )
        payout_id = uuid.UUID(outcome["payout_id"])

        measurement_tasks.record_payment(
            payout_id, amount=Money(Decimal("12.00")), actor=OPERATOR
        )

        payout = _row(factory, Payout, payout_id)
        assert payout.state == PayoutState.PARTIAL.value
        assert payout.amount == Decimal("12.000000")
        assert payout.expected_amount == Decimal("20.000000")

        result = measurement_tasks.reconcile_campaign(campaign_id, now=NOW)
        assert [f.code for f in result.actions] == ["short_paid"]
        assert result.difference.amount == Decimal("8.000000")

    def test_a_dispute_marks_the_submission_too(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        campaign_id = _campaign(factory, cleanup, _per_thousand())
        post_id = _live_post(factory, cleanup, campaign_id=campaign_id)
        measurement_tasks.record_observation(
            post_id,
            actor=OPERATOR,
            evidence_source=EvidenceSource.HUMAN_ENTRY,
            credited_views=10_000,
        )
        submission = measurement_tasks.submit_post(post_id, actor=OPERATOR)
        submission_id = uuid.UUID(submission["submission_id"])
        outcome = measurement_tasks.record_submission_outcome(
            submission_id, accepted=True, reason="Accepted.", actor=OPERATOR
        )
        payout_id = uuid.UUID(outcome["payout_id"])
        measurement_tasks.record_payment(
            payout_id, amount=Money(Decimal("1.00")), actor=OPERATOR
        )

        measurement_tasks.open_dispute(
            payout_id, reason="Credited views do not match the dashboard.", actor=OPERATOR
        )

        assert _row(factory, Payout, payout_id).state == PayoutState.DISPUTED.value
        assert (
            _row(factory, Submission, submission_id).state
            == SubmissionState.DISPUTED.value
        )

    def test_submitting_twice_claims_once(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        campaign_id = _campaign(factory, cleanup, _per_thousand())
        post_id = _live_post(factory, cleanup, campaign_id=campaign_id)

        first = measurement_tasks.submit_post(post_id, actor=OPERATOR)
        second = measurement_tasks.submit_post(post_id, actor=OPERATOR)

        assert first["submission_id"] == second["submission_id"]

    def test_a_post_that_belongs_to_no_campaign_cannot_be_submitted(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        post_id = _live_post(factory, cleanup, campaign_id=None)

        with pytest.raises(CrosError, match="belongs to no campaign"):
            measurement_tasks.submit_post(post_id, actor=OPERATOR)

    def test_a_brief_nobody_can_price_creates_no_expectation(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """And says why, instead of inventing a figure for a payment to be
        compared against."""
        campaign_id = _campaign(factory, cleanup, PayoutTerms())
        post_id = _live_post(factory, cleanup, campaign_id=campaign_id)
        submission = measurement_tasks.submit_post(post_id, actor=OPERATOR)

        outcome = measurement_tasks.record_submission_outcome(
            uuid.UUID(submission["submission_id"]),
            accepted=True,
            reason="Accepted.",
            actor=OPERATOR,
        )

        assert outcome["payout_id"] is None
        assert outcome["unpriceable_because"] == "the brief does not state how it pays"

        session = factory()
        try:
            assert payout_store.for_campaign(session, campaign_id) == []
        finally:
            session.close()

    def test_an_outcome_needs_a_reason(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        campaign_id = _campaign(factory, cleanup, _per_thousand())
        post_id = _live_post(factory, cleanup, campaign_id=campaign_id)
        submission = measurement_tasks.submit_post(post_id, actor=OPERATOR)

        with pytest.raises(CrosError, match="needs a reason"):
            measurement_tasks.record_submission_outcome(
                uuid.UUID(submission["submission_id"]),
                accepted=False,
                reason="   ",
                actor=OPERATOR,
            )

        assert (
            _row(factory, Submission, uuid.UUID(submission["submission_id"])).state
            == SubmissionState.SUBMITTED.value
        )


@pytest.mark.usefixtures("wired")
class TestTheHistoryThatUnlocksExpectedValue:
    def test_only_mature_posts_on_the_right_platform_count(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """The three exclusions, in one place: a post published this morning, a
        post on another platform, and a post nobody has measured."""
        mature = _live_post(factory, cleanup, campaign_id=None)
        fresh = _live_post(
            factory, cleanup, campaign_id=None, published_at=NOW - timedelta(hours=6)
        )
        other = _live_post(factory, cleanup, campaign_id=None, platform="youtube")
        _live_post(factory, cleanup, campaign_id=None)  # measured by nobody

        for post_id, views, at in (
            (mature, 10_000, PUBLISHED + timedelta(days=1)),
            (fresh, 40, NOW - timedelta(hours=1)),
            (other, 90_000, PUBLISHED + timedelta(days=1)),
        ):
            measurement_tasks.record_observation(
                post_id,
                actor=OPERATOR,
                evidence_source=EvidenceSource.HUMAN_ENTRY,
                observed_at=at,
                views=views,
            )

        session = factory()
        try:
            history = metric_store.view_history(
                session,
                platforms=["tiktok"],
                published_before=NOW - timedelta(days=7),
            )
        finally:
            session.close()

        assert history.count == 1
        assert history.median_views == 10_000

    def test_the_latest_observation_per_post_is_the_one_that_counts(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """A post checked daily for a fortnight is one data point, not fourteen -
        otherwise diligence would look like evidence."""
        post_id = _live_post(factory, cleanup, campaign_id=None)
        for day, views in ((1, 4_000), (2, 6_500), (3, 7_000)):
            measurement_tasks.record_observation(
                post_id,
                actor=OPERATOR,
                evidence_source=EvidenceSource.HUMAN_ENTRY,
                observed_at=PUBLISHED + timedelta(days=day),
                views=views,
            )

        session = factory()
        try:
            history = metric_store.view_history(
                session, platforms=["tiktok"], published_before=NOW - timedelta(days=7)
            )
        finally:
            session.close()

        assert history.count == 1
        assert history.median_views == 7_000
