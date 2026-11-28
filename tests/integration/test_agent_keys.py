"""A friend's PC key: made once, kept only as a hash, revoked by its owner or the boss."""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import delete
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from cros.api import account, auth
from cros.api.board import TOKEN_HEADER, board_token
from cros.core.errors import CrosError
from cros.infrastructure.postgres import agents, users
from cros.infrastructure.postgres import session as session_module
from cros.infrastructure.postgres.models import AgentCall, User

PASSWORD = "a long enough password"
BOSS = "boss@keys-test.invalid"
SAMI = "sami@keys-test.invalid"
NOUR = "nour@keys-test.invalid"
T0 = datetime(2026, 11, 27, 20, 0, tzinfo=UTC)


def _person(session: Session, email: str, name: str, role: str) -> users.SignedIn:
    return users.add(session, email=email, display_name=name, role=role, password=PASSWORD)


# =============================================================================
# The store
# =============================================================================


def test_a_key_is_returned_once_and_only_its_hash_is_kept(db_session: Session) -> None:
    sami = _person(db_session, SAMI, "Sami", users.MAKER)
    agent, key = agents.create(db_session, user_id=sami.user_id, name="Sami's PC")

    assert len(key) >= 40
    assert agent.key_sha256 == hashlib.sha256(key.encode()).hexdigest()
    assert key not in agent.key_sha256
    assert agents.by_key(db_session, key) == agent
    assert agents.by_key(db_session, key + "x") is None


def test_a_revoked_key_no_longer_opens(db_session: Session) -> None:
    sami = _person(db_session, SAMI, "Sami", users.MAKER)
    agent, key = agents.create(db_session, user_id=sami.user_id, name="Sami's PC")

    agents.revoke(db_session, agent.id, by_user_id=sami.user_id, is_admin=False)

    assert agents.by_key(db_session, key) is None
    assert agent.revoked_at is not None


def test_another_maker_cannot_revoke_but_the_boss_can(db_session: Session) -> None:
    sami = _person(db_session, SAMI, "Sami", users.MAKER)
    nour = _person(db_session, NOUR, "Nour", users.MAKER)
    boss = _person(db_session, BOSS, "Boss", users.ADMIN)
    agent, key = agents.create(db_session, user_id=sami.user_id, name="Sami's PC")

    with pytest.raises(CrosError):
        agents.revoke(db_session, agent.id, by_user_id=nour.user_id, is_admin=False)
    assert agents.by_key(db_session, key) is not None

    agents.revoke(db_session, agent.id, by_user_id=boss.user_id, is_admin=True)
    assert agents.by_key(db_session, key) is None


def test_revoking_fails_the_work_the_pc_was_holding(db_session: Session) -> None:
    sami = _person(db_session, SAMI, "Sami", users.MAKER)
    agent, _ = agents.create(db_session, user_id=sami.user_id, name="Sami's PC")
    queued = AgentCall(agent_id=agent.id, kind="probe", request={}, lease_s=300)
    claimed = AgentCall(agent_id=agent.id, kind="render", request={}, lease_s=1800)
    claimed.state = "claimed"
    finished = AgentCall(agent_id=agent.id, kind="probe", request={}, lease_s=300)
    finished.state = "done"
    db_session.add_all([queued, claimed, finished])
    db_session.flush()

    agents.revoke(db_session, agent.id, by_user_id=sami.user_id, is_admin=False)
    db_session.flush()

    assert (queued.state, queued.error) == ("failed", "PC key revoked")
    assert (claimed.state, claimed.error) == ("failed", "PC key revoked")
    assert finished.state == "done"


def test_touch_says_when_a_pc_has_come_back(db_session: Session) -> None:
    sami = _person(db_session, SAMI, "Sami", users.MAKER)
    agent, _ = agents.create(db_session, user_id=sami.user_id, name="Sami's PC")

    assert agents.touch(db_session, agent, capabilities={"gpu": False}, now=T0) is True
    assert agents.touch(db_session, agent, capabilities={}, now=T0 + timedelta(seconds=30)) is False
    assert (
        agents.touch(db_session, agent, capabilities={}, now=T0 + timedelta(seconds=30 + 91))
        is True
    )
    assert agent.capabilities == {}


