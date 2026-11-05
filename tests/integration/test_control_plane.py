"""The control plane against a real database (SPEC 4, SPEC 15, SPEC 31).

Unit tests already prove the vocabulary is coherent and the renderer is honest.
What only Postgres shows is the part that matters most: that a button can be
pressed exactly once, by exactly the right person, and only while it still
means what it meant when it was drawn.

Four failure modes, one mechanism, all four asserted here:

    double-click        two presses of the same button
    replay              the same callback delivered twice
    stale scrollback    a card pressed after the campaign moved on
    expiry              a card pressed a day later

Everything is asserted through the store and the state machine rather than
through a transport: the notifier is a fake, because what is under test is the
transaction, not the delivery.
"""

from __future__ import annotations

import io
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import Engine, delete, select
from sqlalchemy.orm import Session, sessionmaker

from cros.control import ControlPlane, NullDispatcher
from cros.control.dispatch import TaskClipDecider, TaskPostRecorder
from cros.core.clock import FrozenClock
from cros.core.control import (
    ACTION_SPECS,
    CAMPAIGN_ENTITY,
    CLIP_ENTITY,
    ControlAction,
    prompt_for,
    spec_for,
)
from cros.core.domain.enums import (
    AccountHealth,
    CampaignState,
    ClipState,
    EvidenceSource,
    PostState,
    PostVisibility,
    Remedy,
)
from cros.core.domain.events import Actor, EventType
from cros.core.domain.rules_spec import AudienceRequirements, RulesSpec
from cros.core.errors import (
    ActionAlreadyConsumedError,
    ActionExpiredError,
    CrosError,
    KillSwitchActiveError,
    UnauthorisedError,
)
from cros.core.ports.brief_parser import ParseResult
from cros.infrastructure.fakes import FakeNotificationProvider, InMemoryStorage
from cros.infrastructure.postgres import session as session_module
from cros.infrastructure.postgres.actions import ActionStore
from cros.infrastructure.postgres.campaign_rules import campaign_rules_store
from cros.infrastructure.postgres.kill_switch import PostgresKillSwitch
from cros.infrastructure.postgres.models import (
    Account,
    Campaign,
    Clip,
    Event,
    Metric,
    Post,
    TelegramAction,
)
from cros.infrastructure.postgres.transitions import TransitionService
from cros.infrastructure.publishing import AssistedPublisher
from cros.infrastructure.workers import (
    campaign_tasks,
    guards,
    measurement_tasks,
    publish_tasks,
)

pytestmark = pytest.mark.integration

NOW = datetime(2026, 8, 16, 12, 0, tzinfo=UTC)
MEDIA_KEY = "clips/control/clip.mp4"
OPERATOR = 111
STRANGER = 999


# =============================================================================
# Wiring
# =============================================================================


@pytest.fixture
def factory(db_engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=db_engine, expire_on_commit=False, future=True)


