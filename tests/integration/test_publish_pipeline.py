"""Publishing an approved clip, against a real database (SPEC 26, M6).

M6's automatic adapters are blocked on developer access nobody has yet. Assisted
mode is the half that never needed it: CROS prepares, a human posts, a human
confirms. What only Postgres shows is that the two halves compose - that a
prepared clip is idempotent against a retry, that nothing reaches ``PUBLISHED``
without a person and a URL, and that a failure is recorded rather than silently
retried.

The property worth stating up front, because the whole of M7 rests on it: **the
``posts`` table never contains a claim CROS made up.** A row exists because a
clip was prepared; it becomes ``LIVE`` because a human said so and produced a
link.
"""

from __future__ import annotations

import io
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime

import pytest
from sqlalchemy import Engine, delete, select
from sqlalchemy.orm import Session, sessionmaker

from cros.core.domain.enums import (
    AccountHealth,
    CampaignState,
    ClipState,
    PostState,
    PostVisibility,
    PublishMode,
)
from cros.core.domain.events import Actor, EventType
from cros.core.domain.rules_spec import (
    AudienceRequirements,
    ContentConstraints,
    RulesSpec,
)
from cros.core.errors import CrosError, KillSwitchActiveError
from cros.core.ports.brief_parser import ParseResult
from cros.infrastructure.fakes import FakeOfficialPublisher, InMemoryStorage
from cros.infrastructure.postgres import session as session_module
from cros.infrastructure.postgres.campaign_rules import campaign_rules_store
from cros.infrastructure.postgres.kill_switch import PostgresKillSwitch
from cros.infrastructure.postgres.metrics import metric_store
from cros.infrastructure.postgres.models import Account, Campaign, Clip, Event, Metric, Post
from cros.infrastructure.postgres.posts import post_store
from cros.infrastructure.publishing import AssistedPublisher
from cros.infrastructure.workers import guards, publish_tasks

pytestmark = pytest.mark.integration

NOW = datetime(2026, 8, 18, 12, 0, tzinfo=UTC)
MEDIA_KEY = "clips/test/clip.mp4"


@pytest.fixture
def factory(db_engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=db_engine, expire_on_commit=False, future=True)


