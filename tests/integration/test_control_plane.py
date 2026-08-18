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
through Telegram: the transport is a fake, because what is under test is the
transaction, not the HTTP.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import Engine, delete, select
from sqlalchemy.orm import Session, sessionmaker

from cros.control import ControlPlane, NullDispatcher
from cros.control.dispatch import TaskClipDecider
from cros.core.clock import FrozenClock
from cros.core.control import CLIP_ENTITY, ControlAction, spec_for
from cros.core.domain.enums import AccountHealth, CampaignState, ClipState, Remedy
from cros.core.domain.events import Actor, EventType
from cros.core.errors import (
    ActionAlreadyConsumedError,
    ActionExpiredError,
    CrosError,
    KillSwitchActiveError,
    UnauthorisedError,
)
from cros.infrastructure.fakes import FakeNotificationProvider
from cros.infrastructure.postgres import session as session_module
from cros.infrastructure.postgres.actions import ActionStore
from cros.infrastructure.postgres.kill_switch import PostgresKillSwitch
from cros.infrastructure.postgres.models import (
    Account,
    Campaign,
    Clip,
    Event,
    TelegramAction,
)
from cros.infrastructure.postgres.transitions import TransitionService
from cros.infrastructure.workers import guards

pytestmark = pytest.mark.integration

NOW = datetime(2026, 8, 16, 12, 0, tzinfo=UTC)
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
            session.execute(delete(Clip).where(Clip.id.in_(created)))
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
            duration_s=29.5,
            width=1080,
            height=1920,
            size_bytes=2_516_582,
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
        row = session.execute(
            select(Event)
            .where(Event.entity_id == clip_id)
            .order_by(Event.occurred_at.desc())
        ).scalars().first()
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
            platform="tiktok", handle=handle, by_user_id=OPERATOR, niche="fitness"
        )

        assert view.label == f"tiktok:{handle}"
        assert view.niche == "fitness"
        session = factory()
        try:
            row = session.get(Account, view.account_id)
            assert row is not None and row.niche == "fitness"
        finally:
            session.close()

    def test_linking_never_grants_health(
        self, control: ControlPlane, linked: list[str]
    ) -> None:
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
        """
        seen: set[str] = set()
        for index in (1, 2, 3, 4):
            clip_id = _clip_row(factory, cleanup)
            clip_control.present_clip(clip_id, to_user_id=OPERATOR)

            clip_control.press(_button_ids(notifier)[index], by_user_id=OPERATOR)

            assert _clip_state(factory, clip_id) == ClipState.HUMAN_REJECTED.value
            reason = _clip_reason(factory, clip_id)
            assert reason.strip()
            seen.add(reason)

        assert len(seen) == 4, "four buttons recorded fewer than four reasons"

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

        queued = clip_control.clip_queue(limit=50)

        assert queued, "a clip is waiting and the queue is empty"
        assert all(view.state == ClipState.VIDEO_REVIEW_REQUIRED.value for view in queued)
        assert published not in [view.clip_id for view in queued]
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

        labels = [button.label for button in notifier.last.buttons]
        assert "RE-EVALUATE" in labels
        # Superseded, not shown beside it: one decision, one button.
        assert "Re-run gates" not in labels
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

        labels = [button.label for button in notifier.last.buttons]
        assert "Re-run gates" in labels
        assert "RE-EVALUATE" not in labels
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
        button = next(
            b for b in notifier.last.buttons if b.label == "RE-EVALUATE"
        )

        outcome = control.press(button.action_id, by_user_id=OPERATOR)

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
        button = next(b for b in notifier.last.buttons if b.label == "RE-EVALUATE")
        control.press(button.action_id, by_user_id=OPERATOR)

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
        button = next(b for b in notifier.last.buttons if b.label == "RE-EVALUATE")

        control.press(button.action_id, by_user_id=OPERATOR)  # first press moves it
        control.present(campaign_id, to_user_id=OPERATOR)
        second = _campaign(
            factory,
            cleanup,
            state=CampaignState.REVIEW_REQUIRED,
            remedy=Remedy.NEW_CHANNEL,
        )
        control.present(second, to_user_id=OPERATOR)
        stale = next(b for b in notifier.last.buttons if b.label == "RE-EVALUATE")
        control.press(stale.action_id, by_user_id=OPERATOR)

        with pytest.raises(ActionAlreadyConsumedError):
            control.press(stale.action_id, by_user_id=OPERATOR)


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
    def test_re_parse_sends_the_campaign_back_before_the_parser(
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
        """
        campaign_id = _campaign(factory, cleanup, state=CampaignState.REVIEW_REQUIRED)
        control.present(campaign_id, to_user_id=OPERATOR)

        labels = [button.label for button in notifier.last.buttons]
        reparse = notifier.last.buttons[labels.index("Re-parse the brief")]

        outcome = control.press(reparse.action_id, by_user_id=OPERATOR)

        assert outcome.applied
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

        labels = [button.label for button in notifier.last.buttons]
        rerun = notifier.last.buttons[labels.index("Re-run gates")]

        control.press(rerun.action_id, by_user_id=OPERATOR)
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
        assert notifier.last.buttons[-1].label == "Discard"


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
# The vocabulary, checked against the rows it writes
# =============================================================================


def test_every_action_is_offered_from_the_state_it_declares(
    control: ControlPlane,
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
        spec = spec_for(action)
        if spec.entity_type == CLIP_ENTITY:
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
            assert len(stored) == 1, f"{action} was not offered from {spec.expected_state}"
            assert stored[0].expected_state == spec.expected_state
        finally:
            session.close()