@pytest.fixture
def wired(
    db_engine: Engine,
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    """The control plane commits for real, so it cannot use the rollback session."""
    monkeypatch.setattr(session_module, "_engine", db_engine)
    monkeypatch.setattr(session_module, "_session_factory", factory)
    switch = PostgresKillSwitch(session_factory=factory)
    guards.set_kill_switch(switch)
    switch.deactivate(reason="test setup", actor="tests")
    yield
    switch.deactivate(reason="test teardown", actor="tests")
    guards.set_kill_switch(None)


@pytest.fixture
def cleanup(factory: sessionmaker[Session]) -> Iterator[list[uuid.UUID]]:
    created: list[uuid.UUID] = []
    yield created

    session = factory()
    try:
        if created:
            session.execute(delete(TelegramAction).where(TelegramAction.entity_id.in_(created)))
            # Metrics before posts before clips and accounts: the foreign keys
            # are RESTRICT in that direction, and a test that leaves rows behind
            # is a test that fails the *next* run rather than this one.
            session.execute(delete(Metric).where(Metric.post_id.in_(created)))
            session.execute(
                delete(Post).where(
                    Post.id.in_(created) | Post.clip_id.in_(created) | Post.account_id.in_(created)
                )
            )
            session.execute(delete(Clip).where(Clip.id.in_(created)))
            session.execute(delete(Account).where(Account.id.in_(created)))
            session.execute(delete(Campaign).where(Campaign.id.in_(created)))
        session.commit()
    finally:
        session.close()


@pytest.fixture
def clock() -> FrozenClock:
    return FrozenClock(NOW)


@pytest.fixture
def notifier() -> FakeNotificationProvider:
    return FakeNotificationProvider()


@pytest.fixture
def control(wired: None, clock: FrozenClock, notifier: FakeNotificationProvider) -> ControlPlane:
    return ControlPlane(
        notifier,
        allowed_user_ids=frozenset({OPERATOR}),
        action_ttl=timedelta(hours=1),
        clock=clock,
        actions=ActionStore(clock=clock),
        transitions=TransitionService(clock=clock),
        kill_switch=PostgresKillSwitch(clock=clock),
        dispatcher=NullDispatcher(),
    )


class _StubReleaser:
    """An ethical gate that says there is one finding here.

    A stub rather than the real ``TaskEthicalReleaser`` because what these
    tests check is the *card* - that the question is offered from the state it
    declares, and only where something is releasable. What may be released is
    the gate's own rule and is tested against a real database in
    ``test_clearance_pipeline``.
    """

    def __init__(self, findings: tuple[str, ...] = ("crypto_assets",)) -> None:
        self.findings = findings
        self.cleared: list[tuple[uuid.UUID, str]] = []

    def releasable(self, campaign_id: uuid.UUID) -> tuple[str, ...]:
        return self.findings

    def clear(self, campaign_id: uuid.UUID, *, reason: str, actor: Actor) -> dict[str, object]:
        self.cleared.append((campaign_id, reason))
        return {"campaign_id": str(campaign_id), "cleared": list(self.findings)}


@pytest.fixture
def releaser() -> _StubReleaser:
    return _StubReleaser()


@pytest.fixture
def clearance_control(
    wired: None,
    clock: FrozenClock,
    notifier: FakeNotificationProvider,
    releaser: _StubReleaser,
) -> ControlPlane:
    """The plane with something to release, which is what draws the button."""
    return ControlPlane(
        notifier,
        allowed_user_ids=frozenset({OPERATOR}),
        action_ttl=timedelta(hours=1),
        clock=clock,
        actions=ActionStore(clock=clock),
        transitions=TransitionService(clock=clock),
        kill_switch=PostgresKillSwitch(clock=clock),
        dispatcher=NullDispatcher(),
        ethical_releaser=releaser,
    )


@pytest.fixture
def clip_control(
    wired: None, clock: FrozenClock, notifier: FakeNotificationProvider
) -> ControlPlane:
    """The plane with the clip decisions wired to the code that owns them."""
    return ControlPlane(
        notifier,
        allowed_user_ids=frozenset({OPERATOR}),
        action_ttl=timedelta(hours=1),
        clock=clock,
        actions=ActionStore(clock=clock),
        transitions=TransitionService(clock=clock),
        kill_switch=PostgresKillSwitch(clock=clock),
        dispatcher=NullDispatcher(),
        clip_decider=TaskClipDecider(),
    )


@pytest.fixture
def publishing(factory: sessionmaker[Session]) -> Iterator[InMemoryStorage]:
    """The assisted publisher, wired the way the composition root wires it.

    A control plane can be built without one and refuses to publish; these
    tests are about what happens when it has one.
    """
    storage = InMemoryStorage()
    storage.put(MEDIA_KEY, io.BytesIO(b"a rendered clip"), content_type="video/mp4")
    publish_tasks.configure_publishers(AssistedPublisher("tiktok", storage=storage))
    yield storage
    publish_tasks.reset_publishers()


@pytest.fixture
def post_control(
    wired: None,
    publishing: InMemoryStorage,
    clock: FrozenClock,
    notifier: FakeNotificationProvider,
) -> ControlPlane:
    """The plane with publishing and measurement wired to the code that owns them."""
    return ControlPlane(
        notifier,
        allowed_user_ids=frozenset({OPERATOR}),
        action_ttl=timedelta(hours=1),
        clock=clock,
        actions=ActionStore(clock=clock),
        transitions=TransitionService(clock=clock),
        kill_switch=PostgresKillSwitch(clock=clock),
        dispatcher=NullDispatcher(),
        clip_decider=TaskClipDecider(),
        post_recorder=TaskPostRecorder(),
    )


def _demanding_campaign(
    factory: sessionmaker[Session],
    created: list[uuid.UUID],
    audience: AudienceRequirements,
) -> uuid.UUID:
    """A campaign whose current spec asks something of the channel."""
    campaign_id = _campaign(factory, created, state=CampaignState.ACTIVE)
    session = factory()
    try:
        campaign_rules_store.save(
            session,
            campaign_id=campaign_id,
            result=ParseResult(
                rules=RulesSpec(advertiser="Acme", summary="x", audience=audience),
                parser_version="test-parser",
                model_id=None,
                content_hash=uuid.uuid4().hex,
            ),
        )
        session.commit()
    finally:
        session.close()
    return campaign_id


def _partly_parsed_campaign(
    factory: sessionmaker[Session],
    created: list[uuid.UUID],
    clauses: tuple[str, ...],
) -> uuid.UUID:
    """A campaign whose brief said things the schema has no field for."""
    campaign_id = _campaign(factory, created, state=CampaignState.REVIEW_REQUIRED)
    session = factory()
    try:
        campaign_rules_store.save(
            session,
            campaign_id=campaign_id,
            result=ParseResult(
                rules=RulesSpec(advertiser="Acme", summary="x", unparsed_clauses=clauses),
                parser_version="test-parser",
                model_id=None,
                content_hash=uuid.uuid4().hex,
            ),
        )
        session.commit()
    finally:
        session.close()
    return campaign_id


def _handle_of(factory: sessionmaker[Session], account_id: uuid.UUID) -> str:
    session = factory()
    try:
        row = session.get(Account, account_id)
        assert row is not None
        return str(row.handle)
    finally:
        session.close()


def _account_row(
    factory: sessionmaker[Session],
    created: list[uuid.UUID],
    *,
    health: AccountHealth = AccountHealth.HEALTHY,
    niches: list[str] | None = None,
) -> uuid.UUID:
    session = factory()
    try:
        account = Account(
            platform="tiktok",
            handle=f"@ctl-{uuid.uuid4().hex[:8]}",
            health=health.value,
            health_changed_at=NOW,
            niches=niches,
        )
        session.add(account)
        session.commit()
        created.append(account.id)
        return account.id
    finally:
        session.close()


def _prepared_post(
    factory: sessionmaker[Session],
    created: list[uuid.UUID],
) -> uuid.UUID:
    """A real preparation, not a hand-built row.

    Through ``prepare_publication`` on purpose: the card is about to offer to
    confirm this post, and a post assembled by a test would be one whose clip is
    in whatever state the test felt like rather than the ``PUBLISH_PENDING`` the
    confirmation moves out of.
    """
    clip_id = _clip_row(factory, created, state=ClipState.HUMAN_APPROVED)
    _attach_media(factory, clip_id)
    account_id = _account_row(factory, created)
    result = publish_tasks.prepare_publication(clip_id, account_id)
    post_id = uuid.UUID(str(result["post_id"]))
    created.append(post_id)
    return post_id


def _attach_media(factory: sessionmaker[Session], clip_id: uuid.UUID) -> None:
    session = factory()
    try:
        clip = session.get(Clip, clip_id)
        assert clip is not None
        clip.storage_key = MEDIA_KEY
        session.commit()
    finally:
        session.close()


def _live_post(
    factory: sessionmaker[Session],
    created: list[uuid.UUID],
    *,
    url: str = "https://tiktok.com/@x/video/123",
) -> uuid.UUID:
    post_id = _prepared_post(factory, created)
    publish_tasks.confirm_published(post_id, url=url, actor=Actor.human("tests"))
    return post_id


def _post_state(factory: sessionmaker[Session], post_id: uuid.UUID) -> str:
    session = factory()
    try:
        row = session.get(Post, post_id)
        assert row is not None
        return str(row.state)
    finally:
        session.close()


def _metrics_of(factory: sessionmaker[Session], post_id: uuid.UUID) -> list[Metric]:
    session = factory()
    try:
        return list(
            session.execute(select(Metric).where(Metric.post_id == post_id)).scalars().all()
        )
    finally:
        session.close()


def _campaign(
    factory: sessionmaker[Session],
    created: list[uuid.UUID],
    *,
    state: str = CampaignState.RECOMMENDED,
    remedy: Remedy | None = None,
) -> uuid.UUID:
    session = factory()
    try:
        campaign = Campaign(
            source="test-source",
            external_id=f"ext-{uuid.uuid4().hex[:12]}",
            title="Control plane test campaign",
            raw_brief=f"brief {uuid.uuid4().hex}",
            content_hash=uuid.uuid4().hex * 2,
            state=state,
            state_reason="set up by a test",
            review_remedy=None if remedy is None else remedy.value,
            discovered_at=NOW,
        )
        session.add(campaign)
        session.commit()
        created.append(campaign.id)
        return campaign.id
    finally:
        session.close()


def _clip_row(
    factory: sessionmaker[Session],
    created: list[uuid.UUID],
    *,
    state: str = ClipState.VIDEO_REVIEW_REQUIRED,
    campaign_id: uuid.UUID | None = None,
    originality: dict[str, Any] | None = None,
) -> uuid.UUID:
    """A clip standing where a card would find it.

    Attached to no campaign and no asset on purpose: a clip cut from an asset
    that belongs to no campaign is legitimate, and a card that only worked for
    the fully-populated case would be a card that fails on the first real one.
    """
    session = factory()
    try:
        clip = Clip(
            content_type="B_CREATIVE_CLIP",
            state=state,
            state_reason="set up by a test",
            campaign_id=campaign_id,
            duration_s=29.5,
            width=1080,
            height=1920,
            size_bytes=2_516_582,
            # Approval refuses a clip with no originality verdict; a card's
            # buttons are what these tests are about, not that gate.
            qc_report={"originality": originality or {"passed": True, "failures": []}},
        )
        session.add(clip)
        session.commit()
        created.append(clip.id)
        return clip.id
    finally:
        session.close()


def _state_of(factory: sessionmaker[Session], campaign_id: uuid.UUID) -> str:
    session = factory()
    try:
        campaign = session.get(Campaign, campaign_id)
        assert campaign is not None
        return str(campaign.state)
    finally:
        session.close()


def _events(factory: sessionmaker[Session], campaign_id: uuid.UUID) -> list[str]:
    """Event types touching one campaign, oldest first."""
    session = factory()
    try:
        return [
            str(row)
            for row in session.execute(
                select(Event.event_type)
                .where(Event.entity_id == campaign_id)
                .order_by(Event.occurred_at)
            ).scalars()
        ]
    finally:
        session.close()


def _button_ids(notifier: FakeNotificationProvider) -> list[uuid.UUID]:
    return [button.action_id for button in notifier.last.buttons]


def _actions_offered(
    factory: sessionmaker[Session], notifier: FakeNotificationProvider
) -> dict[str, uuid.UUID]:
    """The actions behind the buttons just drawn, by action name.

    **A label no longer identifies a transition.** Since the card's vocabulary
    collapsed to two words, "Approve" is the clearance, the bare release or the
    re-evaluation depending on what the campaign is parked for - which is the
    point of it, and which means a test asking "does the card offer the
    re-evaluation?" has to ask the row the press itself reads.
    """
    ids = _button_ids(notifier)
    if not ids:
        return {}
    session = factory()
    try:
        return {
            row.action: row.id
            for row in session.execute(
                select(TelegramAction).where(TelegramAction.id.in_(ids))
            ).scalars()
        }
    finally:
        session.close()


def _button_carrying(
    factory: sessionmaker[Session],
    notifier: FakeNotificationProvider,
    action: ControlAction,
) -> uuid.UUID:
    offered = _actions_offered(factory, notifier)
    assert action.value in offered, f"no button carries {action.value}; offered {sorted(offered)}"
    return offered[action.value]


def _remedy_of(factory: sessionmaker[Session], campaign_id: uuid.UUID) -> str | None:
    session = factory()
    try:
        campaign = session.get(Campaign, campaign_id)
        assert campaign is not None
        return campaign.review_remedy
    finally:
        session.close()


def _clip_state(factory: sessionmaker[Session], clip_id: uuid.UUID) -> str:
    session = factory()
    try:
        clip = session.get(Clip, clip_id)
        assert clip is not None
        return str(clip.state)
    finally:
        session.close()


def _clip_reason(factory: sessionmaker[Session], clip_id: uuid.UUID) -> str:
    session = factory()
    try:
        row = (
            session.execute(
                select(Event).where(Event.entity_id == clip_id).order_by(Event.occurred_at.desc())
            )
            .scalars()
            .first()
        )
        assert row is not None
        return str(row.reason)
    finally:
        session.close()


# =============================================================================
# Inventory: answering the RE-EVALUATE card without walking to a terminal
# =============================================================================


@pytest.fixture
def linked(factory: sessionmaker[Session]) -> Iterator[list[str]]:
    """Handles created by a test, removed afterwards."""
    handles: list[str] = []
    yield handles

    session = factory()
    try:
        if handles:
            session.execute(delete(Account).where(Account.handle.in_(handles)))
        session.commit()
    finally:
        session.close()


class TestLinkingAChannel:
    """Known gaps #11. The card said "create one, link it to the system" and
    then named a shell command, which is the one thing an operator holding a
    phone cannot run."""

    def test_a_channel_can_be_linked_from_the_control_plane(
        self,
        control: ControlPlane,
        factory: sessionmaker[Session],
        linked: list[str],
    ) -> None:
        handle = f"@t-{uuid.uuid4().hex[:8]}"
        linked.append(handle)

        view = control.link_account(
            platform="tiktok", handle=handle, by_user_id=OPERATOR, niches=("fitness",)
        )

        assert view.label == f"tiktok:{handle}"
        assert view.niches == ("fitness",)
        session = factory()
        try:
            row = session.get(Account, view.account_id)
            assert row is not None and row.niches == ["fitness"]
        finally:
            session.close()

    def test_linking_never_grants_health(self, control: ControlPlane, linked: list[str]) -> None:
        """The invariant the whole command is shaped around.

        ``UNKNOWN`` blocks allocation (SPEC 49). If linking could arrive at
        HEALTHY, the assertion that a channel is fit to publish would be made
        by whoever typed the fastest message, with no recorded reason.
        """
        handle = f"@t-{uuid.uuid4().hex[:8]}"
        linked.append(handle)

        view = control.link_account(platform="tiktok", handle=handle, by_user_id=OPERATOR)

        assert view.health == AccountHealth.UNKNOWN.value
        assert not view.allocatable

    def test_a_fresh_channel_says_what_it_still_cannot_answer(
        self, control: ControlPlane, linked: list[str]
    ) -> None:
        """An unknown metric is not a zero - it fails a brief that tests it -
        so the gap belongs in front of the operator before they press
        RE-EVALUATE, not after it parks again."""
        handle = f"@t-{uuid.uuid4().hex[:8]}"
        linked.append(handle)

        view = control.link_account(platform="tiktok", handle=handle, by_user_id=OPERATOR)

        assert "followers" in view.unestablished
        assert "platform" not in view.unestablished

    def test_health_can_be_asserted_and_is_recorded_with_its_reason(
        self,
        control: ControlPlane,
        factory: sessionmaker[Session],
        linked: list[str],
    ) -> None:
        handle = f"@t-{uuid.uuid4().hex[:8]}"
        linked.append(handle)
        view = control.link_account(platform="tiktok", handle=handle, by_user_id=OPERATOR)

        healthy = control.assert_health(
            view.account_id, reason="new channel, made for this campaign", by_user_id=OPERATOR
        )

        assert healthy.allocatable
        session = factory()
        try:
            row = session.get(Account, view.account_id)
            assert row is not None
            assert row.health_reason == "new channel, made for this campaign"
        finally:
            session.close()

    def test_a_health_assertion_without_a_reason_is_refused(
        self,
        control: ControlPlane,
        factory: sessionmaker[Session],
        linked: list[str],
    ) -> None:
        """The same bargain /kill strikes. This is the act that lets CROS
        allocate work to a channel, and it is a claim nothing here can check."""
        handle = f"@t-{uuid.uuid4().hex[:8]}"
        linked.append(handle)
        view = control.link_account(platform="tiktok", handle=handle, by_user_id=OPERATOR)

        with pytest.raises(CrosError, match="needs a reason"):
            control.assert_health(view.account_id, reason="   ", by_user_id=OPERATOR)

        session = factory()
        try:
            row = session.get(Account, view.account_id)
            assert row is not None
            assert row.health == AccountHealth.UNKNOWN.value
        finally:
            session.close()

    def test_a_stranger_cannot_link_or_bless_a_channel(
        self, control: ControlPlane, linked: list[str]
    ) -> None:
        """Inventory is not a decision, but it is still not everybody's."""
        handle = f"@t-{uuid.uuid4().hex[:8]}"

        with pytest.raises(UnauthorisedError):
            control.link_account(platform="tiktok", handle=handle, by_user_id=STRANGER)

    def test_linking_the_same_channel_twice_is_refused(
        self, control: ControlPlane, linked: list[str]
    ) -> None:
        """The friendly behaviour - quietly update - is the wrong one: a second
        run is far likelier to be a typo than an intention, and it would
        overwrite the metrics of a channel already carrying history."""
        handle = f"@t-{uuid.uuid4().hex[:8]}"
        linked.append(handle)
        control.link_account(platform="tiktok", handle=handle, by_user_id=OPERATOR)

        with pytest.raises(CrosError, match="already linked"):
            control.link_account(platform="tiktok", handle=handle, by_user_id=OPERATOR)


# =============================================================================
# Clip cards: the decision on the phone rather than at a terminal
# =============================================================================


class TestClipCards:
    """Gap 9, closed. ``cli.clips --approve`` already decided; what was missing
    was any way to decide from the place the operator actually is."""

    def test_a_clip_card_carries_an_approval_and_four_refusals(
        self,
        clip_control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        clip_id = _clip_row(factory, cleanup)

        clip_control.present_clip(clip_id, to_user_id=OPERATOR)

        labels = [button.label for button in notifier.last.buttons]
        assert labels[0] == "Approve"
        assert len(labels) == 5
        assert str(clip_id) in notifier.last.text

    def test_a_card_with_no_reachable_store_says_so_rather_than_implying_a_video(
        self,
        clip_control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """Approving a clip is a claim that a person watched it.

        With no storage wired there is no presigned URL to hand Telegram, so
        the card carries no video - and it has to say that, or it is asking
        somebody to approve a video it never showed them.
        """
        clip_id = _clip_row(factory, cleanup)

        clip_control.present_clip(clip_id, to_user_id=OPERATOR)

        assert notifier.last.media_key is None
        assert "No video is attached" in notifier.last.text
        assert "cros.cli.clips --show" in notifier.last.text

    def test_pressing_approve_decides_the_clip(
        self,
        clip_control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        clip_id = _clip_row(factory, cleanup)
        clip_control.present_clip(clip_id, to_user_id=OPERATOR)
        approve = _button_ids(notifier)[0]

        outcome = clip_control.press(approve, by_user_id=OPERATOR)

        assert outcome.applied
        assert outcome.entity_type == CLIP_ENTITY
        assert outcome.entity_id == clip_id
        assert _clip_state(factory, clip_id) == ClipState.HUMAN_APPROVED.value

    def test_an_unoriginal_clip_is_not_offered_approve(
        self,
        clip_control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """A press that would queue a refusal looks like a dead button."""
        clip_id = _clip_row(
            factory,
            cleanup,
            originality={"passed": False, "failures": ["one passage is 100% of the clip"]},
        )
        clip_control.present_clip(clip_id, to_user_id=OPERATOR)

        labels = [button.label for button in notifier.last.buttons]
        assert "Approve" not in labels
        assert labels, "the rejections are still offered"

    def test_each_rejection_button_records_its_own_reason(
        self,
        clip_control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """The reason the four buttons exist, asserted where it lands.

        ``reject_clip`` refuses an empty reason because the rejection is
        terminal and the audit event is the only record of what was wrong. A
        card that pressed all four through one generic sentence would satisfy
        the check and defeat it.

        Both halves are asserted, because both are the point. The **category**
        differs per button, which is what makes a list of rejections readable;
        the operator's **sentence** is in there too, which is what makes any
        one of them useful to the next attempt. Recording only the category is
        what the card did before, and what the operator called blocking.
        """
        seen: set[str] = set()
        for index in (1, 2, 3, 4):
            clip_id = _clip_row(factory, cleanup)
            clip_control.present_clip(clip_id, to_user_id=OPERATOR)

            clip_control.press(_button_ids(notifier)[index], by_user_id=OPERATOR)
            # Nothing has moved yet: the press asked, and a clip is only
            # rejected by an answer.
            assert _clip_state(factory, clip_id) == ClipState.VIDEO_REVIEW_REQUIRED.value

            mine = f"the problem is at 0:0{index}"
            clip_control.reply(
                chat_id=notifier._chat_id,
                message_id=_question_message(factory, clip_id),
                text=mine,
                by_user_id=OPERATOR,
            )

            assert _clip_state(factory, clip_id) == ClipState.HUMAN_REJECTED.value
            reason = _clip_reason(factory, clip_id)
            assert mine in reason, "the operator's own words are not in the record"
            seen.add(reason)

        assert len(seen) == 4, "four buttons recorded fewer than four reasons"

    def test_a_rejection_button_asks_before_it_ends_the_clip(
        self,
        clip_control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """The operator's complaint, pinned.

        Pressing "Bad cut" used to end the clip against a sentence CROS wrote,
        leaving nowhere to say where the cut was actually bad. It asks now, and
        the question is a real one: it goes out with the keyboard aimed at it,
        so the answer comes back attached and routable.
        """
        clip_id = _clip_row(factory, cleanup)
        clip_control.present_clip(clip_id, to_user_id=OPERATOR)

        clip_control.press(_button_ids(notifier)[1], by_user_id=OPERATOR)

        assert _clip_state(factory, clip_id) == ClipState.VIDEO_REVIEW_REQUIRED.value
        assert notifier.last.force_reply is True
        assert notifier.last.input_placeholder

    def test_the_other_buttons_on_a_pressed_card_are_dead(
        self,
        clip_control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """One card, one decision. Pressing Approve voids its four siblings.

        Not the same guarantee as the one below: this one holds even if the
        clip had somehow stayed put, because the token itself is gone.
        """
        clip_id = _clip_row(factory, cleanup)
        clip_control.present_clip(clip_id, to_user_id=OPERATOR)
        buttons = _button_ids(notifier)
        clip_control.press(buttons[0], by_user_id=OPERATOR)

        with pytest.raises((ActionExpiredError, ActionAlreadyConsumedError)):
            clip_control.press(buttons[1], by_user_id=OPERATOR)

        assert _clip_state(factory, clip_id) == ClipState.HUMAN_APPROVED.value

    def test_a_card_pressed_after_the_clip_moved_on_is_refused_in_words(
        self,
        clip_control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """Scrollback is not a live keyboard, for clips as for campaigns.

        A card from this morning, a clip decided at the terminal since, and a
        press now. ``clip_tasks`` refuses a wrong-state clip with a plain
        error, which is right for a CLI and wrong for a button - so the plane
        checks the state itself and answers with a sentence.
        """
        from cros.infrastructure.workers import clip_tasks

        clip_id = _clip_row(factory, cleanup)
        clip_control.present_clip(clip_id, to_user_id=OPERATOR)
        approve = _button_ids(notifier)[0]
        # Decided elsewhere - at the terminal, by the same operator.
        clip_tasks.reject_clip(
            clip_id, reason="rejected at the terminal", actor=Actor.human("operator")
        )

        outcome = clip_control.press(approve, by_user_id=OPERATOR)

        assert not outcome.applied
        assert "moved on" in outcome.message
        assert "clip" in outcome.message
        # The decision taken elsewhere stands; the press changed nothing.
        assert _clip_state(factory, clip_id) == ClipState.HUMAN_REJECTED.value

    def test_the_kill_switch_stops_approval_but_not_rejection(
        self,
        clip_control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """The asymmetry ``clip_tasks`` already declares, reaching the card.

        Approving advances a clip toward publication and is halted. Rejecting
        reduces what the system will do, and an operator who has just thrown
        the switch is the one person who should still be able to clear a queue.

        Rejecting is two steps now - a question, then an answer - and the
        switch has to stay out of the way of both. A card that asked and then
        refused the reply would be worse than one that refused the press: the
        operator has already typed.
        """
        approved_clip = _clip_row(factory, cleanup)
        clip_control.present_clip(approved_clip, to_user_id=OPERATOR)
        approve = _button_ids(notifier)[0]

        rejected_clip = _clip_row(factory, cleanup)
        clip_control.present_clip(rejected_clip, to_user_id=OPERATOR)
        reject = _button_ids(notifier)[1]

        clip_control.kill(reason="testing the switch", by_user_id=OPERATOR)

        with pytest.raises(KillSwitchActiveError):
            clip_control.press(approve, by_user_id=OPERATOR)
        assert _clip_state(factory, approved_clip) == ClipState.VIDEO_REVIEW_REQUIRED.value

        clip_control.press(reject, by_user_id=OPERATOR)
        clip_control.reply(
            chat_id=notifier._chat_id,
            message_id=_question_message(factory, rejected_clip),
            text="cuts into the next sentence at 0:11",
            by_user_id=OPERATOR,
        )
        assert _clip_state(factory, rejected_clip) == ClipState.HUMAN_REJECTED.value

    def test_a_plane_without_a_decider_refuses_rather_than_deciding(
        self,
        control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """The default is inert, like ``NullDispatcher``.

        A control plane assembled without this wiring should refuse the press
        rather than turn out to be surprisingly able to approve video.
        """
        clip_id = _clip_row(factory, cleanup)
        control.present_clip(clip_id, to_user_id=OPERATOR)

        with pytest.raises(CrosError, match="No clip decider"):
            control.press(_button_ids(notifier)[0], by_user_id=OPERATOR)

        assert _clip_state(factory, clip_id) == ClipState.VIDEO_REVIEW_REQUIRED.value

    def test_the_clip_queue_lists_only_what_is_waiting_to_be_watched(
        self,
        clip_control: ControlPlane,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        waiting = _clip_row(factory, cleanup)
        published = _clip_row(factory, cleanup, state=ClipState.PUBLISHED)

        page = clip_control.clip_queue(limit=50)

        assert page.views, "a clip is waiting and the queue is empty"
        assert all(view.state == ClipState.VIDEO_REVIEW_REQUIRED.value for view in page.views)
        assert published not in [view.clip_id for view in page.views]
        # The count is of the queue, not of the page. It is what tells an
        # operator with a backlog that one exists, and it used to be the length
        # of whatever the cap had just sent.
        assert page.total >= len(page.views)
        # Presence is asserted through the single-clip read rather than the
        # queue: ``in_state`` is oldest-first under a limit, so on a database
        # with a backlog the clip made a moment ago is legitimately past the
        # end of the first page.
        assert clip_control.clip(waiting).state == ClipState.VIDEO_REVIEW_REQUIRED.value


# =============================================================================
# The remedy, end to end
# =============================================================================


class TestRemedyDrivenButtons:
    """A campaign waiting on a channel that does not exist yet (SPEC 17).

    The unit tests prove the vocabulary and the wording. What only Postgres
    shows is the coupling between them: the remedy is a column, the buttons are
    rows minted from it, and the column has to be cleared by the very
    transition the button causes. A remedy that outlived its state would put a
    "link a channel" button on a campaign that has moved on to something else.
    """

    def test_a_parked_campaign_is_told_what_to_create(
        self,
        control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        campaign_id = _campaign(
            factory,
            cleanup,
            state=CampaignState.REVIEW_REQUIRED,
            remedy=Remedy.NEW_CHANNEL,
        )
        control.present(campaign_id, to_user_id=OPERATOR)

        offered = _actions_offered(factory, notifier)
        assert ControlAction.RE_EVALUATE.value in offered
        # Superseded, not shown beside it: one decision, one button - and since
        # both wear the word "Approve", superseded has to be read off the row.
        assert ControlAction.RERUN_GATES.value not in offered
        assert [button.label for button in notifier.last.buttons] == ["Approve", "Reject"]
        assert "This campaign requires a new dedicated channel." in notifier.last.text

    def test_an_unrelated_parking_gets_the_ordinary_buttons(
        self,
        control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """A campaign parked on an unpriceable payout is not waiting on an account."""
        campaign_id = _campaign(factory, cleanup, state=CampaignState.REVIEW_REQUIRED)
        control.present(campaign_id, to_user_id=OPERATOR)

        offered = _actions_offered(factory, notifier)
        assert ControlAction.RERUN_GATES.value in offered
        assert ControlAction.RE_EVALUATE.value not in offered
        # The same two words as the card above: what differs is the transition
        # behind them, which is exactly what the operator should not have to
        # work out from a verb.
        assert [button.label for button in notifier.last.buttons] == ["Approve", "Reject"]
        assert "channel" not in notifier.last.text

    def test_re_evaluating_re_enters_at_the_first_gate(
        self,
        control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """SPEC 5.4: never past a gate, however specific the button's name is."""
        campaign_id = _campaign(
            factory,
            cleanup,
            state=CampaignState.REVIEW_REQUIRED,
            remedy=Remedy.NEW_CHANNEL,
        )
        control.present(campaign_id, to_user_id=OPERATOR)
        button = _button_carrying(factory, notifier, ControlAction.RE_EVALUATE)

        outcome = control.press(button, by_user_id=OPERATOR)

        assert outcome.applied
        assert outcome.to_state == CampaignState.ETHICAL_REVIEW
        assert _state_of(factory, campaign_id) == CampaignState.ETHICAL_REVIEW

    def test_the_remedy_dies_with_the_state_that_carried_it(
        self,
        control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """The invariant the column depends on, asserted rather than assumed.

        ``TransitionService`` writes ``review_remedy`` on every transition and
        defaults it to NULL, so a move that names no remedy clears one. Without
        that, a campaign re-entering the gates would still be carrying "needs a
        channel" the next time anything read the row.
        """
        campaign_id = _campaign(
            factory,
            cleanup,
            state=CampaignState.REVIEW_REQUIRED,
            remedy=Remedy.NEW_CHANNEL,
        )
        assert _remedy_of(factory, campaign_id) == Remedy.NEW_CHANNEL.value

        control.present(campaign_id, to_user_id=OPERATOR)
        button = _button_carrying(factory, notifier, ControlAction.RE_EVALUATE)
        control.press(button, by_user_id=OPERATOR)

        assert _remedy_of(factory, campaign_id) is None

    def test_a_stale_re_evaluation_is_refused_like_any_other_press(
        self,
        control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """Remedy gating changes which button is drawn, never how it is checked.

        The token still carries ``expected_state``, so a card left in
        scrollback while the campaign moved on refuses exactly as before.
        """
        campaign_id = _campaign(
            factory,
            cleanup,
            state=CampaignState.REVIEW_REQUIRED,
            remedy=Remedy.NEW_CHANNEL,
        )
        control.present(campaign_id, to_user_id=OPERATOR)
        button = _button_carrying(factory, notifier, ControlAction.RE_EVALUATE)

        control.press(button, by_user_id=OPERATOR)  # first press moves it
        control.present(campaign_id, to_user_id=OPERATOR)
        second = _campaign(
            factory,
            cleanup,
            state=CampaignState.REVIEW_REQUIRED,
            remedy=Remedy.NEW_CHANNEL,
        )
        control.present(second, to_user_id=OPERATOR)
        stale = _button_carrying(factory, notifier, ControlAction.RE_EVALUATE)
        control.press(stale, by_user_id=OPERATOR)

        with pytest.raises(ActionAlreadyConsumedError):
            control.press(stale, by_user_id=OPERATOR)


# =============================================================================
# Presenting
# =============================================================================


class TestPresenting:
    def test_a_recommended_campaign_arrives_with_approve_and_reject(
        self,
        control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        campaign_id = _campaign(factory, cleanup)
        control.present(campaign_id, to_user_id=OPERATOR)

        assert [button.label for button in notifier.last.buttons] == ["Approve", "Reject"]
        assert str(campaign_id) in notifier.last.text

    def test_the_message_is_recorded_against_every_token(
        self,
        control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """Without the coordinates the card cannot be stripped after a press,
        and a spent card keeps looking pressable for ever."""
        campaign_id = _campaign(factory, cleanup)
        delivered = control.present(campaign_id)

        session = factory()
        try:
            rows = (
                session.execute(
                    select(TelegramAction).where(TelegramAction.entity_id == campaign_id)
                )
                .scalars()
                .all()
            )
            assert rows
            assert all(row.message_id == delivered.message_id for row in rows)
        finally:
            session.close()

    def test_a_state_with_no_actions_is_presented_without_buttons(
        self,
        control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """A campaign in SCORING is the system's, not the operator's."""
        campaign_id = _campaign(factory, cleanup, state=CampaignState.SCORING)
        control.present(campaign_id)
        assert notifier.last.buttons == ()

    def test_unmapped_clauses_arrive_before_the_card_that_decides_on_them(
        self,
        control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """The order is the whole point.

        A card is read from the top and pressed at the bottom. Clauses sent
        after it would sit under the buttons, where an operator who has already
        decided will not scroll - and these are the obligations the decision is
        about.
        """
        campaign_id = _partly_parsed_campaign(
            factory,
            cleanup,
            ("MUST add link in bio: https://example.test/r?ref=AF1", "20% OFF CODE: AF1"),
        )
        control.present(campaign_id, to_user_id=OPERATOR)

        assert len(notifier.sent) == 2
        clauses, card = notifier.sent
        assert "MUST add link in bio" in clauses.text
        assert "20% OFF CODE: AF1" in clauses.text
        assert clauses.buttons == ()
        assert str(campaign_id) in card.text

    def test_a_fully_mapped_brief_sends_only_the_card(
        self,
        control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """Nothing unmapped is the ordinary case and gets no extra message."""
        campaign_id = _partly_parsed_campaign(factory, cleanup, ())
        control.present(campaign_id, to_user_id=OPERATOR)
        assert len(notifier.sent) == 1

    def test_issuing_a_token_is_audited(
        self,
        control: ControlPlane,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        campaign_id = _campaign(factory, cleanup)
        control.present(campaign_id)

        session = factory()
        try:
            issued = (
                session.execute(
                    select(Event).where(
                        Event.event_type == EventType.TELEGRAM_ACTION_ISSUED.value,
                        Event.reason.contains(str(campaign_id)),
                    )
                )
                .scalars()
                .all()
            )
            assert len(issued) == 2
        finally:
            session.close()


# =============================================================================
# Pressing
# =============================================================================


class TestPressing:
    def test_approving_stops_at_manual_join_required(
        self,
        control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """SPEC 3.1: CROS never joins a campaign, even where an API exists.

        The approval is one press and two transitions, and the second one ends
        at a request to a human rather than at ACTIVE.
        """
        campaign_id = _campaign(factory, cleanup)
        control.present(campaign_id, to_user_id=OPERATOR)
        approve = _button_ids(notifier)[0]

        outcome = control.press(approve, by_user_id=OPERATOR)

        assert outcome.applied
        assert outcome.to_state == CampaignState.MANUAL_JOIN_REQUIRED
        assert _state_of(factory, campaign_id) == CampaignState.MANUAL_JOIN_REQUIRED

        events = _events(factory, campaign_id)
        assert EventType.CAMPAIGN_APPROVED.value in events
        assert EventType.MANUAL_JOIN_REQUESTED.value in events

    def test_a_second_press_of_the_same_button_changes_nothing(
        self,
        control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """Double-click and replay are the same event and get the same answer."""
        campaign_id = _campaign(factory, cleanup)
        control.present(campaign_id, to_user_id=OPERATOR)
        approve = _button_ids(notifier)[0]

        control.press(approve, by_user_id=OPERATOR)
        with pytest.raises(ActionAlreadyConsumedError):
            control.press(approve, by_user_id=OPERATOR)

        assert _state_of(factory, campaign_id) == CampaignState.MANUAL_JOIN_REQUIRED

    def test_the_other_button_on_the_card_dies_with_the_press(
        self,
        control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """Approve and Reject are drawn together and must not outlive each other.

        Without this, an approved campaign leaves a live Reject token behind
        it, and the transition it would attempt is one the machine happens to
        forbid - which is a lucky escape, not a design.
        """
        campaign_id = _campaign(factory, cleanup)
        control.present(campaign_id, to_user_id=OPERATOR)
        approve, reject = _button_ids(notifier)

        control.press(approve, by_user_id=OPERATOR)

        with pytest.raises(ActionExpiredError):
            control.press(reject, by_user_id=OPERATOR)

    def test_a_card_pressed_after_the_campaign_moved_on_is_refused(
        self,
        control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """Stale scrollback. The token is spent and nothing moves.

        Spent rather than restored: a button that re-armed itself by failing
        could be pressed for ever, and each attempt would look like a fresh
        decision in the audit log.
        """
        campaign_id = _campaign(factory, cleanup)
        control.present(campaign_id, to_user_id=OPERATOR)
        approve = _button_ids(notifier)[0]

        # Something else moves the campaign meanwhile: an expiry sweep, or a
        # second operator. Written directly, because what is under test is the
        # press arriving late - not how the campaign came to move.
        session = factory()
        try:
            campaign = session.get(Campaign, campaign_id)
            assert campaign is not None
            campaign.state = CampaignState.EXPIRED.value
            session.commit()
        finally:
            session.close()

        outcome = control.press(approve, by_user_id=OPERATOR)

        assert not outcome.applied
        assert "moved on" in outcome.message
        assert _state_of(factory, campaign_id) == CampaignState.EXPIRED
        assert EventType.ILLEGAL_TRANSITION_REFUSED.value in _events(factory, campaign_id)

    def test_an_expired_button_is_refused(
        self,
        control: ControlPlane,
        notifier: FakeNotificationProvider,
        clock: FrozenClock,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        campaign_id = _campaign(factory, cleanup)
        control.present(campaign_id, to_user_id=OPERATOR)
        approve = _button_ids(notifier)[0]

        clock.advance(hours=2)

        with pytest.raises(ActionExpiredError):
            control.press(approve, by_user_id=OPERATOR)
        assert _state_of(factory, campaign_id) == CampaignState.RECOMMENDED

    def test_a_press_is_audited_as_a_human_decision(
        self,
        control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """WHO is the operator, not the system that carried the message."""
        campaign_id = _campaign(factory, cleanup)
        control.present(campaign_id, to_user_id=OPERATOR)
        control.press(_button_ids(notifier)[0], by_user_id=OPERATOR)

        session = factory()
        try:
            approved = session.execute(
                select(Event).where(
                    Event.entity_id == campaign_id,
                    Event.event_type == EventType.CAMPAIGN_APPROVED.value,
                )
            ).scalar_one()
            assert approved.actor == f"HUMAN:{OPERATOR}"
        finally:
            session.close()

    def test_the_card_is_rewritten_without_its_buttons(
        self,
        control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        campaign_id = _campaign(factory, cleanup)
        control.present(campaign_id, to_user_id=OPERATOR)
        control.press(_button_ids(notifier)[0], by_user_id=OPERATOR)

        assert notifier.edits
        _, replacement = notifier.edits[-1]
        assert replacement.buttons == ()


# =============================================================================
# Who may press
# =============================================================================


class TestAuthorisation:
    def test_an_unlisted_user_is_refused_and_recorded(
        self,
        control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        campaign_id = _campaign(factory, cleanup)
        control.present(campaign_id, to_user_id=OPERATOR)
        approve = _button_ids(notifier)[0]

        with pytest.raises(UnauthorisedError):
            control.press(approve, by_user_id=STRANGER)

        assert _state_of(factory, campaign_id) == CampaignState.RECOMMENDED

        session = factory()
        try:
            attempts = (
                session.execute(
                    select(Event).where(
                        Event.event_type == EventType.UNAUTHORISED_ACCESS_ATTEMPT.value,
                        Event.actor == f"HUMAN:{STRANGER}",
                    )
                )
                .scalars()
                .all()
            )
            assert attempts
        finally:
            session.close()

    def test_a_refused_press_does_not_spend_the_token(
        self,
        control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """Authorisation runs before consumption for exactly this reason.

        A stranger able to burn the operator's buttons could not approve
        anything, but could stop the operator approving anything - which is
        most of what an attacker would want from a control plane.
        """
        campaign_id = _campaign(factory, cleanup)
        control.present(campaign_id, to_user_id=OPERATOR)
        approve = _button_ids(notifier)[0]

        with pytest.raises(UnauthorisedError):
            control.press(approve, by_user_id=STRANGER)

        outcome = control.press(approve, by_user_id=OPERATOR)
        assert outcome.applied

    def test_an_empty_allowlist_authorises_nobody(
        self, wired: None, notifier: FakeNotificationProvider, clock: FrozenClock
    ) -> None:
        """SPEC 49: an unconfigured control plane is closed, not open."""
        closed = ControlPlane(notifier, allowed_user_ids=frozenset(), clock=clock)
        with pytest.raises(UnauthorisedError):
            closed.authorise(OPERATOR)


# =============================================================================
# The kill switch
# =============================================================================


class TestKillSwitch:
    def test_the_switch_blocks_an_approval(
        self,
        control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        campaign_id = _campaign(factory, cleanup)
        control.present(campaign_id, to_user_id=OPERATOR)
        approve = _button_ids(notifier)[0]

        control.kill(reason="account looks compromised", by_user_id=OPERATOR)
        try:
            with pytest.raises(KillSwitchActiveError):
                control.press(approve, by_user_id=OPERATOR)
            assert _state_of(factory, campaign_id) == CampaignState.RECOMMENDED
        finally:
            control.resume(reason="test cleanup", by_user_id=OPERATOR)

    def test_the_switch_does_not_block_a_rejection(
        self,
        control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """Rejecting reduces what the system will do.

        Blocking it would make the switch harder to use in the emergency it
        exists for while preventing nothing: an operator who has just halted
        everything is the one person who should still be able to clear a queue.
        """
        campaign_id = _campaign(factory, cleanup)
        control.present(campaign_id, to_user_id=OPERATOR)
        reject = _button_ids(notifier)[1]

        control.kill(reason="halted", by_user_id=OPERATOR)
        try:
            outcome = control.press(reject, by_user_id=OPERATOR)
            assert outcome.applied
            assert _state_of(factory, campaign_id) == CampaignState.HUMAN_REJECTED
        finally:
            control.resume(reason="test cleanup", by_user_id=OPERATOR)

    def test_the_switch_survives_being_read_by_a_different_instance(
        self, control: ControlPlane, factory: sessionmaker[Session]
    ) -> None:
        """SPEC 32: it is in Postgres, so it is not one process's opinion."""
        control.kill(reason="thrown here", by_user_id=OPERATOR)
        try:
            assert PostgresKillSwitch(session_factory=factory).is_active()
        finally:
            control.resume(reason="test cleanup", by_user_id=OPERATOR)


# =============================================================================
# Re-parse: the gap M5 was built to close
# =============================================================================


class TestReleasingAParkedCampaign:
    def test_re_parsing_is_not_on_the_card_and_still_goes_back_before_the_parser(
        self,
        control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """A campaign parked for an incomplete spec needs a *different* spec.

        Re-entering at ETHICAL_REVIEW re-judges the same cached parse and parks
        it again, for ever. DEDUPED is before the parser, so the brief is read
        again - and it is still before the ethical gate, so nothing is skipped.

        The card no longer offers it: re-reading a brief is not one of the two
        decisions a card is for, so it is `off_card` and reached from the
        terminal. Both halves are asserted here, because "not on the card" is
        only acceptable while the transition itself still works.
        """
        campaign_id = _campaign(factory, cleanup, state=CampaignState.REVIEW_REQUIRED)
        control.present(campaign_id, to_user_id=OPERATOR)

        assert ControlAction.REPARSE.value not in _actions_offered(factory, notifier)

        campaign_tasks.reparse_brief(
            campaign_id,
            reason="The rate was read in the wrong unit.",
            actor=Actor.human("tests"),
        )

        assert _state_of(factory, campaign_id) == CampaignState.DEDUPED

    def test_re_running_the_gates_lands_inside_the_ethical_gate(
        self,
        control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        campaign_id = _campaign(factory, cleanup, state=CampaignState.REVIEW_REQUIRED)
        control.present(campaign_id, to_user_id=OPERATOR)

        rerun = _button_carrying(factory, notifier, ControlAction.RERUN_GATES)

        control.press(rerun, by_user_id=OPERATOR)
        assert _state_of(factory, campaign_id) == CampaignState.ETHICAL_REVIEW

    def test_the_destructive_choice_is_offered_last(
        self,
        control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        campaign_id = _campaign(factory, cleanup, state=CampaignState.REVIEW_REQUIRED)
        control.present(campaign_id, to_user_id=OPERATOR)
        # The word is "Reject" now - the same word the same decision carries at
        # RECOMMENDED - and what this holds down is the position, not the verb.
        assert notifier.last.buttons[-1].label == "Reject"
        assert _actions_offered(factory, notifier)[ControlAction.DISCARD.value] == (
            notifier.last.buttons[-1].action_id
        )


# =============================================================================
# Reading
# =============================================================================


class TestQueue:
    def test_the_queue_holds_only_what_is_waiting_on_a_person(
        self,
        control: ControlPlane,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        waiting = _campaign(factory, cleanup, state=CampaignState.RECOMMENDED)
        working = _campaign(factory, cleanup, state=CampaignState.SCORING)

        ids = {view.campaign_id for view in control.queue(limit=50)}
        assert waiting in ids
        assert working not in ids

    def test_an_unknown_campaign_is_an_error_not_an_empty_card(self, control: ControlPlane) -> None:
        with pytest.raises(CrosError):
            control.campaign(uuid.uuid4())

    def test_status_counts_what_is_waiting(
        self,
        control: ControlPlane,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        _campaign(factory, cleanup, state=CampaignState.RECOMMENDED)
        status = control.status()

        assert status.counts.get(CampaignState.RECOMMENDED.value)
        assert CampaignState.RECOMMENDED.value in status.awaiting_human


# =============================================================================
# Publishing and measuring from the phone
#
# The two decisions that could not be buttons. A URL and a view count have no
# categories to draw a keyboard from, so the card asks a question and the answer
# arrives as a reply to it. What only Postgres shows is that an answer is
# claimed exactly once, refused when the post has moved on, and - the one place
# this deliberately differs from a button - *not* claimed when what arrived
# could not be read.
# =============================================================================


def _question_message(factory: sessionmaker[Session], entity_id: uuid.UUID) -> int:
    """The message id the live question was asked in.

    Read from the row rather than from the fake transport, which is also the
    assertion that :meth:`ActionStore.attach_message` ran: a prompt with no
    message attached is unreachable, because an answer is looked up by nothing
    else.
    """
    session = factory()
    try:
        rows = (
            session.execute(
                select(TelegramAction).where(
                    TelegramAction.entity_id == entity_id,
                    TelegramAction.consumed_at.is_(None),
                )
            )
            .scalars()
            .all()
        )
        prompts = [row for row in rows if row.payload.get("prompt_kind")]
        assert len(prompts) == 1, f"expected one live question, found {len(prompts)}"
        assert prompts[0].message_id is not None, "the question was never attached to a message"
        return int(prompts[0].message_id)
    finally:
        session.close()


def _press_question(
    control: ControlPlane,
    notifier: FakeNotificationProvider,
    factory: sessionmaker[Session],
    post_id: uuid.UUID,
    action: ControlAction,
) -> int:
    """Show the post, press one of its questions, return where it was asked."""
    control.present_post(post_id, to_user_id=OPERATOR)
    offered = {button.label: button.action_id for button in notifier.last.buttons}
    spec = prompt_for(action)
    assert spec is not None
    control.press(offered[spec.label], by_user_id=OPERATOR)
    return _question_message(factory, post_id)


@pytest.mark.usefixtures("wired")
class TestAskingForAValue:
    def test_a_prepared_post_offers_the_two_answers_it_can_have(
        self,
        post_control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """It went up, at a URL, or it did not, for a reason. Nothing else."""
        post_id = _prepared_post(factory, cleanup)

        post_control.present_post(post_id, to_user_id=OPERATOR)

        assert len(notifier.last.buttons) == 2
        assert not notifier.last.force_reply, "the card itself asks nothing"

    def test_pressing_one_asks_it_with_the_keyboard_aimed_at_the_question(
        self,
        post_control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """``force_reply`` is the whole routing mechanism.

        Without it the answer arrives as a bare line of text with nothing tying
        it to the post it is about, and the only way back would be to remember
        somewhere what CROS last asked this chat.
        """
        post_id = _prepared_post(factory, cleanup)

        _press_question(post_control, notifier, factory, post_id, ControlAction.CONFIRM_PUBLISHED)

        assert notifier.last.force_reply is True
        assert notifier.last.buttons == ()
        assert notifier.last.input_placeholder

    def test_the_other_question_stops_being_offered(
        self,
        post_control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """One card, one decision - the rule the clip card already follows.

        Pressing "it is up" voids "could not post it": they are answers to the
        same question about the same post, and both being live would let one
        card record two contradictory facts.
        """
        post_id = _prepared_post(factory, cleanup)
        post_control.present_post(post_id, to_user_id=OPERATOR)
        buttons = _button_ids(notifier)

        post_control.press(buttons[0], by_user_id=OPERATOR)

        with pytest.raises((ActionAlreadyConsumedError, ActionExpiredError)):
            post_control.press(buttons[1], by_user_id=OPERATOR)

    def test_a_question_is_not_asked_of_a_post_that_moved_on(
        self,
        post_control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """Checked before the question goes out, not only when it is answered.

        An operator asked for the URL of a post somebody already confirmed at a
        terminal would be answering about something that is no longer waiting
        on them.
        """
        post_id = _prepared_post(factory, cleanup)
        post_control.present_post(post_id, to_user_id=OPERATOR)
        button = _button_ids(notifier)[0]
        publish_tasks.confirm_published(
            post_id, url="https://tiktok.com/@x/video/9", actor=Actor.human("someone else")
        )

        outcome = post_control.press(button, by_user_id=OPERATOR)

        assert outcome.applied is False
        assert outcome.asked is None
        assert "moved on" in outcome.message


@pytest.mark.usefixtures("wired")
class TestAnsweringIt:
    def test_a_url_makes_the_post_live_and_the_clip_published(
        self,
        post_control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """The clause of "finished" that had no path from a phone until now."""
        post_id = _prepared_post(factory, cleanup)
        asked_in = _press_question(
            post_control, notifier, factory, post_id, ControlAction.CONFIRM_PUBLISHED
        )

        outcome = post_control.reply(
            chat_id=notifier._chat_id,
            message_id=asked_in,
            text="https://www.tiktok.com/@me/video/7412345678901234567",
            by_user_id=OPERATOR,
        )

        assert outcome is not None
        assert outcome.applied is True
        assert _post_state(factory, post_id) == PostState.LIVE.value

    def test_a_view_count_is_recorded_as_typed_in_by_a_human(
        self,
        post_control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """V7 #6: a number read off a screen says so in the row it becomes.

        There is no path here that records a phone-typed figure as anything
        better, because a dispute argued from it has to say where it came from.
        """
        post_id = _live_post(factory, cleanup)
        asked_in = _press_question(
            post_control, notifier, factory, post_id, ControlAction.OBSERVE_VIEWS
        )

        post_control.reply(
            chat_id=notifier._chat_id,
            message_id=asked_in,
            text="12 345",
            by_user_id=OPERATOR,
        )

        metrics = _metrics_of(factory, post_id)
        assert len(metrics) == 1
        assert metrics[0].views == 12345
        assert metrics[0].evidence_source == EvidenceSource.HUMAN_ENTRY.value

    def test_a_rounded_count_is_refused_and_the_question_stays_live(
        self,
        post_control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """The one place this deliberately differs from a button.

        ``12.3K`` is what the post shows and it is not a count - expanding it
        would put up to fifty invented views into the table M7 exists to keep
        honest. Refusing it must not cost the card, because mistyping is not a
        decision: the same question is answered a second time and lands.
        """
        post_id = _live_post(factory, cleanup)
        asked_in = _press_question(
            post_control, notifier, factory, post_id, ControlAction.OBSERVE_VIEWS
        )

        refused = post_control.reply(
            chat_id=notifier._chat_id, message_id=asked_in, text="12.3K", by_user_id=OPERATOR
        )

        assert refused is not None
        assert refused.applied is False
        assert refused.spent is False
        assert _metrics_of(factory, post_id) == []

        again = post_control.reply(
            chat_id=notifier._chat_id, message_id=asked_in, text="12300", by_user_id=OPERATOR
        )
        assert again is not None and again.applied is True

    def test_the_same_question_cannot_be_answered_twice(
        self,
        post_control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """An answer is one-shot, by the same claim a button is."""
        post_id = _live_post(factory, cleanup)
        asked_in = _press_question(
            post_control, notifier, factory, post_id, ControlAction.OBSERVE_VIEWS
        )
        post_control.reply(
            chat_id=notifier._chat_id, message_id=asked_in, text="900", by_user_id=OPERATOR
        )

        assert (
            post_control.reply(
                chat_id=notifier._chat_id, message_id=asked_in, text="901", by_user_id=OPERATOR
            )
            is None
        ), "a consumed prompt is no longer findable, so the message answers nothing"
        assert len(_metrics_of(factory, post_id)) == 1

    def test_an_answer_to_something_else_is_not_an_answer(
        self,
        post_control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """Silence, not a correction.

        Somebody quoting an old card to make a remark is having a conversation.
        A bot that answered would be wrong far more often than it was right.
        """
        post_id = _prepared_post(factory, cleanup)
        post_control.present_post(post_id, to_user_id=OPERATOR)

        assert (
            post_control.reply(
                chat_id=notifier._chat_id,
                message_id=999_999,
                text="https://example.com/x",
                by_user_id=OPERATOR,
            )
            is None
        )

    def test_a_reply_to_the_card_itself_is_not_an_answer(
        self,
        post_control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """``prompt_kind`` earning its keep.

        The card's own buttons are live, unconsumed rows attached to the card's
        message. Swiping to reply on the card must not be read as an answer to
        a question that was never asked there.
        """
        post_id = _prepared_post(factory, cleanup)
        post_control.present_post(post_id, to_user_id=OPERATOR)
        card = _card_message(factory, post_id)

        assert (
            post_control.reply(
                chat_id=notifier._chat_id,
                message_id=card,
                text="https://example.com/x",
                by_user_id=OPERATOR,
            )
            is None
        )

    def test_an_answer_that_arrives_after_the_post_moved_on_is_refused_and_spent(
        self,
        post_control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """A stale answer is a used card, not a re-armed one.

        The same bargain a stale press strikes. Leaving it live would let one
        question be answered for ever, against whatever state the post reached
        next.
        """
        post_id = _prepared_post(factory, cleanup)
        asked_in = _press_question(
            post_control, notifier, factory, post_id, ControlAction.CONFIRM_PUBLISHED
        )
        publish_tasks.confirm_published(
            post_id, url="https://tiktok.com/@x/video/1", actor=Actor.human("a terminal")
        )

        outcome = post_control.reply(
            chat_id=notifier._chat_id,
            message_id=asked_in,
            text="https://tiktok.com/@x/video/2",
            by_user_id=OPERATOR,
        )

        assert outcome is not None
        assert outcome.applied is False
        assert outcome.spent is True

    def test_a_question_left_all_day_expires(
        self,
        post_control: ControlPlane,
        notifier: FakeNotificationProvider,
        clock: FrozenClock,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """The same TTL a button has, for the same reason."""
        post_id = _live_post(factory, cleanup)
        asked_in = _press_question(
            post_control, notifier, factory, post_id, ControlAction.OBSERVE_VIEWS
        )
        clock.advance(hours=25)

        assert (
            post_control.reply(
                chat_id=notifier._chat_id, message_id=asked_in, text="500", by_user_id=OPERATOR
            )
            is None
        )

    def test_a_stranger_cannot_answer(
        self,
        post_control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """Authorisation is the first thing a reply meets, as for every press."""
        post_id = _live_post(factory, cleanup)
        asked_in = _press_question(
            post_control, notifier, factory, post_id, ControlAction.OBSERVE_VIEWS
        )

        with pytest.raises(UnauthorisedError):
            post_control.reply(
                chat_id=notifier._chat_id, message_id=asked_in, text="500", by_user_id=STRANGER
            )

    def test_a_failure_is_recorded_with_the_sentence_the_operator_typed(
        self,
        post_control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """Prose, which is exactly what the four canned clip rejections cannot be.

        A publication failure has no categories - the app crashed, the file was
        rejected, the account was logged out - so the reason has to be typed,
        and this is the mechanism that lets it be typed from a phone.
        """
        post_id = _prepared_post(factory, cleanup)
        asked_in = _press_question(
            post_control, notifier, factory, post_id, ControlAction.PUBLISH_FAILED
        )

        post_control.reply(
            chat_id=notifier._chat_id,
            message_id=asked_in,
            text="the app rejected the file for being too long",
            by_user_id=OPERATOR,
        )

        assert _post_state(factory, post_id) == PostState.FAILED.value


def _card_message(factory: sessionmaker[Session], entity_id: uuid.UUID) -> int:
    """Where the card carrying an entity's buttons was rendered."""
    session = factory()
    try:
        rows = (
            session.execute(select(TelegramAction).where(TelegramAction.entity_id == entity_id))
            .scalars()
            .all()
        )
        ids = {row.message_id for row in rows if not row.payload.get("prompt_kind")}
        assert len(ids) == 1
        return int(ids.pop())
    finally:
        session.close()


@pytest.mark.usefixtures("wired")
class TestChoosingAChannel:
    def test_one_button_per_channel_that_may_be_published_as(
        self,
        post_control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """The choice is the card, because nothing else in CROS makes it."""
        clip_id = _clip_row(factory, cleanup, state=ClipState.HUMAN_APPROVED)
        _attach_media(factory, clip_id)
        _account_row(factory, cleanup)
        _account_row(factory, cleanup)

        post_control.present_publish_choice(clip_id, to_user_id=OPERATOR)

        assert len(notifier.last.buttons) == 2
        assert all("Post as tiktok:" in button.label for button in notifier.last.buttons)

    def test_a_channel_that_may_not_be_published_as_gets_no_button(
        self,
        post_control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """UNKNOWN is where every channel starts, and it is not publishable.

        Offering the button anyway would be offering something the task refuses,
        and an offer nobody can accept is worse than no offer - so the card says
        why instead.
        """
        clip_id = _clip_row(factory, cleanup, state=ClipState.HUMAN_APPROVED)
        _attach_media(factory, clip_id)
        _account_row(factory, cleanup, health=AccountHealth.UNKNOWN)

        post_control.present_publish_choice(clip_id, to_user_id=OPERATOR)

        assert notifier.last.buttons == ()
        assert "HEALTHY" in notifier.last.text

    def test_pressing_one_prepares_against_the_channel_it_named(
        self,
        post_control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """The account comes off the token, where the card put it.

        Not from anything the phone sent and not from a lookup done now, so the
        channel prepared for is the one whose name was on the button that was
        read - even if the accounts table has changed underneath since.
        """
        clip_id = _clip_row(factory, cleanup, state=ClipState.HUMAN_APPROVED)
        _attach_media(factory, clip_id)
        account_id = _account_row(factory, cleanup)
        post_control.present_publish_choice(clip_id, to_user_id=OPERATOR)

        outcome = post_control.press(_button_ids(notifier)[0], by_user_id=OPERATOR)

        assert outcome.applied is True
        assert outcome.follow_with_post is not None
        cleanup.append(outcome.follow_with_post)
        session = factory()
        try:
            post = session.get(Post, outcome.follow_with_post)
            assert post is not None
            assert post.account_id == account_id
        finally:
            session.close()

    def test_the_package_and_then_the_card_that_confirms_it(
        self,
        post_control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """A phone must not be a worse interface than the terminal.

        ``--prepare`` prints the link, the caption and the steps; a card that
        showed less would make the terminal the real interface and this a
        shortcut to it. The post card follows on its own, so confirming does not
        need a command to be typed.
        """
        clip_id = _clip_row(factory, cleanup, state=ClipState.HUMAN_APPROVED)
        _attach_media(factory, clip_id)
        _account_row(factory, cleanup)
        post_control.present_publish_choice(clip_id, to_user_id=OPERATOR)

        outcome = post_control.press(_button_ids(notifier)[0], by_user_id=OPERATOR)
        assert outcome.follow_with_post is not None
        cleanup.append(outcome.follow_with_post)

        package = outcome.message
        assert "memory://" in package, "the link the operator downloads from"
        assert "Caption" in package
        assert len(notifier.last.buttons) == 2, "the post card followed, with its questions"

    def test_a_button_naming_no_channel_cannot_be_minted(
        self,
        post_control: ControlPlane,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """Refused at issue, not at press.

        A token missing the account would be a live button that fails at the
        moment it is pressed, which is the worst possible time to find out.
        """
        clip_id = _clip_row(factory, cleanup, state=ClipState.HUMAN_APPROVED)
        store = ActionStore()

        session = factory()
        try:
            with pytest.raises(CrosError):
                store.issue(
                    session,
                    spec=spec_for(ControlAction.PREPARE_PUBLICATION),
                    entity_id=clip_id,
                )
        finally:
            session.rollback()
            session.close()


@pytest.mark.usefixtures("wired")
class TestTheBriefNarrowsTheChoice:
    """The half of allocation that is worth having, on the card.

    Nothing in CROS chooses a channel. What the card can do is stop offering the
    ones the advertiser will not pay for - and name them, so one button where
    four were expected reads as an answer rather than as a bug.
    """

    def test_a_channel_the_brief_rejects_gets_no_button(
        self,
        post_control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        campaign_id = _demanding_campaign(
            factory, cleanup, AudienceRequirements(niches=("cooking",))
        )
        clip_id = _clip_row(
            factory, cleanup, state=ClipState.HUMAN_APPROVED, campaign_id=campaign_id
        )
        _attach_media(factory, clip_id)
        _account_row(factory, cleanup, niches=["fitness"])
        fits = _account_row(factory, cleanup, niches=["cooking"])

        post_control.present_publish_choice(clip_id, to_user_id=OPERATOR)

        assert len(notifier.last.buttons) == 1
        assert _handle_of(factory, fits) in notifier.last.buttons[0].label

    def test_the_refused_channels_are_named_with_the_reason(
        self,
        post_control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """Named rather than dropped.

        A card that silently showed one button where the operator expected two
        looks broken. Naming the other tells them whether to fix a follower
        count or pick a different channel.
        """
        campaign_id = _demanding_campaign(
            factory, cleanup, AudienceRequirements(niches=("cooking",))
        )
        clip_id = _clip_row(
            factory, cleanup, state=ClipState.HUMAN_APPROVED, campaign_id=campaign_id
        )
        _attach_media(factory, clip_id)
        _account_row(factory, cleanup, niches=["fitness"])
        _account_row(factory, cleanup, niches=["cooking"])

        post_control.present_publish_choice(clip_id, to_user_id=OPERATOR)

        assert "Not offered for this campaign:" in notifier.last.text
        assert "fitness" in notifier.last.text

    def test_no_channel_meeting_the_brief_says_that_and_not_something_else(
        self,
        post_control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """Two dead ends that need different words.

        "No channel may be published as" sends the operator to /healthy, which
        would change nothing here: the channel is perfectly healthy and simply
        is not what this advertiser asked for.
        """
        campaign_id = _demanding_campaign(
            factory, cleanup, AudienceRequirements(niches=("cooking",))
        )
        clip_id = _clip_row(
            factory, cleanup, state=ClipState.HUMAN_APPROVED, campaign_id=campaign_id
        )
        _attach_media(factory, clip_id)
        _account_row(factory, cleanup, niches=["fitness"])

        post_control.present_publish_choice(clip_id, to_user_id=OPERATOR)

        assert notifier.last.buttons == ()
        assert "meets this campaign's requirements" in notifier.last.text
        assert "/healthy" not in notifier.last.text

    def test_a_clip_with_no_campaign_offers_every_publishable_channel(
        self,
        post_control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """No brief, no requirement, nothing to fail."""
        clip_id = _clip_row(factory, cleanup, state=ClipState.HUMAN_APPROVED)
        _attach_media(factory, clip_id)
        _account_row(factory, cleanup, niches=["fitness"])
        _account_row(factory, cleanup, niches=None)

        post_control.present_publish_choice(clip_id, to_user_id=OPERATOR)

        assert len(notifier.last.buttons) == 2
        assert "Not offered" not in notifier.last.text

    def test_an_unhealthy_channel_is_not_reported_as_wrong_for_the_brief(
        self,
        post_control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """Two questions, kept apart.

        A channel at UNKNOWN is not publishable at all, whatever the brief says.
        Listing it under "not offered for this campaign" would point the operator
        at a follower count when what it needs is /healthy.
        """
        campaign_id = _demanding_campaign(
            factory, cleanup, AudienceRequirements(niches=("cooking",))
        )
        clip_id = _clip_row(
            factory, cleanup, state=ClipState.HUMAN_APPROVED, campaign_id=campaign_id
        )
        _attach_media(factory, clip_id)
        _account_row(factory, cleanup, health=AccountHealth.UNKNOWN, niches=["cooking"])

        post_control.present_publish_choice(clip_id, to_user_id=OPERATOR)

        assert notifier.last.buttons == ()
        assert "Not offered for this campaign:" not in notifier.last.text
        assert "/healthy" in notifier.last.text


@pytest.mark.usefixtures("wired")
class TestTheMeasurementQueue:
    def test_a_post_nobody_has_opened_sorts_above_one_measured_today(
        self,
        post_control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """The ordering is the value of the list.

        A second observation of an observed post adds a point to a series; the
        first observation of a post adds the series, and nothing can be forecast
        from a post nobody has opened.
        """
        measured = _live_post(factory, cleanup, url="https://tiktok.com/@x/video/aa")
        never = _live_post(factory, cleanup, url="https://tiktok.com/@x/video/bb")
        asked_in = _press_question(
            post_control, notifier, factory, measured, ControlAction.OBSERVE_VIEWS
        )
        post_control.reply(
            chat_id=notifier._chat_id, message_id=asked_in, text="4200", by_user_id=OPERATOR
        )

        queue = [view.post_id for view in post_control.live_posts(limit=50)]

        assert queue.index(never) < queue.index(measured)

    def test_an_unmeasured_post_reports_nothing_rather_than_zero(
        self,
        post_control: ControlPlane,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """Silence is not zero (M7).

        A card printing "0 views" would be CROS asserting a number it does not
        have, and every median computed from it afterwards would be dragged down
        by a row that says a post did badly when nobody has looked.
        """
        post_id = _live_post(factory, cleanup)

        view = post_control.post(post_id)

        assert view.last_views is None
        assert view.observations == 0


# =============================================================================
# The vocabulary, checked against the rows it writes
# =============================================================================


@pytest.mark.usefixtures("wired")
class TestReleasingAFlagFromTheCard:
    """The last decision that could not be made from a phone.

    A campaign parked by a deterministic ethical pattern had four buttons and
    none of them meant "I looked, it is fine": two led back into the same
    patterns, one back to the same text, one abandoned it. The release is a
    question rather than a button because the reason is the substance of the
    decision - see ``cros.core.control.prompts``.
    """

    def test_a_parked_campaign_with_a_finding_is_asked_about_it(
        self,
        clearance_control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        campaign_id = _campaign(factory, cleanup, state=CampaignState.REVIEW_REQUIRED)

        clearance_control.present(campaign_id, to_user_id=OPERATOR)

        spec = prompt_for(ControlAction.CLEAR_ETHICAL_FLAG)
        assert spec is not None
        assert spec.label in {button.label for button in notifier.last.buttons}

    def test_the_release_is_not_the_button_nearest_the_thumb(
        self,
        clearance_control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """Discard ends the campaign, so it stays last - inserting a question
        above it must not have moved it."""
        campaign_id = _campaign(factory, cleanup, state=CampaignState.REVIEW_REQUIRED)

        clearance_control.present(campaign_id, to_user_id=OPERATOR)

        labels = [button.label for button in notifier.last.buttons]
        assert labels[-1] == spec_for(ControlAction.DISCARD).label

    def test_a_campaign_with_nothing_to_release_is_not_asked(
        self,
        wired: None,
        clock: FrozenClock,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """REVIEW_REQUIRED holds campaigns parked for unrelated reasons.

        Offering the release on a campaign parked for an unpriceable payout
        would promise a fix for a problem it has no bearing on, so the card
        asks the gate before it draws anything.
        """
        plane = ControlPlane(
            notifier,
            allowed_user_ids=frozenset({OPERATOR}),
            action_ttl=timedelta(hours=1),
            clock=clock,
            actions=ActionStore(clock=clock),
            transitions=TransitionService(clock=clock),
            kill_switch=PostgresKillSwitch(clock=clock),
            dispatcher=NullDispatcher(),
            ethical_releaser=_StubReleaser(findings=()),
        )
        campaign_id = _campaign(factory, cleanup, state=CampaignState.REVIEW_REQUIRED)

        plane.present(campaign_id, to_user_id=OPERATOR)

        # Read off the row rather than off the label: the clearance and the bare
        # release both say "Approve", so the word cannot say which one was drawn.
        assert ControlAction.CLEAR_ETHICAL_FLAG.value not in _actions_offered(factory, notifier)

    def test_an_unwired_plane_offers_nothing_rather_than_a_button_that_raises(
        self,
        control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        campaign_id = _campaign(factory, cleanup, state=CampaignState.REVIEW_REQUIRED)

        control.present(campaign_id, to_user_id=OPERATOR)

        assert ControlAction.CLEAR_ETHICAL_FLAG.value not in _actions_offered(factory, notifier)

    def test_the_answer_reaches_the_gate_with_the_operator_on_it(
        self,
        clearance_control: ControlPlane,
        releaser: _StubReleaser,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        campaign_id = _campaign(factory, cleanup, state=CampaignState.REVIEW_REQUIRED)
        clearance_control.present(campaign_id, to_user_id=OPERATOR)
        spec = prompt_for(ControlAction.CLEAR_ETHICAL_FLAG)
        assert spec is not None
        offered = {button.label: button.action_id for button in notifier.last.buttons}
        clearance_control.press(offered[spec.label], by_user_id=OPERATOR)
        asked_in = _question_message(factory, campaign_id)

        outcome = clearance_control.reply(
            chat_id=notifier._chat_id,
            message_id=asked_in,
            text="The only mention is the brief forbidding the tag.",
            by_user_id=OPERATOR,
        )

        assert outcome is not None
        assert outcome.applied is True
        assert releaser.cleared == [
            (campaign_id, "The only mention is the brief forbidding the tag.")
        ]

    def test_an_empty_answer_leaves_the_question_standing(
        self,
        clearance_control: ControlPlane,
        releaser: _StubReleaser,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """A blank message is a typo, not a decision - the same asymmetry the
        rest of the reply flow has."""
        campaign_id = _campaign(factory, cleanup, state=CampaignState.REVIEW_REQUIRED)
        clearance_control.present(campaign_id, to_user_id=OPERATOR)
        spec = prompt_for(ControlAction.CLEAR_ETHICAL_FLAG)
        assert spec is not None
        offered = {button.label: button.action_id for button in notifier.last.buttons}
        clearance_control.press(offered[spec.label], by_user_id=OPERATOR)
        asked_in = _question_message(factory, campaign_id)

        outcome = clearance_control.reply(
            chat_id=notifier._chat_id, message_id=asked_in, text="   ", by_user_id=OPERATOR
        )

        assert outcome is not None
        assert outcome.applied is False
        assert outcome.spent is False
        assert releaser.cleared == []


def test_every_action_is_offered_from_the_state_it_declares(
    control: ControlPlane,
    post_control: ControlPlane,
    clearance_control: ControlPlane,
    notifier: FakeNotificationProvider,
    factory: sessionmaker[Session],
    cleanup: list[uuid.UUID],
) -> None:
    """Rendered, stored and consumed - the same expected state throughout.

    The stored ``expected_state`` is what the transition applier is given as
    ``expected_from``. If the token ever recorded something other than what the
    button was drawn against, every one of the staleness guarantees above would
    be checking the wrong thing.

    Remedy-gated actions are set up with a remedy that selects them rather than
    skipped: an action nothing can render is an action nothing checks, and the
    point of walking the whole vocabulary is that none of it goes unwalked.
    """
    for action in ControlAction:
        prompt = prompt_for(action)
        if prompt is not None:
            if prompt.entity_type == CAMPAIGN_ENTITY:
                # The one question asked about a campaign, and the only one
                # offered conditionally: the card asks the gate whether there
                # is a finding to release before it draws the button.
                entity_id = _campaign(factory, cleanup, state=prompt.expected_state)
                clearance_control.present(entity_id, to_user_id=OPERATOR)
            elif prompt.entity_type == CLIP_ENTITY:
                # The four rejections. They are questions rather than
                # transitions, so the clip card mints them alongside its one
                # remaining button - and the same expected state has to reach
                # the row either way.
                entity_id = _clip_row(factory, cleanup, state=prompt.expected_state)
                control.present_clip(entity_id, to_user_id=OPERATOR)
            else:
                entity_id = (
                    _prepared_post(factory, cleanup)
                    if prompt.expected_state == PostState.PENDING
                    else _live_post(factory, cleanup)
                )
                post_control.present_post(entity_id, to_user_id=OPERATOR)
            _assert_offered_once(factory, entity_id, action, prompt.expected_state)
            continue

        spec = spec_for(action)
        if spec.off_card:
            # Legal, and not a decision a card makes. Walked as "must not be
            # minted" rather than skipped, so the flag cannot quietly take an
            # action off the card that belongs on one.
            entity_id = _campaign(factory, cleanup, state=spec.expected_state)
            control.present(entity_id, to_user_id=OPERATOR)
            _assert_never_offered(factory, entity_id, action)
            continue
        if spec.requires_payload:
            # Not offerable from a state, so it is minted by the card that
            # holds the missing fact. Walked here anyway: the point of going
            # through the whole vocabulary is that none of it goes unwalked.
            entity_id = _clip_row(factory, cleanup, state=spec.expected_state)
            _account_row(factory, cleanup)
            post_control.present_publish_choice(entity_id, to_user_id=OPERATOR)
        elif spec.entity_type == CLIP_ENTITY:
            entity_id = _clip_row(factory, cleanup, state=spec.expected_state)
            control.present_clip(entity_id, to_user_id=OPERATOR)
        else:
            entity_id = _campaign(
                factory,
                cleanup,
                state=spec.expected_state,
                remedy=spec.requires_remedy[0] if spec.requires_remedy else None,
            )
            control.present(entity_id, to_user_id=OPERATOR)

        _assert_offered_once(factory, entity_id, action, spec.expected_state)


def _assert_never_offered(
    factory: sessionmaker[Session],
    entity_id: uuid.UUID,
    action: ControlAction,
) -> None:
    session = factory()
    try:
        stored = (
            session.execute(
                select(TelegramAction).where(
                    TelegramAction.entity_id == entity_id,
                    TelegramAction.action == action.value,
                )
            )
            .scalars()
            .all()
        )
        assert stored == [], f"{action} is off the card and was minted anyway"
    finally:
        session.close()


def _assert_offered_once(
    factory: sessionmaker[Session],
    entity_id: uuid.UUID,
    action: ControlAction,
    expected_state: str,
) -> None:
    session = factory()
    try:
        stored = (
            session.execute(
                select(TelegramAction).where(
                    TelegramAction.entity_id == entity_id,
                    TelegramAction.action == action.value,
                )
            )
            .scalars()
            .all()
        )
        assert len(stored) == 1, f"{action} was not offered from {expected_state}"
        assert stored[0].expected_state == expected_state
    finally:
        session.close()


@pytest.mark.usefixtures("wired")
class TestWhatIsWaiting:
    """Counted against a real database, as deltas.

    Deltas rather than absolutes on purpose: ``waiting()`` counts the whole
    deployment, which is the only useful thing for it to count and the wrong
    thing to assert an exact number about in a suite that shares one database.
    What is under test is that a new row lands in the right column.
    """

    def test_a_clip_awaiting_review_is_a_clip_to_watch(
        self, control: ControlPlane, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        before = control.waiting()
        _clip_row(factory, cleanup, state=ClipState.VIDEO_REVIEW_REQUIRED)
        after = control.waiting()

        assert after.clips.count == before.clips.count + 1
        assert after.channels.count == before.channels.count

    def test_an_approved_clip_is_a_channel_to_choose_and_not_a_clip_to_watch(
        self, control: ControlPlane, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """The two are consecutive gates, not the same one. A digest that
        counted an approved clip as still needing watching would send the
        operator back to a decision they have already taken."""
        before = control.waiting()
        _clip_row(factory, cleanup, state=ClipState.HUMAN_APPROVED)
        after = control.waiting()

        assert after.channels.count == before.channels.count + 1
        assert after.clips.count == before.clips.count

    def test_a_prepared_post_is_an_upload_waiting(
        self,
        publishing: InMemoryStorage,
        control: ControlPlane,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        before = control.waiting()
        _prepared_post(factory, cleanup)
        after = control.waiting()

        assert after.uploads.count == before.uploads.count + 1

    def test_a_live_post_nobody_has_measured_is_counted_once(
        self,
        publishing: InMemoryStorage,
        control: ControlPlane,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        before = control.waiting()
        post_id = _live_post(factory, cleanup)
        after = control.waiting()

        assert after.unmeasured.count == before.unmeasured.count + 1

        measurement_tasks.record_observation(
            post_id,
            actor=Actor.human("tests"),
            evidence_source=EvidenceSource.HUMAN_ENTRY,
            views=41,
        )

        assert control.waiting().unmeasured.count == before.unmeasured.count

    def test_an_audience_alone_does_not_make_a_post_measured(
        self,
        publishing: InMemoryStorage,
        control: ControlPlane,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """Publication records who can watch it before anybody counts a view.
        A digest that read that as "measured" would drop the post off the list
        the moment it went up, which is the moment it joins it."""
        before = control.waiting()
        post_id = _live_post(factory, cleanup)
        measurement_tasks.record_observation(
            post_id,
            actor=Actor.human("tests"),
            evidence_source=EvidenceSource.OFFICIAL_API,
            visibility=PostVisibility.PRIVATE,
        )
        after = control.waiting()

        assert after.unmeasured.count == before.unmeasured.count + 1
        assert after.unreachable.count == before.unreachable.count + 1

    def test_the_oldest_is_what_the_clock_is_measured_from(
        self, control: ControlPlane, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        _clip_row(factory, cleanup, state=ClipState.VIDEO_REVIEW_REQUIRED)

        waiting = control.waiting()

        assert waiting.clips.since is not None
        assert waiting.clips.days_waiting(control.now()) is not None


class TestTheCardOffersTwoButtonsAndOnlyTwo:
    """Reported on 2026-09-25: "ca marche pas le bouton approuve or reject, je
    veux seulement ces deux la pas d'autre chose."

    Both halves were real. Approve and Reject existed only at RECOMMENDED -
    three campaigns out of 124 - and a parked campaign got four buttons with
    four other verbs instead. What it must never become is a third path past
    the gates: the pair at REVIEW_REQUIRED is a release back into them and a
    refusal, which is what SPEC 5.4 leaves available and all it leaves.
    """

    @staticmethod
    def _actions_on(
        factory: sessionmaker[Session], notifier: FakeNotificationProvider
    ) -> dict[str, str]:
        """Which action each button on the last card actually names, by label.

        Read off the token rows rather than inferred from the labels, because
        the whole risk in giving two different actions the same word is that the
        card stops saying which one you are pressing.
        """
        session = factory()
        try:
            return {
                button.label: session.get(TelegramAction, button.action_id).action  # type: ignore[union-attr]
                for button in notifier.last.buttons
            }
        finally:
            session.close()

    def test_a_parked_campaign_with_a_finding_offers_one_approve_not_two(
        self,
        clearance_control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """The clearance and the bare release both say "Approve" now, so the
        card would carry the word twice if the clearance did not supersede it."""
        campaign_id = _campaign(factory, cleanup, state=CampaignState.REVIEW_REQUIRED)

        clearance_control.present(campaign_id, to_user_id=OPERATOR)

        assert [button.label for button in notifier.last.buttons] == ["Approve", "Reject"]

    def test_the_approve_on_a_flagged_campaign_is_the_clearance(
        self,
        clearance_control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """Which of the two it is decides whether the button does anything: the
        ethical review is cached on (content_hash, policy_version), so a release
        that names no finding re-runs the gate, meets the identical verdict and
        parks the campaign again. That was the button reported as not working."""
        campaign_id = _campaign(factory, cleanup, state=CampaignState.REVIEW_REQUIRED)

        clearance_control.present(campaign_id, to_user_id=OPERATOR)

        by_label = self._actions_on(factory, notifier)
        assert by_label["Approve"] == ControlAction.CLEAR_ETHICAL_FLAG.value
        assert by_label["Reject"] == ControlAction.DISCARD.value

    def test_a_parked_campaign_with_nothing_to_release_still_offers_the_same_two(
        self,
        wired: None,
        clock: FrozenClock,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """An unpriceable payout has no finding to release, and the operator is
        asked the same question in the same words - the bare release this time,
        which is the right one when there is nothing on file to lift."""
        control = ControlPlane(
            notifier,
            allowed_user_ids=frozenset({OPERATOR}),
            action_ttl=timedelta(hours=1),
            clock=clock,
            actions=ActionStore(clock=clock),
            transitions=TransitionService(clock=clock),
            kill_switch=PostgresKillSwitch(clock=clock),
            dispatcher=NullDispatcher(),
            ethical_releaser=_StubReleaser(findings=()),
        )
        campaign_id = _campaign(factory, cleanup, state=CampaignState.REVIEW_REQUIRED)

        control.present(campaign_id, to_user_id=OPERATOR)

        assert [button.label for button in notifier.last.buttons] == ["Approve", "Reject"]
        assert self._actions_on(factory, notifier)["Approve"] == (ControlAction.RERUN_GATES.value)

    def test_no_card_offers_a_way_past_the_gates(
        self,
        clearance_control: ControlPlane,
        notifier: FakeNotificationProvider,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """The one thing collapsing the vocabulary must not have done.

        "Approve" on a parked campaign is a word about what the operator is
        deciding, not a new transition: every token minted still names an action
        whose target is a gate or an abandonment.
        """
        campaign_id = _campaign(factory, cleanup, state=CampaignState.REVIEW_REQUIRED)

        clearance_control.present(campaign_id, to_user_id=OPERATOR)

        for action in self._actions_on(factory, notifier).values():
            spec = ACTION_SPECS.get(ControlAction(action))
            if spec is None:  # the clearance, which is a question and not a move
                continue
            assert CampaignState.HUMAN_APPROVED not in spec.target_states
            assert CampaignState.MANUAL_JOIN_REQUIRED not in spec.target_states


# =============================================================================
# Approve starts production (operator decision, 2026-11-05)
# =============================================================================


class _StubProduction:
    """Records what the control plane asked production to do, and nothing else."""

    def __init__(self) -> None:
        self.noted: list[tuple[uuid.UUID, str]] = []
        self.started: list[uuid.UUID] = []

    def note_approval(self, campaign_id: uuid.UUID, *, actor: Actor) -> None:
        self.noted.append((campaign_id, actor.render()))

    def start(self, campaign_id: uuid.UUID) -> str:
        self.started.append(campaign_id)
        return "queued for the worker"


@pytest.fixture
def production() -> _StubProduction:
    return _StubProduction()


def _producing_control(
    clock: FrozenClock,
    notifier: FakeNotificationProvider,
    production: _StubProduction,
    releaser: _StubReleaser | None = None,
) -> ControlPlane:
    return ControlPlane(
        notifier,
        allowed_user_ids=frozenset({OPERATOR}),
        action_ttl=timedelta(hours=1),
        clock=clock,
        actions=ActionStore(clock=clock),
        transitions=TransitionService(clock=clock),
        kill_switch=PostgresKillSwitch(clock=clock),
        dispatcher=NullDispatcher(),
        ethical_releaser=releaser or _StubReleaser(findings=()),
        production=production,
    )


class TestApproveStartsProduction:
    def test_approving_a_recommended_campaign_starts_its_production(
        self,
        wired: None,
        clock: FrozenClock,
        notifier: FakeNotificationProvider,
        production: _StubProduction,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """ "si j'approuve une campagne il prend pas l'action et fais le video":
        the approval stopped at MANUAL_JOIN_REQUIRED and nothing made a clip."""
        control = _producing_control(clock, notifier, production)
        campaign_id = _campaign(factory, cleanup)
        control.present(campaign_id, to_user_id=OPERATOR)

        outcome = control.press(
            _button_carrying(factory, notifier, ControlAction.APPROVE), by_user_id=OPERATOR
        )

        assert outcome.to_state == CampaignState.MANUAL_JOIN_REQUIRED
        assert production.started == [campaign_id]

    def test_a_rejection_starts_nothing(
        self,
        wired: None,
        clock: FrozenClock,
        notifier: FakeNotificationProvider,
        production: _StubProduction,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        control = _producing_control(clock, notifier, production)
        campaign_id = _campaign(factory, cleanup)
        control.present(campaign_id, to_user_id=OPERATOR)

        control.press(
            _button_carrying(factory, notifier, ControlAction.REJECT), by_user_id=OPERATOR
        )

        assert production.started == []
        assert production.noted == []

    def test_approve_on_a_parked_card_is_noted_as_the_operators_approval(
        self,
        wired: None,
        clock: FrozenClock,
        notifier: FakeNotificationProvider,
        production: _StubProduction,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        """The gates run again after it, so the approval has to be carried to
        where they finish - or the card comes back asking a second time."""
        control = _producing_control(clock, notifier, production)
        campaign_id = _campaign(factory, cleanup, state=CampaignState.REVIEW_REQUIRED)
        control.present(campaign_id, to_user_id=OPERATOR)

        control.press(
            _button_carrying(factory, notifier, ControlAction.RERUN_GATES), by_user_id=OPERATOR
        )

        assert production.noted == [(campaign_id, f"HUMAN:{OPERATOR}")]
        assert production.started == []

    def test_the_clearance_answer_is_noted_as_the_operators_approval(
        self,
        wired: None,
        clock: FrozenClock,
        notifier: FakeNotificationProvider,
        production: _StubProduction,
        releaser: _StubReleaser,
        factory: sessionmaker[Session],
        cleanup: list[uuid.UUID],
    ) -> None:
        control = _producing_control(clock, notifier, production, releaser)
        campaign_id = _campaign(factory, cleanup, state=CampaignState.REVIEW_REQUIRED)
        control.present(campaign_id, to_user_id=OPERATOR)
        control.press(
            _button_carrying(factory, notifier, ControlAction.CLEAR_ETHICAL_FLAG),
            by_user_id=OPERATOR,
        )

        control.reply(
            chat_id=notifier._chat_id,
            message_id=_question_message(factory, campaign_id),
            text="I read the brief and the rules",
            by_user_id=OPERATOR,
        )

        assert releaser.cleared, "the clearance itself did not run"
        assert production.noted == [(campaign_id, f"HUMAN:{OPERATOR}")]