@pytest.fixture
def wired(
    db_engine: Engine,
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[InMemoryStorage]:
    """The publish tasks commit for real, so they need the real session scope."""
    monkeypatch.setattr(session_module, "_engine", db_engine)
    monkeypatch.setattr(session_module, "_session_factory", factory)
    switch = PostgresKillSwitch(session_factory=factory)
    guards.set_kill_switch(switch)
    switch.deactivate(reason="test setup", actor="tests")

    storage = InMemoryStorage()
    storage.put(MEDIA_KEY, io.BytesIO(b"a rendered clip"), content_type="video/mp4")
    publish_tasks.configure_publishers(AssistedPublisher("tiktok", storage=storage))

    yield storage

    publish_tasks.reset_publishers()
    switch.deactivate(reason="test teardown", actor="tests")
    guards.set_kill_switch(None)


@pytest.fixture
def cleanup(factory: sessionmaker[Session]) -> Iterator[list[uuid.UUID]]:
    created: list[uuid.UUID] = []
    yield created

    session = factory()
    try:
        if created:
            session.execute(delete(Post).where(Post.clip_id.in_(created)))
            session.execute(delete(Post).where(Post.account_id.in_(created)))
            session.execute(delete(Clip).where(Clip.id.in_(created)))
            session.execute(delete(Account).where(Account.id.in_(created)))
            session.execute(delete(Campaign).where(Campaign.id.in_(created)))
        session.commit()
    finally:
        session.close()


def _campaign_with(
    factory: sessionmaker[Session],
    created: list[uuid.UUID],
    constraints: ContentConstraints,
    unparsed: tuple[str, ...] = (),
) -> uuid.UUID:
    """A campaign whose current spec carries these content rules."""
    session = factory()
    try:
        campaign = Campaign(
            source="test-source",
            external_id=f"ext-{uuid.uuid4().hex[:12]}",
            title="Publish pipeline test campaign",
            raw_brief=f"brief {uuid.uuid4().hex}",
            content_hash=uuid.uuid4().hex * 2,
            state=CampaignState.ACTIVE.value,
            discovered_at=NOW,
        )
        session.add(campaign)
        session.flush()
        campaign_rules_store.save(
            session,
            campaign_id=campaign.id,
            result=ParseResult(
                rules=RulesSpec(
                    advertiser="Acme",
                    summary="x",
                    content=constraints,
                    unparsed_clauses=unparsed,
                ),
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


def _approved_clip(
    factory: sessionmaker[Session],
    created: list[uuid.UUID],
    *,
    campaign_id: uuid.UUID | None = None,
) -> uuid.UUID:
    session = factory()
    try:
        clip = Clip(
            content_type="B_CREATIVE_CLIP",
            state=ClipState.HUMAN_APPROVED.value,
            state_reason="approved by a test",
            campaign_id=campaign_id,
            storage_key=MEDIA_KEY,
            duration_s=29.5,
            width=1080,
            height=1920,
        )
        session.add(clip)
        session.commit()
        created.append(clip.id)
        return clip.id
    finally:
        session.close()


def _campaign_with_audience(
    factory: sessionmaker[Session],
    created: list[uuid.UUID],
    audience: AudienceRequirements,
) -> uuid.UUID:
    """A campaign whose current spec asks something of the channel."""
    session = factory()
    try:
        campaign = Campaign(
            source="test-source",
            external_id=f"ext-{uuid.uuid4().hex[:12]}",
            title="Audience test campaign",
            raw_brief=f"brief {uuid.uuid4().hex}",
            content_hash=uuid.uuid4().hex * 2,
            state=CampaignState.ACTIVE.value,
            discovered_at=NOW,
        )
        session.add(campaign)
        session.flush()
        campaign_rules_store.save(
            session,
            campaign_id=campaign.id,
            result=ParseResult(
                rules=RulesSpec(advertiser="Acme", summary="x", audience=audience),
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


def _account(
    factory: sessionmaker[Session],
    created: list[uuid.UUID],
    *,
    health: AccountHealth = AccountHealth.HEALTHY,
    niches: tuple[str, ...] | None = ("cooking",),
) -> uuid.UUID:
    session = factory()
    try:
        account = Account(
            platform="tiktok",
            handle=f"@pub-{uuid.uuid4().hex[:8]}",
            health=health.value,
            health_changed_at=NOW,
            niches=list(niches) if niches is not None else None,
            followers=10_000,
        )
        session.add(account)
        session.commit()
        created.append(account.id)
        return account.id
    finally:
        session.close()


def _state(factory: sessionmaker[Session], model: type, entity_id: uuid.UUID) -> str:
    session = factory()
    try:
        row = session.get(model, entity_id)
        assert row is not None
        return str(row.state)
    finally:
        session.close()


@pytest.mark.usefixtures("wired")
class TestTheBriefsOwnRequirements:
    """The half of allocation worth having (SPEC 17).

    Nothing in CROS *chooses* a channel for a clip. What it can do is stop the
    operator choosing one the advertiser will not pay for - the eligibility gate
    computed that answer at scoring time and, until this, threw it away into an
    audit payload.
    """

    def test_a_channel_the_brief_rejects_cannot_be_prepared(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """A post from the wrong channel is unpayable, and only the campaign
        would ever have said so - after the work was done."""
        campaign_id = _campaign_with_audience(
            factory, cleanup, AudienceRequirements(niches=("cooking",))
        )
        clip_id = _approved_clip(factory, cleanup, campaign_id=campaign_id)
        account_id = _account(factory, cleanup, niches=("fitness",))

        with pytest.raises(CrosError) as raised:
            publish_tasks.prepare_publication(clip_id, account_id)

        assert "requirements" in str(raised.value)
        assert _state(factory, Clip, clip_id) == ClipState.HUMAN_APPROVED.value

    def test_nothing_is_recorded_when_it_refuses(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """Preparation never began, so there is no post row claiming an attempt.

        The same property ``_require_publishable`` has: the clip keeps its state
        and the table keeps its silence.
        """
        campaign_id = _campaign_with_audience(
            factory, cleanup, AudienceRequirements(min_followers=1_000_000)
        )
        clip_id = _approved_clip(factory, cleanup, campaign_id=campaign_id)
        account_id = _account(factory, cleanup)

        with pytest.raises(CrosError):
            publish_tasks.prepare_publication(clip_id, account_id)

        session = factory()
        try:
            assert post_store.for_clip(session, clip_id) == []
        finally:
            session.close()

    def test_an_unestablished_metric_is_refused_rather_than_assumed(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """Unknown is not a pass, at the moment it would cost a real post.

        The account's niche was never typed in. The brief requires one. Letting
        it through would be CROS deciding the channel probably qualifies.
        """
        campaign_id = _campaign_with_audience(
            factory, cleanup, AudienceRequirements(niches=("cooking",))
        )
        clip_id = _approved_clip(factory, cleanup, campaign_id=campaign_id)
        account_id = _account(factory, cleanup, niches=None)

        with pytest.raises(CrosError) as raised:
            publish_tasks.prepare_publication(clip_id, account_id)

        assert "not established" in str(raised.value)

    def test_a_channel_that_meets_the_brief_is_prepared_as_before(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        campaign_id = _campaign_with_audience(
            factory, cleanup, AudienceRequirements(niches=("cooking",))
        )
        clip_id = _approved_clip(factory, cleanup, campaign_id=campaign_id)
        account_id = _account(factory, cleanup, niches=("cooking",))

        result = publish_tasks.prepare_publication(clip_id, account_id)

        assert _state(factory, Post, uuid.UUID(result["post_id"])) == PostState.PENDING.value

    def test_a_clip_belonging_to_no_campaign_is_refused_nothing(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """Legitimate, and the reason this is a check and not a filter.

        A clip cut from an asset that belongs to no campaign is the operator
        publishing something of their own. There is no brief, so there is no
        requirement, so there is nothing to fail.
        """
        clip_id = _approved_clip(factory, cleanup)
        account_id = _account(factory, cleanup, niches=("anything at all",))

        result = publish_tasks.prepare_publication(clip_id, account_id)

        assert result["post_id"]

    def test_a_watch_channel_still_publishes(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """The regression this check was written carefully to avoid.

        WATCH may be published as and may not be *allocated*, so asking the
        whole eligibility gate here would have quietly withdrawn every WATCH
        channel from service.
        """
        campaign_id = _campaign_with_audience(
            factory, cleanup, AudienceRequirements(niches=("cooking",))
        )
        clip_id = _approved_clip(factory, cleanup, campaign_id=campaign_id)
        account_id = _account(factory, cleanup, health=AccountHealth.WATCH, niches=("cooking",))

        result = publish_tasks.prepare_publication(clip_id, account_id)

        assert result["post_id"]


@pytest.mark.usefixtures("wired")
class TestPreparing:
    def test_an_approved_clip_becomes_a_package_and_a_pending_post(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        clip_id = _approved_clip(factory, cleanup)
        account_id = _account(factory, cleanup)

        result = publish_tasks.prepare_publication(clip_id, account_id)

        assert result["mode"] == PublishMode.ASSISTED.value
        assert result["media_url"]
        assert _state(factory, Clip, clip_id) == ClipState.PUBLISH_PENDING.value
        assert _state(factory, Post, uuid.UUID(result["post_id"])) == PostState.PENDING.value

    def test_preparing_claims_nothing_was_published(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """The invariant the whole milestone rests on.

        A step that optimistically marked a clip published would put the first
        fabricated fact into the exact table M7 exists to measure.
        """
        clip_id = _approved_clip(factory, cleanup)
        account_id = _account(factory, cleanup)

        result = publish_tasks.prepare_publication(clip_id, account_id)

        session = factory()
        try:
            post = session.get(Post, uuid.UUID(result["post_id"]))
            assert post is not None
            assert post.url is None
            assert post.published_at is None
            assert post.external_post_id is None
        finally:
            session.close()

    def test_preparing_twice_returns_the_first_attempt(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """SPEC 15, and the reason it is built before automatic adapters exist.

        Once a real adapter lands this is the difference between one upload and
        two, and idempotency that starts being true only then is idempotency
        nobody has tested.
        """
        clip_id = _approved_clip(factory, cleanup)
        account_id = _account(factory, cleanup)

        first = publish_tasks.prepare_publication(clip_id, account_id)
        second = publish_tasks.prepare_publication(clip_id, account_id)

        assert first["post_id"] == second["post_id"]
        session = factory()
        try:
            assert len(post_store.for_clip(session, clip_id)) == 1
        finally:
            session.close()

    def test_a_clip_that_was_never_approved_is_refused(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        account_id = _account(factory, cleanup)
        session = factory()
        try:
            clip = Clip(
                content_type="B_CREATIVE_CLIP",
                state=ClipState.VIDEO_REVIEW_REQUIRED.value,
                storage_key=MEDIA_KEY,
            )
            session.add(clip)
            session.commit()
            cleanup.append(clip.id)
            clip_id = clip.id
        finally:
            session.close()

        with pytest.raises(CrosError, match="not in the expected state"):
            publish_tasks.prepare_publication(clip_id, account_id)

    @pytest.mark.parametrize(
        "health",
        [AccountHealth.QUARANTINE, AccountHealth.DISABLED, AccountHealth.UNKNOWN],
        ids=["quarantine", "disabled", "unknown"],
    )
    def test_a_channel_that_is_not_fit_to_publish_is_refused(
        self,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
        health: AccountHealth,
    ) -> None:
        """SPEC 29 and 49, on the one path that acts on them.

        ``UNKNOWN`` is in this list on purpose: it is where every account
        starts, so an operator who linked a channel and never declared it fit
        gets told so here rather than posting as it.
        """
        clip_id = _approved_clip(factory, cleanup)
        account_id = _account(factory, cleanup, health=health)

        with pytest.raises(CrosError, match="may not be published as"):
            publish_tasks.prepare_publication(clip_id, account_id)

        assert _state(factory, Clip, clip_id) == ClipState.HUMAN_APPROVED.value
        session = factory()
        try:
            assert post_store.for_clip(session, clip_id) == []
        finally:
            session.close()

    def test_a_watched_channel_may_still_publish(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """``WATCH`` is a channel worth watching, not one withdrawn from
        service - and refusing it would make the only way to keep publishing a
        health downgrade nobody believes."""
        clip_id = _approved_clip(factory, cleanup)
        account_id = _account(factory, cleanup, health=AccountHealth.WATCH)

        result = publish_tasks.prepare_publication(clip_id, account_id)

        assert result["state"] == PostState.PENDING.value

    def test_a_channel_quarantined_after_preparation_stops_handing_out_the_link(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """The reason the check sits before the idempotency lookup.

        Re-reading an existing attempt is exactly how an operator would be
        handed the download link a second time, and the post row already
        recorded is not a licence to post as a channel that has since been
        pulled. The recorded attempt stays; what stops is the invitation.
        """
        clip_id = _approved_clip(factory, cleanup)
        account_id = _account(factory, cleanup)
        first = publish_tasks.prepare_publication(clip_id, account_id)

        session = factory()
        try:
            account = session.get(Account, account_id)
            assert account is not None
            account.health = AccountHealth.QUARANTINE.value
            session.commit()
        finally:
            session.close()

        with pytest.raises(CrosError, match="may not be published as"):
            publish_tasks.prepare_publication(clip_id, account_id)

        assert _state(factory, Post, uuid.UUID(first["post_id"])) == PostState.PENDING.value

    def test_a_platform_with_no_publisher_refuses_rather_than_guessing(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """Declared, never defaulted - the rule the renderer and the model both
        follow. A default here would decide how something gets published."""
        clip_id = _approved_clip(factory, cleanup)
        session = factory()
        try:
            account = Account(
                platform="youtube",
                handle=f"@yt-{uuid.uuid4().hex[:8]}",
                health=AccountHealth.HEALTHY.value,
                health_changed_at=NOW,
            )
            session.add(account)
            session.commit()
            cleanup.append(account.id)
            account_id = account.id
        finally:
            session.close()

        with pytest.raises(CrosError, match="No publisher is configured"):
            publish_tasks.prepare_publication(clip_id, account_id)


@pytest.mark.usefixtures("wired")
class TestConfirming:
    def test_a_human_with_a_url_makes_it_live(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        clip_id = _approved_clip(factory, cleanup)
        account_id = _account(factory, cleanup)
        prepared = publish_tasks.prepare_publication(clip_id, account_id)

        publish_tasks.confirm_published(
            uuid.UUID(prepared["post_id"]),
            url="https://tiktok.com/@x/video/123",
            actor=Actor.human("operator"),
            external_post_id="123",
        )

        assert _state(factory, Clip, clip_id) == ClipState.PUBLISHED.value
        session = factory()
        try:
            post = session.get(Post, uuid.UUID(prepared["post_id"]))
            assert post is not None
            assert post.state == PostState.LIVE.value
            assert post.url == "https://tiktok.com/@x/video/123"
            # The timestamp M7 measures from, set at the only moment CROS knows
            # something is really on a platform.
            assert post.published_at is not None
        finally:
            session.close()

    def test_a_confirmation_without_a_url_is_refused(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """It is the only handle CROS has on a post it did not make: M7
        measures from it, a dispute is argued from it, a takedown is checked
        against it."""
        clip_id = _approved_clip(factory, cleanup)
        account_id = _account(factory, cleanup)
        prepared = publish_tasks.prepare_publication(clip_id, account_id)

        with pytest.raises(CrosError, match="needs the URL"):
            publish_tasks.confirm_published(
                uuid.UUID(prepared["post_id"]), url="  ", actor=Actor.human("operator")
            )

        assert _state(factory, Clip, clip_id) == ClipState.PUBLISH_PENDING.value

    def test_a_failure_is_recorded_with_its_reason_and_is_terminal(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        clip_id = _approved_clip(factory, cleanup)
        account_id = _account(factory, cleanup)
        prepared = publish_tasks.prepare_publication(clip_id, account_id)

        publish_tasks.record_failure(
            uuid.UUID(prepared["post_id"]),
            reason="the account was rate limited",
            actor=Actor.human("operator"),
        )

        assert _state(factory, Clip, clip_id) == ClipState.PUBLISH_FAILED.value
        assert _state(factory, Post, uuid.UUID(prepared["post_id"])) == PostState.FAILED.value

    def test_a_failure_without_a_reason_is_refused(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        clip_id = _approved_clip(factory, cleanup)
        account_id = _account(factory, cleanup)
        prepared = publish_tasks.prepare_publication(clip_id, account_id)

        with pytest.raises(CrosError, match="needs a reason"):
            publish_tasks.record_failure(
                uuid.UUID(prepared["post_id"]), reason="", actor=Actor.human("operator")
            )

    def test_confirming_a_post_that_already_landed_is_refused(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """One post, one outcome. A second confirmation would move a clip that
        is already terminal and write a second published_at over the first."""
        clip_id = _approved_clip(factory, cleanup)
        account_id = _account(factory, cleanup)
        prepared = publish_tasks.prepare_publication(clip_id, account_id)
        publish_tasks.confirm_published(
            uuid.UUID(prepared["post_id"]),
            url="https://tiktok.com/@x/video/1",
            actor=Actor.human("operator"),
        )

        with pytest.raises(CrosError, match="not in the expected state"):
            publish_tasks.confirm_published(
                uuid.UUID(prepared["post_id"]),
                url="https://tiktok.com/@x/video/2",
                actor=Actor.human("operator"),
            )


@pytest.mark.usefixtures("wired")
class TestTheKillSwitch:
    def test_it_stops_preparation(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        clip_id = _approved_clip(factory, cleanup)
        account_id = _account(factory, cleanup)
        guards.get_kill_switch().activate(reason="testing", actor="tests")

        with pytest.raises(KillSwitchActiveError):
            publish_tasks.prepare_publication_guarded(clip_id, account_id)

        assert _state(factory, Clip, clip_id) == ClipState.HUMAN_APPROVED.value

    def test_it_does_not_stop_a_confirmation(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """A clip a human already posted is already public. Refusing to write
        that down would leave CROS's picture of the world wrong in the one
        direction that matters: a live post it does not know about cannot be
        measured, disputed or taken down.
        """
        clip_id = _approved_clip(factory, cleanup)
        account_id = _account(factory, cleanup)
        prepared = publish_tasks.prepare_publication(clip_id, account_id)
        guards.get_kill_switch().activate(reason="testing", actor="tests")

        publish_tasks.confirm_published(
            uuid.UUID(prepared["post_id"]),
            url="https://tiktok.com/@x/video/9",
            actor=Actor.human("operator"),
        )

        assert _state(factory, Clip, clip_id) == ClipState.PUBLISHED.value


@pytest.mark.usefixtures("wired")
class TestWhatTheBriefObliges:
    """The caption's mandated parts come from the brief, not the render plan.

    ``render_plan.captions`` is the burned-in subtitle spec - a property of the
    video. What a brief dictates about the words *under* a post is the
    disclosure, the call to action, the hashtags and the mentions, and every one
    of those is an obligation rather than a suggestion: a missing
    paid-partnership disclosure is an undisclosed advertisement.
    """

    def test_the_required_disclosure_and_tags_reach_the_package(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        campaign_id = _campaign_with(
            factory,
            cleanup,
            ContentConstraints(
                required_disclosure="Paid partnership with Acme.",
                required_hashtags=("#ad",),
                required_mentions=("@acme",),
            ),
        )
        clip_id = _approved_clip(factory, cleanup, campaign_id=campaign_id)
        account_id = _account(factory, cleanup)

        result = publish_tasks.prepare_publication(clip_id, account_id)

        assert "Paid partnership with Acme." in result["caption"]
        assert "#ad" in result["caption"]
        assert "@acme" in result["caption"]

    def test_a_brief_that_mandates_no_wording_leaves_the_caption_to_the_operator(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """Empty, not invented. A sentence CROS wrote is a claim the advertiser
        never made, and the operator can see a blank and fill it."""
        campaign_id = _campaign_with(factory, cleanup, ContentConstraints())
        clip_id = _approved_clip(factory, cleanup, campaign_id=campaign_id)
        account_id = _account(factory, cleanup)

        result = publish_tasks.prepare_publication(clip_id, account_id)

        assert result["caption"] == ""

    def test_a_clip_belonging_to_no_campaign_still_prepares(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """Legitimate: the operator is publishing something of their own, and
        there is no brief to obey."""
        clip_id = _approved_clip(factory, cleanup)
        account_id = _account(factory, cleanup)

        result = publish_tasks.prepare_publication(clip_id, account_id)

        assert result["caption"] == ""
        assert result["media_url"]

    def test_the_clauses_nothing_enforces_travel_with_the_package(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """The obligations CROS cannot apply are the ones a person must.

        A pinned comment that a brief makes a condition of payout is not in the
        caption, is not in the render plan, and is only possible in the minute
        after the post goes up - which is the minute this package is read in.
        """
        clauses = (
            "MUST add link in bio: https://example.test/r?ref=AF1",
            "PINNED COMMENT - required for payout above 100K views",
        )
        campaign_id = _campaign_with(factory, cleanup, ContentConstraints(), clauses)
        clip_id = _approved_clip(factory, cleanup, campaign_id=campaign_id)
        account_id = _account(factory, cleanup)

        prepared = publish_tasks.prepare_publication(clip_id, account_id)
        assert prepared["unenforced_clauses"] == list(clauses)

        # And again on a re-read, which is the path an operator whose link
        # expired actually takes.
        again = publish_tasks.publication_package(uuid.UUID(prepared["post_id"]))
        assert again["unenforced_clauses"] == list(clauses)

    def test_a_fully_mapped_brief_carries_no_obligations(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        campaign_id = _campaign_with(factory, cleanup, ContentConstraints())
        clip_id = _approved_clip(factory, cleanup, campaign_id=campaign_id)
        account_id = _account(factory, cleanup)

        result = publish_tasks.prepare_publication(clip_id, account_id)
        assert result["unenforced_clauses"] == []


@pytest.mark.usefixtures("wired")
class TestPublishingItAutomatically:
    """The call the automatic adapters were written for and nobody ever made.

    `YouTubePublisher` shipped, was wired, and declared OFFICIAL_API to the risk
    gate - which is a claim that CROS can publish without a human - while
    `prepare_publication` built an assisted package on every path. The adapter
    had no caller. The claim was true of the code and false of the system, and
    the only way to find that was to try to publish something.
    """

    def _official(self, storage: InMemoryStorage) -> FakeOfficialPublisher:
        """Swap the assisted publisher the fixture wired for an automatic one.

        The fake needs no storage: it does not read the media, it records that
        it was asked. What the *real* adapter does with the key is the real
        adapter's business, and is why `--publish` was smoke-tested against
        YouTube rather than trusted to this.
        """
        publisher = FakeOfficialPublisher("tiktok")
        publish_tasks.configure_publishers(publisher)
        return publisher

    def test_it_uploads_and_records_where_it_went(
        self,
        wired: InMemoryStorage,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        publisher = self._official(wired)
        clip_id = _approved_clip(factory, cleanup)
        account_id = _account(factory, cleanup)
        post_id = uuid.UUID(publish_tasks.prepare_publication(clip_id, account_id)["post_id"])

        result = publish_tasks.publish_now(post_id, actor=Actor.human("tests"))

        assert result["state"] == PostState.LIVE.value
        assert result["url"]
        assert len(publisher.published) == 1
        assert _state(factory, Post, post_id) == PostState.LIVE.value
        assert _state(factory, Clip, clip_id) == ClipState.PUBLISHED.value

    def test_the_first_reading_is_taken_at_publication_not_at_the_first_sweep(
        self,
        wired: InMemoryStorage,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """The platform answers the upload with what it did, and that answer is
        an observation like any other.

        Waiting for the metrics sweep to find out costs whatever the cadence's
        first offset is - and on the post this was found on, nobody looked for
        three days.
        """
        publisher = FakeOfficialPublisher("tiktok", visibility=PostVisibility.PRIVATE)
        publish_tasks.configure_publishers(publisher)
        clip_id = _approved_clip(factory, cleanup)
        account_id = _account(factory, cleanup)
        post_id = uuid.UUID(publish_tasks.prepare_publication(clip_id, account_id)["post_id"])

        result = publish_tasks.publish_now(post_id, actor=Actor.human("tests"))

        assert result["visibility"] == "private"
        session = factory()
        try:
            assert metric_store.latest_visibility(session, post_id) is PostVisibility.PRIVATE
            events = [
                row.event_type
                for row in session.execute(
                    select(Event).where(Event.entity_id == post_id)
                ).scalars()
            ]
        finally:
            session.close()
        assert EventType.POST_NOT_REACHABLE.value in events

    def test_a_platform_that_says_nothing_about_the_audience_records_nothing(
        self,
        wired: InMemoryStorage,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """An observation with nothing in it is not a measurement of a quiet
        post, and "the platform did not say" is not a reading."""
        self._official(wired)
        clip_id = _approved_clip(factory, cleanup)
        account_id = _account(factory, cleanup)
        post_id = uuid.UUID(publish_tasks.prepare_publication(clip_id, account_id)["post_id"])

        result = publish_tasks.publish_now(post_id, actor=Actor.human("tests"))

        assert result["visibility"] is None
        session = factory()
        try:
            assert metric_store.latest_visibility(session, post_id) is None
            assert session.execute(select(Metric).where(Metric.post_id == post_id)).first() is None
        finally:
            session.close()

    def test_the_row_is_claimed_before_the_upload(
        self,
        wired: InMemoryStorage,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """The only guard there is.

        The platform has no idempotency key, so nothing on the far side refuses
        a duplicate upload. A second call must find the post already claimed -
        and it must find that *before* anything leaves the machine, which is
        what asserting on the publisher's call count proves.
        """
        publisher = self._official(wired)
        clip_id = _approved_clip(factory, cleanup)
        account_id = _account(factory, cleanup)
        post_id = uuid.UUID(publish_tasks.prepare_publication(clip_id, account_id)["post_id"])
        publish_tasks.publish_now(post_id, actor=Actor.human("tests"))

        with pytest.raises(CrosError):
            publish_tasks.publish_now(post_id, actor=Actor.human("tests"))

        assert len(publisher.published) == 1

    def test_an_assisted_platform_refuses_by_name(
        self,
        wired: InMemoryStorage,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """A command that quietly did something else than what it says would be
        bad anywhere; on a publication path it is the worst kind of surprise."""
        clip_id = _approved_clip(factory, cleanup)
        account_id = _account(factory, cleanup)
        post_id = uuid.UUID(publish_tasks.prepare_publication(clip_id, account_id)["post_id"])

        with pytest.raises(CrosError, match="no automatic publisher"):
            publish_tasks.publish_now(post_id, actor=Actor.human("tests"))

        assert _state(factory, Post, post_id) == PostState.PENDING.value

    def test_the_kill_switch_stops_it(
        self,
        wired: InMemoryStorage,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """An operator who has just thrown the switch is not asking for one
        more upload."""
        publisher = self._official(wired)
        clip_id = _approved_clip(factory, cleanup)
        account_id = _account(factory, cleanup)
        post_id = uuid.UUID(publish_tasks.prepare_publication(clip_id, account_id)["post_id"])
        switch = PostgresKillSwitch(session_factory=factory)
        switch.activate(reason="test halt", actor="tests")
        try:
            with pytest.raises(KillSwitchActiveError):
                publish_tasks.publish_now_guarded(post_id, actor=Actor.human("tests"))
        finally:
            switch.deactivate(reason="test end", actor="tests")

        assert publisher.published == []
        assert _state(factory, Post, post_id) == PostState.PENDING.value