def test_online_for_is_the_pc_seen_in_the_last_ninety_seconds(db_session: Session) -> None:
    sami = _person(db_session, SAMI, "Sami", users.MAKER)
    agent, _ = agents.create(db_session, user_id=sami.user_id, name="Sami's PC")

    assert agents.online_for(db_session, sami.user_id, now=T0) is None
    agents.touch(db_session, agent, capabilities={}, now=T0)
    assert agents.online_for(db_session, sami.user_id, now=T0 + timedelta(seconds=89)) == agent
    assert agents.online_for(db_session, sami.user_id, now=T0 + timedelta(seconds=91)) is None


# =============================================================================
# The page
# =============================================================================


@pytest.fixture
def factory(db_engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=db_engine, expire_on_commit=False, future=True)


@pytest.fixture
def client(
    db_engine: Engine, factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> Iterator[TestClient]:
    monkeypatch.setattr(session_module, "_engine", db_engine)
    monkeypatch.setattr(session_module, "_session_factory", factory)

    def clear() -> None:
        with factory.begin() as session:
            session.execute(delete(User).where(User.email.in_([BOSS, SAMI, NOUR])))

    clear()
    with factory.begin() as session:
        _person(session, BOSS, "Boss", users.ADMIN)
        _person(session, SAMI, "Sami", users.MAKER)
        _person(session, NOUR, "Nour", users.MAKER)
    auth._failures.clear()

    app = FastAPI()
    app.middleware("http")(auth.gate)
    app.include_router(auth.router)
    app.include_router(account.router)
    with TestClient(app, follow_redirects=False) as test_client:
        yield test_client
    clear()


def _sign_in(client: TestClient, email: str) -> None:
    response = client.post("/login", data={"email": email, "password": PASSWORD})
    assert response.status_code == 303


def _make_key(client: TestClient, name: str) -> dict[str, str]:
    response = client.post(
        "/account/agent/key", json={"name": name}, headers={TOKEN_HEADER: board_token()}
    )
    assert response.status_code == 200, response.text
    return response.json()  # type: ignore[no-any-return]


def test_a_maker_makes_a_key_and_sees_only_his_own_pcs(client: TestClient) -> None:
    _sign_in(client, NOUR)
    _make_key(client, "Nour's laptop")
    client.post("/logout")

    _sign_in(client, SAMI)
    made = _make_key(client, "Sami's PC")
    page = client.get("/account/agent").text

    assert made["key"] and made["agent_id"]
    assert "Sami&#x27;s PC" in page or "Sami's PC" in page
    assert "Nour" not in page
    assert made["key"] not in page


def test_the_boss_sees_every_pc_with_its_owner(client: TestClient) -> None:
    _sign_in(client, SAMI)
    _make_key(client, "Sami's PC")
    client.post("/logout")

    _sign_in(client, BOSS)
    page = client.get("/account/agent").text

    assert "Sami" in page
    assert "offline" in page.lower()


def test_a_press_without_the_page_token_is_refused(client: TestClient) -> None:
    _sign_in(client, SAMI)
    response = client.post("/account/agent/key", json={"name": "x"})
    assert response.status_code == 403


def test_a_maker_revokes_his_pc_from_the_page(client: TestClient) -> None:
    _sign_in(client, SAMI)
    made = _make_key(client, "Sami's PC")
    response = client.post(
        "/account/agent/revoke",
        json={"agent_id": made["agent_id"]},
        headers={TOKEN_HEADER: board_token()},
    )
    assert response.status_code == 200
    assert "revoked" in client.get("/account/agent").text.lower()


# =============================================================================
# The download (Task 10)
# =============================================================================


def test_the_page_offers_the_program_when_it_is_built(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    built = tmp_path / "CROS-Agent.zip"
    built.write_bytes(b"PK\x03\x04 a stand-in zip")
    monkeypatch.setattr(account, "agent_zip", lambda: built)
    _sign_in(client, SAMI)

    page = client.get("/account/agent").text
    download = client.get("/account/agent/download")

    assert 'href="/account/agent/download"' in page
    assert download.status_code == 200
    assert download.content == b"PK\x03\x04 a stand-in zip"
    assert "CROS-Agent.zip" in download.headers["content-disposition"]


def test_without_a_build_the_page_says_so_instead_of_a_dead_link(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(account, "agent_zip", lambda: tmp_path / "missing.zip")
    _sign_in(client, SAMI)

    page = client.get("/account/agent").text
    download = client.get("/account/agent/download")

    assert 'href="/account/agent/download"' not in page
    assert "not been built" in page
    assert download.status_code == 404
    assert "not been built" in download.json()["detail"]
