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

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from cros.control.dispatch import Dispatcher, NullDispatcher
from cros.control.render import applied_line, campaign_card, refusal_line
from cros.control.views import CampaignView, StatusView
from cros.core.clock import Clock, SystemClock, ensure_utc
from cros.core.control import ActionSpec, ControlAction, actions_for, spec_for
from cros.core.domain.enums import CampaignState, Remedy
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
from cros.core.services.kill_switch import KillSwitchState
from cros.infrastructure.postgres.actions import ActionStore, ConsumedAction, action_store
from cros.infrastructure.postgres.audit import AuditLog, audit_log
from cros.infrastructure.postgres.campaign_rules import campaign_rules_store
from cros.infrastructure.postgres.kill_switch import PostgresKillSwitch
from cros.infrastructure.postgres.models import Campaign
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
    campaign_id: uuid.UUID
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
                campaign_id=consumed.entity_id,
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
            campaign_id=consumed.entity_id,
            applied=True,
            from_state=from_state,
            to_state=final_state,
            message=applied_line(spec, view, from_state, final_state),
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
                campaign_id=str(outcome.campaign_id),
                error=str(exc),
            )

    def _dispatch(self, outcome: PressOutcome) -> None:
        """Ask for the pipeline to carry on from wherever the action left it.

        Only for the states something downstream handles. Approving a campaign
        parks it at ``MANUAL_JOIN_REQUIRED`` waiting for a person to go and
        join it, and nothing should be queued for that - the next step is the
        operator's, not the system's.
        """
        if outcome.to_state not in (CampaignState.DEDUPED, CampaignState.ETHICAL_REVIEW):
            return
        try:
            note = self._dispatcher.advance(outcome.campaign_id)
        except Exception as exc:
            logger.error(
                "control.dispatch_failed",
                campaign_id=str(outcome.campaign_id),
                error=str(exc),
            )
            return
        logger.info("control.dispatched", campaign_id=str(outcome.campaign_id), note=note)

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
