"""Durable kill switch backed by ``system_flags`` (SPEC 31, SPEC 32).

Stored in Postgres so it survives a Redis flush, a broker restart and a full
container rebuild. A safety switch that can be lost is not a safety switch.

Reads are intentionally uncached. Caching would introduce a window in which a
worker keeps executing critical work after the switch was thrown, and that
window is precisely the emergency the switch exists for. One indexed
single-row primary-key lookup per critical task is a price worth paying.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, sessionmaker

from cros.core.clock import Clock, SystemClock
from cros.core.domain.enums import ActorKind
from cros.core.domain.events import Actor, EntityType, EventType
from cros.core.services.kill_switch import KILL_SWITCH_FLAG, KillSwitchState
from cros.infrastructure.postgres.audit import AuditLog, audit_log
from cros.infrastructure.postgres.models import SystemFlag
from cros.infrastructure.postgres.session import get_session_factory


class PostgresKillSwitch:
    """Implementation of the :class:`~cros.core.services.kill_switch.KillSwitch` port."""

    def __init__(
        self,
        session_factory: sessionmaker[Session] | None = None,
        clock: Clock | None = None,
        audit: AuditLog | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._clock = clock or SystemClock()
        self._audit = audit or audit_log

    def _factory(self) -> sessionmaker[Session]:
        return self._session_factory or get_session_factory()

    # --- Reads --------------------------------------------------------------

    def state(self) -> KillSwitchState:
        session = self._factory()()
        try:
            return self.state_in(session)
        finally:
            session.close()

    def state_in(self, session: Session) -> KillSwitchState:
        """Read the switch inside an existing transaction."""
        row = session.execute(
            select(SystemFlag).where(SystemFlag.key == KILL_SWITCH_FLAG)
        ).scalar_one_or_none()
        if row is None:
            return KillSwitchState.inactive()
        value = row.value or {}
        return KillSwitchState(
            active=bool(value.get("active", False)),
            reason=row.reason,
            actor=row.actor,
            changed_at=row.updated_at,
        )

    def is_active(self) -> bool:
        return self.state().active

    def is_active_in(self, session: Session) -> bool:
        return self.state_in(session).active

    # --- Writes -------------------------------------------------------------

    def activate(self, *, reason: str, actor: str) -> KillSwitchState:
        """Engage the switch. Idempotent."""
        return self._set(active=True, reason=reason, actor=actor)

    def deactivate(self, *, reason: str, actor: str) -> KillSwitchState:
        """Release the switch.

        Always an explicit human act. Nothing in CROS calls this on a timer, on
        a restart, or on recovery from an error.
        """
        return self._set(active=False, reason=reason, actor=actor)

    def _set(self, *, active: bool, reason: str, actor: str) -> KillSwitchState:
        now: datetime = self._clock.now()
        session = self._factory()()
        try:
            previous = self.state_in(session)

            statement = (
                pg_insert(SystemFlag)
                .values(
                    key=KILL_SWITCH_FLAG,
                    value={"active": active},
                    reason=reason,
                    actor=actor,
                    updated_at=now,
                )
                .on_conflict_do_update(
                    index_elements=[SystemFlag.key],
                    set_={
                        "value": {"active": active},
                        "reason": reason,
                        "actor": actor,
                        "updated_at": now,
                    },
                )
            )
            session.execute(statement)

            # Only audit a real change; re-activating an already-active switch
            # is legal but should not spam the log.
            if previous.active != active:
                self._audit.record(
                    session,
                    event_type=(
                        EventType.KILL_SWITCH_ACTIVATED
                        if active
                        else EventType.KILL_SWITCH_DEACTIVATED
                    ),
                    entity_type=EntityType.SYSTEM,
                    entity_id=None,
                    actor=Actor(ActorKind.HUMAN, actor),
                    reason=reason,
                    input_={"previous_active": previous.active},
                    decision={"active": active},
                    occurred_at=now,
                )

            session.commit()
            return KillSwitchState(active=active, reason=reason, actor=actor, changed_at=now)
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()


kill_switch = PostgresKillSwitch()
