"""One-shot, replay-proof control-plane tokens (SPEC 4, SPEC 15).

Telegram callback data is unsigned, replayable and 64 bytes long. Anything
meaningful put in it is both forgeable and truncated, so CROS puts nothing in
it: a button carries an opaque ``action_id`` and nothing else. This module owns
the row that id points at.

The row holds what the button meant *when it was rendered*: which entity, which
action, and which state the entity was in. Three failure modes are answered by
one mechanism:

===================  =========================================================
Double-click         Consumption is a single ``UPDATE ... WHERE consumed_at IS
                     NULL`` that returns the row it changed. Two presses race;
                     the database picks one; the loser sees zero rows.
Replay               Same. A callback replayed an hour later finds the row
                     already consumed - there is no second use of a token.
Stale scrollback     ``expected_state`` is written here and handed to the
                     transition applier as ``expected_from``. A button scrolled
                     back to and pressed after the campaign moved on is refused
                     against the state it was rendered for.
===================  =========================================================

Expiry is checked in the same statement rather than afterwards, so a token
cannot be consumed in the window between reading its expiry and claiming it.

Nothing here commits. The caller's ``session_scope`` owns the transaction, so
the token and the transition it authorised either both land or neither does -
a consumed token whose transition rolled back would be a button that did
nothing and could never be pressed again.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, NoReturn

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from cros.core.clock import Clock, SystemClock
from cros.core.control import ActionSpec, ControlAction
from cros.core.domain.events import Actor, EntityType, EventType
from cros.core.errors import (
    ActionAlreadyConsumedError,
    ActionExpiredError,
    CrosError,
)
from cros.core.ports.notification import ActionButton, DeliveredMessage
from cros.infrastructure.postgres.audit import AuditLog, audit_log
from cros.infrastructure.postgres.models import TelegramAction

#: Default lifetime of an issued button. Overridden per call from
#: ``Settings.telegram_action_ttl_seconds``.
DEFAULT_TTL = timedelta(hours=1)


@dataclass(frozen=True, slots=True)
class ConsumedAction:
    """A token that was successfully claimed, exactly once.

    Carries the action's meaning as it was recorded at issue time. The caller
    must not re-derive any of it from the entity's current state - the whole
    point of the token is that it remembers what the operator was looking at.
    """

    action_id: uuid.UUID
    action: ControlAction
    entity_type: str
    entity_id: uuid.UUID
    expected_state: str
    consumed_by_user_id: int | None
    chat_id: int | None
    message_id: int | None
    payload: dict[str, Any]

    @property
    def delivered(self) -> DeliveredMessage | None:
        """Where the button was rendered, when that is known.

        ``None`` until :meth:`ActionStore.attach_message` has run - a token is
        issued before the message carrying it has been sent, because the
        message needs the id.
        """
        if self.chat_id is None or self.message_id is None:
            return None
        return DeliveredMessage(chat_id=self.chat_id, message_id=self.message_id)


class ActionStore:
    """Issue and consume ``telegram_actions`` rows."""

    def __init__(self, clock: Clock | None = None, audit: AuditLog | None = None) -> None:
        self._clock = clock or SystemClock()
        self._audit = audit or audit_log

    # --- Issue --------------------------------------------------------------

    def issue(
        self,
        session: Session,
        *,
        spec: ActionSpec,
        entity_id: uuid.UUID,
        issued_to_user_id: int | None = None,
        ttl: timedelta = DEFAULT_TTL,
        payload: dict[str, Any] | None = None,
    ) -> ActionButton:
        """Mint one button for one action on one entity.

        The expected state comes from the spec, not from the entity: the
        button is an offer to make a specific declared transition, and if the
        entity is not in the state that transition starts from then the offer
        was never valid and consuming it must fail.
        """
        now = self._clock.now()
        row = TelegramAction(
            entity_type=spec.entity_type,
            entity_id=entity_id,
            action=spec.action.value,
            expected_state=spec.expected_state,
            issued_to_user_id=issued_to_user_id,
            expires_at=now + ttl,
            payload=payload or {},
        )
        session.add(row)
        # The id is generated application-side, but only on flush - and the
        # button has to carry it before the message can be sent.
        session.flush()

        self._audit.record(
            session,
            event_type=EventType.TELEGRAM_ACTION_ISSUED,
            entity_type=EntityType.TELEGRAM_ACTION,
            entity_id=row.id,
            actor=Actor.system("control_plane"),
            reason=f"Offered {spec.action.value!r} on {spec.entity_type} {entity_id}.",
            input_={
                "target_entity_type": spec.entity_type,
                "target_entity_id": str(entity_id),
                "expected_state": spec.expected_state,
            },
            decision={"action": spec.action.value, "expires_at": row.expires_at.isoformat()},
            occurred_at=now,
        )
        return ActionButton(action_id=row.id, label=spec.label)

    def attach_message(
        self, session: Session, action_id: uuid.UUID, delivered: DeliveredMessage
    ) -> None:
        """Record where the button was rendered.

        Needed to strip the keyboard once the token is spent, so the message
        left in an operator's scrollback stops looking pressable.
        """
        row = session.get(TelegramAction, action_id)
        if row is not None:
            row.chat_id = delivered.chat_id
            row.message_id = delivered.message_id

    # --- Consume ------------------------------------------------------------

    def consume(
        self,
        session: Session,
        *,
        action_id: uuid.UUID,
        by_user_id: int | None = None,
    ) -> ConsumedAction:
        """Claim a token, exactly once.

        Raises:
            ActionAlreadyConsumedError: pressed twice, or replayed.
            ActionExpiredError: the offer stood too long to still mean anything.
            CrosError: no such token.
        """
        now = self._clock.now()

        claimed = session.execute(
            update(TelegramAction)
            .where(
                TelegramAction.id == action_id,
                TelegramAction.consumed_at.is_(None),
                TelegramAction.expires_at > now,
            )
            .values(consumed_at=now, consumed_by_user_id=by_user_id)
            .returning(
                TelegramAction.id,
                TelegramAction.action,
                TelegramAction.entity_type,
                TelegramAction.entity_id,
                TelegramAction.expected_state,
                TelegramAction.chat_id,
                TelegramAction.message_id,
                TelegramAction.payload,
            )
            .execution_options(synchronize_session=False)
        ).one_or_none()

        if claimed is None:
            self._refuse(session, action_id, by_user_id=by_user_id, now=now)

        return ConsumedAction(
            action_id=claimed.id,
            action=ControlAction(claimed.action),
            entity_type=claimed.entity_type,
            entity_id=claimed.entity_id,
            expected_state=claimed.expected_state,
            consumed_by_user_id=by_user_id,
            chat_id=claimed.chat_id,
            message_id=claimed.message_id,
            payload=dict(claimed.payload),
        )

    def _refuse(
        self,
        session: Session,
        action_id: uuid.UUID,
        *,
        by_user_id: int | None,
        now: datetime,
    ) -> NoReturn:
        """Explain a claim that changed nothing, then raise.

        The diagnosis is a second read and can only ever *narrow* the outcome:
        the claim already failed, and nothing here can turn that into a
        success. Ordering matters only for the message an operator sees.
        """
        row = session.execute(
            select(TelegramAction).where(TelegramAction.id == action_id)
        ).scalar_one_or_none()

        if row is None:
            self._record_refusal(
                session,
                action_id=action_id,
                entity_id=None,
                by_user_id=by_user_id,
                now=now,
                reason="No such action token.",
                code="unknown",
            )
            raise CrosError("Unknown control action token", action_id=str(action_id))

        if row.consumed_at is not None:
            self._record_refusal(
                session,
                action_id=action_id,
                entity_id=row.entity_id,
                by_user_id=by_user_id,
                now=now,
                reason=f"Already used at {row.consumed_at.isoformat()}.",
                code="already_consumed",
            )
            raise ActionAlreadyConsumedError(
                "This button has already been used",
                action_id=str(action_id),
                action=row.action,
                # So the operator is told where to get a fresh card. A clip
                # card comes from /clips and a campaign card from /queue, and
                # naming the wrong one sends them somewhere with no answer.
                entity_type=row.entity_type,
                consumed_at=row.consumed_at.isoformat(),
            )

        self._record_refusal(
            session,
            action_id=action_id,
            entity_id=row.entity_id,
            by_user_id=by_user_id,
            now=now,
            reason=f"Expired at {row.expires_at.isoformat()}.",
            code="expired",
        )
        raise ActionExpiredError(
            "This button has expired",
            action_id=str(action_id),
            action=row.action,
            entity_type=row.entity_type,
            expires_at=row.expires_at.isoformat(),
        )

    def _record_refusal(
        self,
        session: Session,
        *,
        action_id: uuid.UUID,
        entity_id: uuid.UUID | None,
        by_user_id: int | None,
        now: datetime,
        reason: str,
        code: str,
    ) -> None:
        self._audit.record(
            session,
            event_type=EventType.TELEGRAM_ACTION_REFUSED,
            entity_type=EntityType.TELEGRAM_ACTION,
            entity_id=action_id,
            actor=(
                Actor.human(str(by_user_id)) if by_user_id is not None else Actor.system("telegram")
            ),
            reason=f"Refused: {reason}",
            input_={
                "action_id": str(action_id),
                "entity_id": str(entity_id) if entity_id else None,
            },
            decision={"refused": True, "code": code},
            occurred_at=now,
        )

    def record_consumption(
        self,
        session: Session,
        consumed: ConsumedAction,
        *,
        outcome: dict[str, Any],
    ) -> None:
        """Audit a token that was claimed *and* whose effect succeeded.

        Split from :meth:`consume` on purpose. The claim is the start of the
        work, not the end of it, and an event saying an approval was consumed
        should not exist unless the approval actually moved the campaign.
        """
        self._audit.record(
            session,
            event_type=EventType.TELEGRAM_ACTION_CONSUMED,
            entity_type=EntityType.TELEGRAM_ACTION,
            entity_id=consumed.action_id,
            actor=(
                Actor.human(str(consumed.consumed_by_user_id))
                if consumed.consumed_by_user_id is not None
                else Actor.system("control_plane")
            ),
            reason=(
                f"{consumed.action.value} applied to {consumed.entity_type} {consumed.entity_id}."
            ),
            input_={
                "action": consumed.action.value,
                "entity_type": consumed.entity_type,
                "entity_id": str(consumed.entity_id),
                "expected_state": consumed.expected_state,
            },
            decision={"consumed": True},
            output=outcome,
        )

    # --- Reads --------------------------------------------------------------

    def pending_for(
        self, session: Session, *, entity_type: str, entity_id: uuid.UUID
    ) -> list[TelegramAction]:
        """Unconsumed, unexpired tokens outstanding against one entity.

        Used to void the other buttons on a card once one of them is pressed:
        an entity that has moved on should not leave a live "Reject" token
        behind it.
        """
        return list(
            session.execute(
                select(TelegramAction)
                .where(
                    TelegramAction.entity_type == entity_type,
                    TelegramAction.entity_id == entity_id,
                    TelegramAction.consumed_at.is_(None),
                    TelegramAction.expires_at > self._clock.now(),
                )
                .order_by(TelegramAction.created_at)
            )
            .scalars()
            .all()
        )

    def void_siblings(
        self,
        session: Session,
        consumed: ConsumedAction,
    ) -> int:
        """Expire every other live token on the same entity. Returns the count.

        Marked expired rather than consumed: nobody pressed them. The
        distinction survives into the audit trail, where "the operator chose
        approve" and "reject stopped being offered" are different facts.
        """
        now = self._clock.now()
        voided = session.execute(
            update(TelegramAction)
            .where(
                TelegramAction.entity_type == consumed.entity_type,
                TelegramAction.entity_id == consumed.entity_id,
                TelegramAction.id != consumed.action_id,
                TelegramAction.consumed_at.is_(None),
                TelegramAction.expires_at > now,
            )
            .values(expires_at=now)
            .returning(TelegramAction.id)
            .execution_options(synchronize_session=False)
        ).all()
        return len(voided)


action_store = ActionStore()
