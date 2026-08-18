"""The operator's way in (SPEC 4, SPEC 31, SPEC 49).

Everything a human may do to CROS goes through this class. Telegram is one
transport in front of it; the CLI is another. Neither of them decides anything,
which is the point: a transport that could decide would be a second place where
the rules live.

The order of a press is the whole design, and each step is where it is for a
reason:

1. **Authorise.** An unlisted user id is refused and audited before anything is
   read. An empty allowlist authorises nobody (SPEC 49) - an unconfigured
   control plane is closed, not open.
2. **Check the kill switch**, but only for actions that move a campaign
   *forward*. See :meth:`_ensure_allowed`.
3. **Consume the token.** One atomic claim. A double press loses here.
4. **Transition**, passing the state the button was rendered against as
   ``expected_from``. A campaign that moved on refuses the press and the
   refusal is recorded rather than raised past the commit - the token is spent
   either way, because a stale button must not become pressable again by
   failing.
5. **Commit**, then talk to the network. Stripping the old keyboard and
   dispatching the pipeline both happen after the transaction, so no HTTP call
   is ever made with a row lock held.

Nothing here approves anything on its own, and there is no path from
``REVIEW_REQUIRED`` to an approval: the vocabulary in ``cros.core.control``
offers no such action and the state machine would refuse it if it did.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from cros.control.dispatch import (
    ClipDecider,
    Dispatcher,
    NullDispatcher,
    RefusingClipDecider,
)
from cros.control.render import (
    applied_line,
    campaign_card,
    clip_card,
    refusal_line,
)
from cros.control.views import AccountView, CampaignView, ClipView, StatusView
from cros.core.clock import Clock, SystemClock, ensure_utc
from cros.core.control import (
    CAMPAIGN_ENTITY,
    CLIP_ENTITY,
    ActionSpec,
    ControlAction,
    actions_for,
    spec_for,
)
from cros.core.domain.enums import AccountHealth, CampaignState, ClipState, Remedy
from cros.core.domain.events import Actor, EntityType, EventType
from cros.core.errors import (
    ActionStateMismatchError,
    CrosError,
    StateMachineError,
    UnauthorisedError,
)
from cros.core.logging import get_logger
from cros.core.ports.notification import (
    ActionButton,
    DeliveredMessage,
    NotificationProvider,
    OutboundMessage,
)
from cros.core.ports.storage import StorageProvider
from cros.core.services.kill_switch import KillSwitchState
from cros.infrastructure.postgres.accounts import TESTABLE_FIELDS, account_store
from cros.infrastructure.postgres.actions import ActionStore, ConsumedAction, action_store
from cros.infrastructure.postgres.audit import AuditLog, audit_log
from cros.infrastructure.postgres.campaign_rules import campaign_rules_store
from cros.infrastructure.postgres.clips import clip_store
from cros.infrastructure.postgres.kill_switch import PostgresKillSwitch
from cros.infrastructure.postgres.models import Account, Campaign, Clip, Template
from cros.infrastructure.postgres.scores import score_store
from cros.infrastructure.postgres.session import session_scope
from cros.infrastructure.postgres.transitions import TransitionService, transition_service
from cros.infrastructure.workers.guards import ensure_operations_allowed

logger = get_logger(__name__)

#: States in which a campaign is waiting for a person, in the order an operator
#: should work through them: decide first, then act on what you decided, then
#: unblock what is stuck.
AWAITING_HUMAN: tuple[str, ...] = (
    CampaignState.RECOMMENDED,
    CampaignState.MANUAL_JOIN_REQUIRED,
    CampaignState.REVIEW_REQUIRED,
)


@dataclass(frozen=True, slots=True)
class PressOutcome:
    """What a pressed button did.

    ``applied`` false is not an error path in the exceptional sense: a stale
    button is an ordinary event in a system where the same card can sit in
    scrollback for a day. The token is spent, the refusal is audited, and the
    operator gets a sentence explaining what happened.
    """

    action: ControlAction
    #: What was pressed. ``entity_type`` rather than a second field per kind:
    #: campaigns and clips are both decided through this, and a field named
    #: after one of two callers is a field that lies half the time.
    entity_type: str
    entity_id: uuid.UUID
    applied: bool
    from_state: str
    to_state: str | None
    message: str
    #: Where the original card was rendered, when known - so the caller can
    #: strip its keyboard.
    delivered: DeliveredMessage | None = None


class ControlPlane:
    """The operator's commands, over campaigns and over the system itself."""

    def __init__(
        self,
        notifier: NotificationProvider,
        *,
        allowed_user_ids: frozenset[int],
        action_ttl: timedelta = timedelta(hours=1),
        clock: Clock | None = None,
        actions: ActionStore | None = None,
        transitions: TransitionService | None = None,
        kill_switch: PostgresKillSwitch | None = None,
        dispatcher: Dispatcher | None = None,
        clip_decider: ClipDecider | None = None,
        storage: StorageProvider | None = None,
        audit: AuditLog | None = None,
    ) -> None:
        self._notifier = notifier
        self._allowed = allowed_user_ids
        self._ttl = action_ttl
        self._clock = clock or SystemClock()
        self._actions = actions or action_store
        self._transitions = transitions or transition_service
        self._kill_switch = kill_switch or PostgresKillSwitch(clock=self._clock)
        self._dispatcher = dispatcher or NullDispatcher()
        self._clips = clip_decider or RefusingClipDecider()
        #: Optional, and its absence is a normal configuration rather than a
        #: fault: without it a clip card carries no video and says so.
        self._storage = storage
        self._audit = audit or audit_log

    # =========================================================================
    # Authorisation
    # =========================================================================

    def authorise(self, user_id: int) -> None:
        """Refuse anyone not on the allowlist, and record the attempt.

        Enforced here rather than only in the transport. A second transport
        added later - a CLI, a web hook, a test harness - inherits the check by
        construction instead of by remembering to write it.
        """
        if user_id in self._allowed:
            return

        with session_scope() as session:
            self._audit.record(
                session,
                event_type=EventType.UNAUTHORISED_ACCESS_ATTEMPT,
                entity_type=EntityType.SYSTEM,
                entity_id=None,
                actor=Actor.human(str(user_id)),
                reason=f"Telegram user {user_id} is not on the allowlist.",
                input_={"user_id": user_id},
                decision={"authorised": False},
            )
        logger.warning("control.unauthorised", user_id=user_id)
        raise UnauthorisedError(
            "Not authorised to use this control plane",
            user_id=str(user_id),
        )

    # =========================================================================
    # Reads
    # =========================================================================

    def now(self) -> datetime:
        """The clock the control plane renders against.

        Exposed so a transport formats a card against the same instant the
        service would, rather than reaching for ``datetime.now()`` and putting
        an untestable clock in the one place a test would want to freeze.
        """
        return self._clock.now()

    def queue(self, *, limit: int = 10) -> list[CampaignView]:
        """Everything waiting on a human, newest scores attached.

        Not ranked here. ``render.queue_summary`` orders it through
        ``cros.core.economics.rank_key``, so the ordering lives in the domain
        and one notion of "best" serves the CLI and the control plane alike.
        """
        with session_scope() as session:
            rows = (
                session.execute(
                    select(Campaign)
                    .where(Campaign.state.in_(AWAITING_HUMAN))
                    .order_by(Campaign.state_changed_at.desc().nullslast())
                    .limit(limit)
                )
                .scalars()
                .all()
            )
            return [self._view(session, row) for row in rows]

    def campaign(self, campaign_id: uuid.UUID) -> CampaignView:
        with session_scope() as session:
            row = session.get(Campaign, campaign_id)
            if row is None:
                raise CrosError(
                    "campaign not found", entity_type="campaign", entity_id=str(campaign_id)
                )
            return self._view(session, row)

    def status(self) -> StatusView:
        with session_scope() as session:
            counts = {
                str(state): int(count)
                for state, count in session.execute(
                    select(Campaign.state, func.count()).group_by(Campaign.state)
                ).all()
            }
        return StatusView(
            kill_switch=self._kill_switch.state(),
            counts=counts,
            awaiting_human={state: counts[state] for state in AWAITING_HUMAN if counts.get(state)},
            generated_at=self._clock.now(),
        )

    def clip_queue(self, *, limit: int = 10) -> list[ClipView]:
        """Clips waiting to be watched, oldest first.

        Oldest first, unlike the campaign queue, which ranks by what is worth
        doing. Nothing ranks clips: they are all equally finished, and a clip
        that has been waiting since Tuesday is the one to look at.
        """
        with session_scope() as session:
            rows = clip_store.in_state(
                session, ClipState.VIDEO_REVIEW_REQUIRED, limit=limit
            )
            return [self._clip_view(session, row) for row in rows]

    def clip(self, clip_id: uuid.UUID) -> ClipView:
        with session_scope() as session:
            return self._clip_view(session, clip_store.get(session, clip_id))

    # =========================================================================
    # Inventory
    #
    # Linking a channel is not a decision about a campaign, so it is not the
    # button vocabulary's business (SPEC 4): nothing here moves any entity
    # through any state machine. It is here because the RE-EVALUATE card asks
    # the operator to go and make a channel, and until now the only way to
    # answer that was to walk to a terminal.
    # =========================================================================

    def accounts(self) -> list[AccountView]:
        with session_scope() as session:
            return [self._account_view(row) for row in account_store.all(session)]

    def link_account(
        self, *, platform: str, handle: str, by_user_id: int, **fields: Any
    ) -> AccountView:
        """Link one channel at ``UNKNOWN`` health.

        Never at ``HEALTHY``, whatever is passed: asserting that a channel is
        fit to publish is a separate act with its own recorded reason, and a
        path that could do both in one message would be a path where the
        reason is whatever was convenient to type.
        """
        self.authorise(by_user_id)
        with session_scope() as session:
            row = account_store.add(
                session,
                platform=platform,
                handle=handle,
                actor=Actor.human(str(by_user_id)),
                health=AccountHealth.UNKNOWN,
                **fields,
            )
            return self._account_view(row)

    def assert_health(
        self, account_id: uuid.UUID, *, reason: str, by_user_id: int
    ) -> AccountView:
        """Declare a channel fit to publish. The reason is not optional.

        ``UNKNOWN`` blocks allocation (SPEC 49), so this is the act that makes a
        channel able to satisfy a campaign, and it is a claim about the world
        that CROS cannot check. The reason is the only record of who claimed it
        and why - the same bargain ``/kill`` strikes.
        """
        self.authorise(by_user_id)
        if not reason.strip():
            raise CrosError(
                "a health assertion needs a reason; nothing else records who "
                "claimed this channel was fit to publish",
                entity_type="account",
                entity_id=str(account_id),
            )
        with session_scope() as session:
            row = account_store.set_health(
                session,
                account_id,
                health=AccountHealth.HEALTHY,
                reason=reason,
                actor=Actor.human(str(by_user_id)),
            )
            return self._account_view(row)

    # =========================================================================
    # Presenting a decision
    # =========================================================================

    def present(self, campaign_id: uuid.UUID, *, to_user_id: int | None = None) -> DeliveredMessage:
        """Send one campaign with the buttons its current state allows.

        The tokens are minted and committed *before* the message is sent, and
        the message id is written back afterwards. The other order would send a
        keyboard whose buttons point at rows that a failed commit never
        created - a card that looks live and refuses every press.
        """
        view = self.campaign(campaign_id)
        # The remedy narrows the vocabulary; it never widens it. Every spec it
        # can select was already legal from ``view.state``, so a wrong remedy
        # on a row costs an oddly worded button and nothing more.
        specs = actions_for("campaign", view.state, remedy=view.remedy)

        with session_scope() as session:
            buttons = tuple(
                self._actions.issue(
                    session,
                    spec=spec,
                    entity_id=campaign_id,
                    issued_to_user_id=to_user_id,
                    ttl=self._ttl,
                )
                for spec in specs
            )

        message = OutboundMessage(
            text=campaign_card(view, self._clock.now()),
            buttons=buttons,
        )
        delivered = self._notifier.send(message)

        if buttons:
            with session_scope() as session:
                for button in buttons:
                    self._actions.attach_message(session, button.action_id, delivered)
        return delivered

    def present_clip(
        self, clip_id: uuid.UUID, *, to_user_id: int | None = None
    ) -> DeliveredMessage:
        """Send one clip, with the video where the video can be sent.

        Same order as :meth:`present`, for the same reason: tokens are minted
        and committed before the message goes out, so a keyboard never points
        at rows a failed commit did not create.

        The video travels as a short-lived presigned URL (SPEC 39) - Telegram
        fetches it from its own servers, so the bucket stays private and no
        object is ever made public to suit the transport. Where no such URL can
        be produced, the card goes without it and says so; a card that silently
        dropped the video would be asking somebody to approve a video they were
        never shown.
        """
        view = self.clip(clip_id)
        specs = actions_for("clip", view.state)

        with session_scope() as session:
            buttons = tuple(
                self._actions.issue(
                    session,
                    spec=spec,
                    entity_id=clip_id,
                    issued_to_user_id=to_user_id,
                    ttl=self._ttl,
                )
                for spec in specs
            )

        text = clip_card(view)
        media = self._video_url(clip_id) if view.has_video else None
        delivered = self._notifier.send(
            OutboundMessage(
                text=text,
                buttons=buttons,
                media_key=media,
                media_caption=text if media else None,
            )
        )

        if buttons:
            with session_scope() as session:
                for button in buttons:
                    self._actions.attach_message(session, button.action_id, delivered)
        return delivered

    def send(self, text: str, buttons: Sequence[ActionButton] = ()) -> DeliveredMessage:
        """Deliver plain text - a queue summary, a status card, a refusal."""
        return self._notifier.send(OutboundMessage(text=text, buttons=tuple(buttons)))

    # =========================================================================
    # Acting on a decision
    # =========================================================================

    def press(self, action_id: uuid.UUID, *, by_user_id: int) -> PressOutcome:
        """Consume one token and apply what it authorised."""
        self.authorise(by_user_id)

        with session_scope() as session:
            consumed = self._actions.consume(session, action_id=action_id, by_user_id=by_user_id)
            spec = self._spec_of(consumed)
            self._ensure_allowed(spec)
            outcome = self._apply(session, consumed, spec, by_user_id=by_user_id)

        # Outside the transaction: both of these are network calls.
        self._strip_keyboard(outcome)
        if outcome.applied:
            self._dispatch(outcome)
        return outcome

    def _spec_of(self, consumed: ConsumedAction) -> ActionSpec:
        """The action the token names, checked against the token it came from.

        A row written by a different build could name an action whose expected
        state has since changed. Refusing is the only safe answer: the operator
        pressed a button that meant something this process no longer means.
        """
        spec = spec_for(consumed.action)
        if (
            spec.entity_type != consumed.entity_type
            or spec.expected_state != consumed.expected_state
        ):
            raise CrosError(
                "Stored action no longer matches this build's vocabulary",
                action=consumed.action.value,
                stored_entity_type=consumed.entity_type,
                stored_expected_state=consumed.expected_state,
                current_expected_state=spec.expected_state,
            )
        return spec

    def _ensure_allowed(self, spec: ActionSpec) -> None:
        """The kill switch stops advancement, not withdrawal.

        An action that moves a campaign toward publication is critical work and
        is refused while the switch is on - approving one, or releasing one back
        into the gates, would be exactly the advancement the operator halted.

        An action that ends a campaign is not. Rejecting or discarding reduces
        what the system will do, and an operator who has just thrown the switch
        is the one person who should still be able to clear a queue. Blocking
        that would make the switch harder to use in the emergency it exists
        for, while preventing nothing.
        """
        if spec.terminal:
            return
        if spec.entity_type == CLIP_ENTITY:
            # Guarded, but not here. ``approve_clip_guarded`` owns the check for
            # clips and records it under its own name; doing it twice would put
            # two blocks in the audit log for one press, the first of them
            # filed under a campaign operation this was not.
            return
        ensure_operations_allowed("advance_campaign_gate")

    def _apply(
        self,
        session: Session,
        consumed: ConsumedAction,
        spec: ActionSpec,
        *,
        by_user_id: int,
    ) -> PressOutcome:
        actor = Actor.human(str(by_user_id))
        if spec.entity_type == CLIP_ENTITY:
            return self._apply_clip(session, consumed, spec, actor=actor)

        view = self._view(session, self._campaign_row(session, consumed.entity_id))

        try:
            from_state = self._transitions.transition(
                session,
                entity_type=spec.entity_type,
                entity_id=consumed.entity_id,
                to_state=spec.target_state,
                expected_from=spec.expected_state,
                actor=actor,
                reason=spec.reason,
                event_type=spec.event_type,
                output={"action": spec.action.value, "user_id": by_user_id},
            )
        except (ActionStateMismatchError, StateMachineError) as exc:
            # Committed, not rolled back. The transition applier has already
            # written the refusal event, and the token stays consumed: a button
            # that arrived too late is spent, not re-armed. Rolling back here
            # would restore it and let the same stale press be retried for ever.
            logger.info(
                "control.press_refused",
                action=spec.action.value,
                campaign_id=str(consumed.entity_id),
                code=exc.code,
            )
            return PressOutcome(
                action=spec.action,
                entity_type=spec.entity_type,
                entity_id=consumed.entity_id,
                applied=False,
                from_state=view.state,
                to_state=None,
                message=refusal_line(exc),
                delivered=consumed.delivered,
            )

        final_state = spec.target_state
        if spec.follow_up is not None:
            self._transitions.transition(
                session,
                entity_type=spec.entity_type,
                entity_id=consumed.entity_id,
                to_state=spec.follow_up.target_state,
                expected_from=spec.target_state,
                actor=Actor.system("control_plane"),
                reason=spec.follow_up.reason,
                event_type=spec.follow_up.event_type,
            )
            final_state = spec.follow_up.target_state

        voided = self._actions.void_siblings(session, consumed)
        self._actions.record_consumption(
            session,
            consumed,
            outcome={
                "from_state": from_state,
                "to_state": final_state,
                "siblings_voided": voided,
            },
        )

        return PressOutcome(
            action=spec.action,
            entity_type=spec.entity_type,
            entity_id=consumed.entity_id,
            applied=True,
            from_state=from_state,
            to_state=final_state,
            message=applied_line(spec, view.title, from_state, final_state),
            delivered=consumed.delivered,
        )

    def _apply_clip(
        self,
        session: Session,
        consumed: ConsumedAction,
        spec: ActionSpec,
        *,
        actor: Actor,
    ) -> PressOutcome:
        """Hand the decision to the code that owns it.

        Not a transition written out here. ``clip_tasks`` already carries the
        state check, the audit event, the refusal of an empty rejection reason
        and the kill-switch asymmetry; a second copy of that in the control
        plane would be a second thing to keep in step with SPEC 25.

        The consequence worth knowing: the decision commits in the decider's own
        transaction, so the token bookkeeping below is a separate commit. A
        crash between them leaves a decided clip whose button was never marked
        spent - which the ``expected_from`` on that button turns into a refusal
        the next time it is pressed, not a second decision.
        """
        view = self._clip_view(session, clip_store.get(session, consumed.entity_id))

        if view.state != spec.expected_state:
            # Checked here rather than left to the decider. ``clip_tasks``
            # refuses a clip in the wrong state with a plain ``CrosError``,
            # which is right for a CLI and wrong for a button: a card sitting
            # in scrollback is pressed after the clip moved on all the time,
            # and that is an ordinary event owed a sentence, not an exception.
            return self._refused_clip(
                consumed,
                spec,
                ActionStateMismatchError(
                    "clip is no longer in the state the button was drawn for",
                    entity_type=CLIP_ENTITY,
                    entity_id=str(consumed.entity_id),
                    expected=spec.expected_state,
                    actual=view.state,
                ),
                from_state=view.state,
            )

        try:
            if spec.target_state == ClipState.HUMAN_APPROVED:
                self._clips.approve(consumed.entity_id, actor=actor)
            else:
                self._clips.reject(consumed.entity_id, reason=spec.reason, actor=actor)
        except (ActionStateMismatchError, StateMachineError) as exc:
            return self._refused_clip(consumed, spec, exc, from_state=view.state)

        voided = self._actions.void_siblings(session, consumed)
        self._actions.record_consumption(
            session,
            consumed,
            outcome={
                "from_state": view.state,
                "to_state": spec.target_state,
                "siblings_voided": voided,
            },
        )

        return PressOutcome(
            action=spec.action,
            entity_type=spec.entity_type,
            entity_id=consumed.entity_id,
            applied=True,
            from_state=view.state,
            to_state=spec.target_state,
            message=applied_line(
                spec, f"clip {view.clip_id}", view.state, spec.target_state
            ),
            delivered=consumed.delivered,
        )

    def _refused_clip(
        self,
        consumed: ConsumedAction,
        spec: ActionSpec,
        error: CrosError,
        *,
        from_state: str,
    ) -> PressOutcome:
        """A clip press that changed nothing, explained.

        The token stays consumed, exactly as on the campaign path: a button
        that arrived too late is spent, not re-armed, or the same stale press
        could be retried for ever.
        """
        logger.info(
            "control.press_refused",
            action=spec.action.value,
            clip_id=str(consumed.entity_id),
            code=error.code,
        )
        return PressOutcome(
            action=spec.action,
            entity_type=spec.entity_type,
            entity_id=consumed.entity_id,
            applied=False,
            from_state=from_state,
            to_state=None,
            message=refusal_line(error),
            delivered=consumed.delivered,
        )

    def _strip_keyboard(self, outcome: PressOutcome) -> None:
        """Replace the card with its own text and no buttons.

        Best effort. The token is already spent, so a failure here costs a
        cosmetic redraw and nothing else - and an exception raised now would
        report a successful approval as a failure.
        """
        if outcome.delivered is None:
            return
        try:
            self._notifier.edit(
                outcome.delivered,
                OutboundMessage(text=outcome.message, buttons=()),
            )
        except Exception as exc:
            logger.warning(
                "control.strip_keyboard_failed",
                entity_type=outcome.entity_type,
                entity_id=str(outcome.entity_id),
                error=str(exc),
            )

    def _dispatch(self, outcome: PressOutcome) -> None:
        """Ask for the pipeline to carry on from wherever the action left it.

        Only for the states something downstream handles. Approving a campaign
        parks it at ``MANUAL_JOIN_REQUIRED`` waiting for a person to go and
        join it, and nothing should be queued for that - the next step is the
        operator's, not the system's.
        """
        if outcome.entity_type != CAMPAIGN_ENTITY:
            # Nothing follows a decided clip. Approving one hands it to M6,
            # which does not exist; queueing a walk for it would be queueing
            # work for a publisher nobody has written.
            return
        if outcome.to_state not in (CampaignState.DEDUPED, CampaignState.ETHICAL_REVIEW):
            return
        try:
            note = self._dispatcher.advance(outcome.entity_id)
        except Exception as exc:
            logger.error(
                "control.dispatch_failed",
                campaign_id=str(outcome.entity_id),
                error=str(exc),
            )
            return
        logger.info("control.dispatched", campaign_id=str(outcome.entity_id), note=note)

    # =========================================================================
    # The switch
    # =========================================================================

    def kill(self, *, reason: str, by_user_id: int) -> KillSwitchState:
        """Stop all critical work. Never automatic, never on a timer."""
        self.authorise(by_user_id)
        state = self._kill_switch.activate(reason=reason, actor=f"telegram:{by_user_id}")
        logger.warning("control.kill_switch_activated", user_id=by_user_id, reason=reason)
        return state

    def resume(self, *, reason: str, by_user_id: int) -> KillSwitchState:
        """Release the switch. An explicit human act, and only ever that."""
        self.authorise(by_user_id)
        state = self._kill_switch.deactivate(reason=reason, actor=f"telegram:{by_user_id}")
        logger.warning("control.kill_switch_deactivated", user_id=by_user_id, reason=reason)
        return state

    def kill_switch_state(self) -> KillSwitchState:
        return self._kill_switch.state()

    # =========================================================================
    # Helpers
    # =========================================================================

    def _clip_view(self, session: Session, row: Clip) -> ClipView:
        """Flatten a clip row into the value the renderer works from.

        The template name is looked up rather than stored on the clip, and a
        template that has since been deleted shows nothing instead of failing:
        a card is not the place to discover a foreign key problem.
        """
        template = None
        if row.template_id is not None:
            found = session.get(Template, row.template_id)
            if found is not None:
                template = f"{found.name} v{found.version}"

        campaign_title = None
        if row.campaign_id is not None:
            campaign = session.get(Campaign, row.campaign_id)
            if campaign is not None:
                campaign_title = campaign.title

        return ClipView(
            clip_id=row.id,
            state=row.state,
            content_type=row.content_type,
            template=template,
            duration_s=row.duration_s,
            width=row.width,
            height=row.height,
            size_bytes=row.size_bytes,
            campaign_title=campaign_title,
            state_reason=row.state_reason,
            has_video=self._video_url(row.id, storage_key=row.storage_key) is not None,
        )

    def _video_url(self, clip_id: uuid.UUID, *, storage_key: str | None = None) -> str | None:
        """A short-lived URL for the clip's file, or ``None``.

        ``None`` for three ordinary reasons - no storage provider is wired, the
        clip has no file yet, or the provider could not sign one - and the card
        treats all three the same way, because the operator's situation is the
        same in all three: there is no video to watch here.
        """
        if self._storage is None:
            return None
        if storage_key is None:
            with session_scope() as session:
                row = session.get(Clip, clip_id)
                storage_key = None if row is None else row.storage_key
        if storage_key is None:
            return None
        try:
            return self._storage.presigned_url(storage_key)
        except Exception as exc:
            logger.warning(
                "control.presign_failed", clip_id=str(clip_id), error=str(exc)
            )
            return None

    def _account_view(self, row: Account) -> AccountView:
        """Flatten an account row, naming what eligibility still cannot test.

        The same list ``cli.accounts --check`` prints, from the same constant,
        so the card and the terminal never disagree about what is missing.
        """
        unestablished = tuple(
            label for label, field in TESTABLE_FIELDS if getattr(row, field) is None
        )
        health = AccountHealth(row.health)
        return AccountView(
            account_id=row.id,
            platform=row.platform,
            handle=row.handle,
            health=row.health,
            allocatable=health.allows_allocation,
            unestablished=unestablished,
            followers=row.followers,
            niche=row.niche,
        )

    @staticmethod
    def _campaign_row(session: Session, campaign_id: uuid.UUID) -> Campaign:
        row = session.get(Campaign, campaign_id)
        if row is None:
            raise CrosError(
                "campaign not found", entity_type="campaign", entity_id=str(campaign_id)
            )
        return row

    @staticmethod
    def _view(session: Session, row: Campaign) -> CampaignView:
        """Flatten a row into the value the renderer works from.

        The score is rehydrated into the domain object rather than read column
        by column, so the card and the CLI describe a campaign with the same
        code.
        """
        score_row = score_store.current(session, row.id)
        return CampaignView(
            campaign_id=row.id,
            title=row.title,
            state=row.state,
            advertiser=row.advertiser,
            url=row.url,
            state_reason=row.state_reason,
            score=None if score_row is None else score_store.score_of(score_row),
            ends_at=row.ends_at or _spec_deadline(session, row.id),
            remedy=None if row.review_remedy is None else Remedy(row.review_remedy),
        )


def _spec_deadline(session: Session, campaign_id: uuid.UUID) -> datetime | None:
    """The campaign row's end date is authoritative; this is the fallback.

    ``PublicationRules.ends_at`` is a free-text string as the parser found it,
    so it is parsed leniently and dropped when it does not yield an *aware*
    date. A deadline CROS cannot read is rendered as "no end date was parsed",
    which is the truth; guessing one would put a countdown on a screen that
    nothing supports.

    A date with no offset is dropped for the same reason it is refused
    everywhere else in CROS: "closes on the 1st" is up to 26 hours wide, and a
    countdown built on it would be confidently wrong rather than absent.
    """
    row = campaign_rules_store.current(session, campaign_id)
    if row is None:
        return None
    raw = campaign_rules_store.spec_of(row).publication.ends_at
    if not raw:
        return None
    try:
        return ensure_utc(datetime.fromisoformat(raw))
    except (ValueError, CrosError):
        return None
