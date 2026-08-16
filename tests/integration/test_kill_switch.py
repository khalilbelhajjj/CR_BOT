"""Kill-switch persistence tests (SPEC 31, SPEC 32).

Unit tests already cover the guard's decision logic. These cover the property
that only a real database can demonstrate: the switch **survives**. A safety
mechanism stored somewhere evictable is not a safety mechanism.
"""

from __future__ import annotations

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import Session, sessionmaker

from cros.core.domain.events import EventType
from cros.core.services.kill_switch import KILL_SWITCH_FLAG
from cros.infrastructure.postgres.kill_switch import PostgresKillSwitch
from cros.infrastructure.postgres.models import Event

pytestmark = pytest.mark.integration


@pytest.fixture
def switch(db_session_factory: sessionmaker[Session]):
    """A kill switch bound to the test database, reset afterwards."""
    instance = PostgresKillSwitch(session_factory=db_session_factory)
    yield instance
    # Restore the released position so the flag is left as the migration seeded it.
    session = db_session_factory()
    try:
        session.execute(
            text(
                "UPDATE system_flags SET value = '{\"active\": false}'::jsonb, "
                "reason = 'test cleanup', actor = 'SYSTEM:test' WHERE key = :key"
            ),
            {"key": KILL_SWITCH_FLAG},
        )
        session.commit()
    finally:
        session.close()


class TestKillSwitchPersistence:
    def test_starts_released(self, switch: PostgresKillSwitch) -> None:
        assert not switch.is_active()

    def test_activation_persists_across_instances(
        self, switch: PostgresKillSwitch, db_session_factory: sessionmaker[Session]
    ) -> None:
        """A fresh object - and by extension a fresh process - sees the switch."""
        switch.activate(reason="Suspicious account activity", actor="operator")

        independent = PostgresKillSwitch(session_factory=db_session_factory)
        state = independent.state()
        assert state.active
        assert state.reason == "Suspicious account activity"
        assert state.actor == "operator"

    def test_deactivation_requires_an_explicit_actor(self, switch: PostgresKillSwitch) -> None:
        """Nothing releases the switch on a timer, a restart or a recovery."""
        switch.activate(reason="incident", actor="operator")
        state = switch.deactivate(reason="incident resolved", actor="operator")
        assert not state.active
        assert state.actor == "operator"

    def test_activation_is_idempotent(self, switch: PostgresKillSwitch) -> None:
        switch.activate(reason="first", actor="operator")
        switch.activate(reason="second", actor="operator")
        assert switch.is_active()

    def test_state_change_is_audited(
        self, switch: PostgresKillSwitch, db_session_factory: sessionmaker[Session]
    ) -> None:
        switch.activate(reason="incident under investigation", actor="operator")

        session = db_session_factory()
        try:
            events = (
                session.execute(
                    select(Event)
                    .where(Event.event_type == EventType.KILL_SWITCH_ACTIVATED.value)
                    .order_by(Event.created_at.desc())
                    .limit(1)
                )
                .scalars()
                .all()
            )
            assert events
            assert events[0].reason == "incident under investigation"
            assert events[0].actor == "HUMAN:operator"
        finally:
            session.close()

    def test_repeated_activation_does_not_spam_the_audit_log(
        self, switch: PostgresKillSwitch, db_session_factory: sessionmaker[Session]
    ) -> None:
        """Only real changes are events; re-asserting a state is not news."""
        session = db_session_factory()
        try:
            before = len(
                session.execute(
                    select(Event).where(Event.event_type == EventType.KILL_SWITCH_ACTIVATED.value)
                )
                .scalars()
                .all()
            )
        finally:
            session.close()

        switch.activate(reason="a", actor="operator")
        switch.activate(reason="b", actor="operator")
        switch.activate(reason="c", actor="operator")

        session = db_session_factory()
        try:
            after = len(
                session.execute(
                    select(Event).where(Event.event_type == EventType.KILL_SWITCH_ACTIVATED.value)
                )
                .scalars()
                .all()
            )
        finally:
            session.close()

        assert after - before == 1
