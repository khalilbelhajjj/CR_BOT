"""The calls a worker hands to a PC: taken once, answered by the PC that took them, waited on."""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from cros.core.errors import AgentOfflineError, CrosError, ProviderError, ProviderUnavailableError
from cros.infrastructure.postgres import agent_calls, agents, users
from cros.infrastructure.postgres import session as session_module
from cros.infrastructure.postgres.models import AgentCall, User

MAKER = "maker@calls-test.invalid"
PASSWORD = "a long enough password"


@pytest.fixture
def factory(db_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> Iterator[sessionmaker[Session]]:
    """Committing sessions, and ``session_scope`` pointed at the same database.

    ``wait`` opens its own sessions the way a Celery task does, so these tests
    commit for real and clean up after themselves.
    """
    made = sessionmaker(bind=db_engine, expire_on_commit=False, future=True)
    monkeypatch.setattr(session_module, "_engine", db_engine)
    monkeypatch.setattr(session_module, "_session_factory", made)

    def clear() -> None:
        with made.begin() as session:
            session.execute(delete(User).where(User.email == MAKER))

    clear()
    yield made
    clear()


@pytest.fixture
def pcs(factory: sessionmaker[Session]) -> tuple[uuid.UUID, uuid.UUID]:
    """Two PCs of one maker."""
    with factory.begin() as session:
        maker = users.add(
            session, email=MAKER, display_name="Maker", role=users.MAKER, password=PASSWORD
        )
        first, _ = agents.create(session, user_id=maker.user_id, name="first")
        second, _ = agents.create(session, user_id=maker.user_id, name="second")
        return first.id, second.id


def _enqueue(
    factory: sessionmaker[Session], agent_id: uuid.UUID, *, lease_s: int = 300
) -> uuid.UUID:
    with factory.begin() as session:
        return agent_calls.enqueue(
            session, agent_id=agent_id, kind="probe", request={"storage_key": "k"}, lease_s=lease_s
        )


def _call(factory: sessionmaker[Session], call_id: uuid.UUID) -> AgentCall:
    with factory() as session:
        call = session.get(AgentCall, call_id)
        assert call is not None
        return call


def test_the_offline_error_is_a_provider_unavailable_error() -> None:
    """So every ``except ProviderUnavailableError`` keeps the media's state."""
    assert issubclass(AgentOfflineError, ProviderUnavailableError)


def test_two_polls_never_take_the_same_call(
    factory: sessionmaker[Session], pcs: tuple[uuid.UUID, uuid.UUID]
) -> None:
    pc, _ = pcs
    made = {_enqueue(factory, pc), _enqueue(factory, pc)}

    first, second = factory(), factory()
    try:
        a = agent_calls.claim_next(first, pc)
        b = agent_calls.claim_next(second, pc)
        assert a is not None and b is not None
        assert a.id != b.id
        assert {a.id, b.id} == made
        first.commit()
        second.commit()
    finally:
        first.close()
        second.close()

    with factory.begin() as session:
        assert agent_calls.claim_next(session, pc) is None


def test_the_oldest_call_is_taken_first_and_only_by_its_own_pc(
    factory: sessionmaker[Session], pcs: tuple[uuid.UUID, uuid.UUID]
) -> None:
    pc, other = pcs
    older = _enqueue(factory, pc)
    _enqueue(factory, pc)

    with factory.begin() as session:
        assert agent_calls.claim_next(session, other) is None
        taken = agent_calls.claim_next(session, pc)
        assert taken is not None
        assert taken.id == older
        assert taken.state == "claimed" and taken.claimed_at is not None


def test_another_pc_cannot_answer_a_call(
    factory: sessionmaker[Session], pcs: tuple[uuid.UUID, uuid.UUID]
) -> None:
    pc, other = pcs
    call_id = _enqueue(factory, pc)
    with factory.begin() as session:
        agent_calls.claim_next(session, pc)

    with factory.begin() as session, pytest.raises(CrosError):
        agent_calls.finish(session, call_id, agent_id=other, result={"ok": 1}, error=None)
    assert _call(factory, call_id).state == "claimed"


def test_a_late_answer_to_a_failed_call_is_refused(
    factory: sessionmaker[Session], pcs: tuple[uuid.UUID, uuid.UUID]
) -> None:
    pc, _ = pcs
    call_id = _enqueue(factory, pc)
    with factory.begin() as session:
        agent_calls.claim_next(session, pc)
    with factory.begin() as session:
        maker = session.query(User).filter_by(email=MAKER).one()
        agents.revoke(session, pc, by_user_id=maker.id, is_admin=False)

    with factory.begin() as session, pytest.raises(CrosError):
        agent_calls.finish(session, call_id, agent_id=pc, result={"ok": 1}, error=None)
    assert _call(factory, call_id).state == "failed"


def test_wait_returns_what_the_pc_answered(
    factory: sessionmaker[Session], pcs: tuple[uuid.UUID, uuid.UUID]
) -> None:
    pc, _ = pcs
    call_id = _enqueue(factory, pc)

    def the_pc() -> None:
        time.sleep(0.15)
        with factory.begin() as session:
            taken = agent_calls.claim_next(session, pc)
            assert taken is not None
        with factory.begin() as session:
            agent_calls.finish(session, taken.id, agent_id=pc, result={"size": 7}, error=None)

    worker = threading.Thread(target=the_pc)
    worker.start()
    try:
        assert agent_calls.wait(call_id, poll_s=0.05, claim_timeout_s=10) == {"size": 7}
    finally:
        worker.join()
    assert _call(factory, call_id).state == "done"


def test_wait_is_offline_when_nobody_takes_the_call(
    factory: sessionmaker[Session], pcs: tuple[uuid.UUID, uuid.UUID]
) -> None:
    pc, _ = pcs
    call_id = _enqueue(factory, pc)

    with pytest.raises(AgentOfflineError):
        agent_calls.wait(call_id, poll_s=0.05, claim_timeout_s=0.2)

    gone = _call(factory, call_id)
    assert (gone.state, gone.error) == ("failed", agent_calls.UNCLAIMED_ERROR)
    with factory.begin() as session:
        assert agent_calls.claim_next(session, pc) is None, "a timed-out call is not taken later"


def test_wait_carries_the_pcs_own_error(
    factory: sessionmaker[Session], pcs: tuple[uuid.UUID, uuid.UUID]
) -> None:
    pc, _ = pcs
    call_id = _enqueue(factory, pc)
    with factory.begin() as session:
        agent_calls.claim_next(session, pc)
    with factory.begin() as session:
        agent_calls.finish(session, call_id, agent_id=pc, result=None, error="moov atom not found")

    with pytest.raises(ProviderError, match="moov atom not found") as raised:
        agent_calls.wait(call_id, poll_s=0.05, claim_timeout_s=10)
    assert not isinstance(raised.value, AgentOfflineError)


def test_wait_is_offline_when_the_lease_runs_out(
    factory: sessionmaker[Session], pcs: tuple[uuid.UUID, uuid.UUID]
) -> None:
    pc, _ = pcs
    call_id = _enqueue(factory, pc, lease_s=1)
    with factory.begin() as session:
        agent_calls.claim_next(session, pc, now=datetime.now(UTC) - timedelta(seconds=5))

    with pytest.raises(AgentOfflineError):
        agent_calls.wait(call_id, poll_s=0.05, claim_timeout_s=10)
    assert _call(factory, call_id).error == agent_calls.LEASE_ERROR


def test_wait_is_offline_when_the_key_is_revoked(
    factory: sessionmaker[Session], pcs: tuple[uuid.UUID, uuid.UUID]
) -> None:
    pc, _ = pcs
    call_id = _enqueue(factory, pc)
    with factory.begin() as session:
        maker = session.query(User).filter_by(email=MAKER).one()
        agents.revoke(session, pc, by_user_id=maker.id, is_admin=False)

    with pytest.raises(AgentOfflineError, match="revoked"):
        agent_calls.wait(call_id, poll_s=0.05, claim_timeout_s=10)


def test_wait_keeps_the_media_when_the_pc_lacks_the_tool(
    factory: sessionmaker[Session], pcs: tuple[uuid.UUID, uuid.UUID]
) -> None:
    """A PC with no FFmpeg is not footage that cannot be cut: the asset keeps
    its state instead of failing over a missing program."""
    pc, _ = pcs
    call_id = _enqueue(factory, pc)
    with factory.begin() as session:
        agent_calls.claim_next(session, pc)
    with factory.begin() as session:
        agent_calls.finish(
            session, call_id, agent_id=pc, result=None, error="no ffmpeg here", unavailable=True
        )

    with pytest.raises(ProviderUnavailableError, match="no ffmpeg here") as raised:
        agent_calls.wait(call_id, poll_s=0.05, claim_timeout_s=10)
    assert not isinstance(raised.value, AgentOfflineError)
