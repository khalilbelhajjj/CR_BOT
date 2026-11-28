"""The routes a maker's PC calls: in by its key, work handed out once, media only as a call says."""

from __future__ import annotations

import hashlib
import io
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import delete
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from cros.api import agent_api, auth
from cros.core.domain.enums import ContentType
from cros.core.errors import ProviderUnavailableError
from cros.infrastructure.fakes import InMemoryStorage
from cros.infrastructure.postgres import agent_calls, agents, users
from cros.infrastructure.postgres import session as session_module
from cros.infrastructure.postgres.models import AgentCall, Campaign, User

SAMI = "sami@agent-api-test.invalid"
NOUR = "nour@agent-api-test.invalid"
PASSWORD = "a long enough password"
SOURCE = "sources/a.mp4"
OUTPUT = "clips/c1.mp4"


@pytest.fixture
def factory(db_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> Iterator[sessionmaker[Session]]:
    made = sessionmaker(bind=db_engine, expire_on_commit=False, future=True)
    monkeypatch.setattr(session_module, "_engine", db_engine)
    monkeypatch.setattr(session_module, "_session_factory", made)

    def clear() -> None:
        with made.begin() as session:
            session.execute(delete(Campaign).where(Campaign.source == "agent-api-test"))
            session.execute(delete(User).where(User.email.in_([SAMI, NOUR])))

    clear()
    yield made
    clear()


@pytest.fixture
def storage(monkeypatch: pytest.MonkeyPatch) -> InMemoryStorage:
    store = InMemoryStorage()
    store.put(SOURCE, io.BytesIO(b"source bytes" * 1000), content_type="video/mp4")
    monkeypatch.setattr(agent_api, "_storage", lambda: store)
    monkeypatch.setattr(agent_api, "HOLD_S", 0.3)
    monkeypatch.setattr(agent_api, "POLL_S", 0.05)
    # A first hello queues a resume; nothing here has a broker to take it.
    monkeypatch.setattr(agent_api, "_send", lambda *_args, **_kwargs: None)
    return store


@pytest.fixture
def keys(factory: sessionmaker[Session]) -> dict[str, Any]:
    """Two makers, one PC each: the PCs' ids and their keys."""
    out: dict[str, Any] = {}
    with factory.begin() as session:
        for email, name in ((SAMI, "Sami"), (NOUR, "Nour")):
            person = users.add(
                session, email=email, display_name=name, role=users.MAKER, password=PASSWORD
            )
            agent, key = agents.create(session, user_id=person.user_id, name=f"{name}'s PC")
            out[name] = {"agent_id": agent.id, "key": key, "user_id": person.user_id}
    return out


@pytest.fixture
def client(storage: InMemoryStorage) -> Iterator[TestClient]:
    app = FastAPI()
    app.middleware("http")(auth.gate)
    app.include_router(agent_api.router)
    with TestClient(app) as test_client:
        yield test_client


def _bearer(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def _queue(
    factory: sessionmaker[Session], agent_id: uuid.UUID, kind: str, request: dict[str, Any]
) -> uuid.UUID:
    with factory.begin() as session:
        return agent_calls.enqueue(
            session, agent_id=agent_id, kind=kind, request=request, lease_s=300
        )


def _render_request(output_key: str = OUTPUT) -> dict[str, Any]:
    return {
        "request": {
            "plan": {"cuts": [{"source_storage_key": SOURCE}], "ops": []},
            "output_key": output_key,
            "captions": [],
            "metadata": {"clip_id": "k1"},
        }
    }


def _claim(client: TestClient, key: str) -> dict[str, Any]:
    response = client.post("/agent/next", headers=_bearer(key))
    assert response.status_code == 200, response.text
    return response.json()  # type: ignore[no-any-return]


# =============================================================================
# The key
# =============================================================================


def test_no_key_an_unknown_key_and_a_revoked_key_are_all_refused(
    client: TestClient, keys: dict[str, Any], factory: sessionmaker[Session]
) -> None:
    assert client.post("/agent/hello", json={"capabilities": {}}).status_code == 401
    assert (
        client.post("/agent/hello", json={"capabilities": {}}, headers=_bearer("nope")).status_code
        == 401
    )
    with factory.begin() as session:
        agents.revoke(
            session, keys["Sami"]["agent_id"], by_user_id=keys["Sami"]["user_id"], is_admin=False
        )
    response = client.post("/agent/next", headers=_bearer(keys["Sami"]["key"]))
    assert response.status_code == 401


def test_hello_says_who_the_pc_is_and_marks_it_seen(
    client: TestClient, keys: dict[str, Any], factory: sessionmaker[Session]
) -> None:
    response = client.post(
        "/agent/hello", json={"capabilities": {"gpu": True}}, headers=_bearer(keys["Sami"]["key"])
    )

    assert response.status_code == 200, response.text
    assert response.json()["agent"] == "Sami's PC"
    assert response.json()["owner"] == "Sami"
    with factory() as session:
        assert agents.online_for(session, keys["Sami"]["user_id"]) is not None


# =============================================================================
# Work
# =============================================================================


def test_next_hands_out_a_queued_call_then_says_there_is_nothing(
    client: TestClient, keys: dict[str, Any], factory: sessionmaker[Session]
) -> None:
    call_id = _queue(factory, keys["Sami"]["agent_id"], "probe", {"storage_key": SOURCE})

    handed = _claim(client, keys["Sami"]["key"])
    assert handed == {"id": str(call_id), "kind": "probe", "request": {"storage_key": SOURCE}}

    empty = client.post("/agent/next", headers=_bearer(keys["Sami"]["key"]))
    assert empty.status_code == 204


def test_a_pc_never_gets_another_pcs_call(
    client: TestClient, keys: dict[str, Any], factory: sessionmaker[Session]
) -> None:
    _queue(factory, keys["Nour"]["agent_id"], "probe", {"storage_key": SOURCE})

    assert client.post("/agent/next", headers=_bearer(keys["Sami"]["key"])).status_code == 204


def test_an_answer_finishes_the_call(
    client: TestClient, keys: dict[str, Any], factory: sessionmaker[Session]
) -> None:
    call_id = _queue(factory, keys["Sami"]["agent_id"], "probe", {"storage_key": SOURCE})
    _claim(client, keys["Sami"]["key"])

    response = client.post(
        f"/agent/calls/{call_id}", json={"result": {"x": 1}}, headers=_bearer(keys["Sami"]["key"])
    )

    assert response.status_code == 200, response.text
    with factory() as session:
        call = session.get(AgentCall, call_id)
        assert call is not None
        assert (call.state, call.result) == ("done", {"x": 1})


def test_another_pc_cannot_answer_and_an_answer_needs_one_of_result_or_error(
    client: TestClient, keys: dict[str, Any], factory: sessionmaker[Session]
) -> None:
    call_id = _queue(factory, keys["Sami"]["agent_id"], "probe", {"storage_key": SOURCE})
    _claim(client, keys["Sami"]["key"])

    stranger = client.post(
        f"/agent/calls/{call_id}", json={"result": {"x": 1}}, headers=_bearer(keys["Nour"]["key"])
    )
    both = client.post(
        f"/agent/calls/{call_id}",
        json={"result": {"x": 1}, "error": "and also"},
        headers=_bearer(keys["Sami"]["key"]),
    )

    assert stranger.status_code == 409
    assert both.status_code == 422


# =============================================================================
# Media
# =============================================================================


def test_a_pc_reads_the_media_its_call_names(
    client: TestClient, keys: dict[str, Any], factory: sessionmaker[Session]
) -> None:
    _queue(factory, keys["Sami"]["agent_id"], "probe", {"storage_key": SOURCE})
    _claim(client, keys["Sami"]["key"])
    body = b"source bytes" * 1000

    stat = client.get("/agent/stat", params={"key": SOURCE}, headers=_bearer(keys["Sami"]["key"]))
    media = client.get("/agent/media", params={"key": SOURCE}, headers=_bearer(keys["Sami"]["key"]))

    assert stat.status_code == 200, stat.text
    assert stat.json() == {
        "size_bytes": len(body),
        "checksum_sha256": hashlib.sha256(body).hexdigest(),
    }
    assert media.status_code == 200
    assert media.content == body


def test_a_pc_cannot_read_what_no_call_of_its_own_names(
    client: TestClient, keys: dict[str, Any], factory: sessionmaker[Session]
) -> None:
    """A PC key is not a key to the bucket: Nour's PC holding a call that
    names the source does not let Sami's read it."""
    _queue(factory, keys["Nour"]["agent_id"], "probe", {"storage_key": SOURCE})
    _claim(client, keys["Nour"]["key"])

    for path in ("/agent/stat", "/agent/media"):
        response = client.get(path, params={"key": SOURCE}, headers=_bearer(keys["Sami"]["key"]))
        assert response.status_code == 403, path


def test_an_upload_goes_only_to_the_output_of_a_render_the_pc_holds(
    client: TestClient,
    keys: dict[str, Any],
    factory: sessionmaker[Session],
    storage: InMemoryStorage,
) -> None:
    _queue(factory, keys["Sami"]["agent_id"], "render", _render_request(OUTPUT))
    _queue(factory, keys["Nour"]["agent_id"], "render", _render_request("clips/nour.mp4"))
    _claim(client, keys["Sami"]["key"])
    _claim(client, keys["Nour"]["key"])
    sami = _bearer(keys["Sami"]["key"])

    over_a_source = client.put("/agent/media", params={"key": SOURCE}, content=b"x", headers=sami)
    over_nours = client.put(
        "/agent/media", params={"key": "clips/nour.mp4"}, content=b"x", headers=sami
    )
    own = client.put(
        "/agent/media",
        params={"key": OUTPUT},
        content=b"rendered clip",
        headers={**sami, "Content-Type": "video/mp4"},
    )

    assert over_a_source.status_code == 403
    assert over_nours.status_code == 403
    assert storage.get(SOURCE).read() == b"source bytes" * 1000
    assert not storage.exists("clips/nour.mp4")
    assert own.status_code == 200, own.text
    assert storage.get(OUTPUT).read() == b"rendered clip"
    stored = storage.stat(OUTPUT)
    assert stored.metadata == {
        "clip_id": "k1",
        "checksum_sha256": hashlib.sha256(b"rendered clip").hexdigest(),
    }, "the render request's metadata and the server's own checksum, not the PC's"
    assert own.json()["checksum_sha256"] == hashlib.sha256(b"rendered clip").hexdigest()


def test_an_answer_can_say_the_pc_lacks_the_tool(
    client: TestClient, keys: dict[str, Any], factory: sessionmaker[Session]
) -> None:
    call_id = _queue(factory, keys["Sami"]["agent_id"], "probe", {"storage_key": SOURCE})
    _claim(client, keys["Sami"]["key"])

    response = client.post(
        f"/agent/calls/{call_id}",
        json={"error": "no ffprobe on this PC", "unavailable": True},
        headers=_bearer(keys["Sami"]["key"]),
    )

    assert response.status_code == 200, response.text
    with pytest.raises(ProviderUnavailableError, match="no ffprobe"):
        agent_calls.wait(call_id, poll_s=0.05, claim_timeout_s=1)


# =============================================================================
# Carrying on when the PC comes back (Task 12)
# =============================================================================


def test_a_pc_that_comes_back_resumes_its_owners_work_once(
    client: TestClient,
    keys: dict[str, Any],
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime, timedelta

    from cros.infrastructure.postgres.models import Agent

    sent: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(agent_api, "_send", lambda name, **kw: sent.append((name, kw)))
    sami = _bearer(keys["Sami"]["key"])

    client.post("/agent/hello", json={"capabilities": {}}, headers=sami)
    client.post("/agent/hello", json={"capabilities": {}}, headers=sami)
    assert sent == [("cros.critical.resume_maker", {"args": [str(keys["Sami"]["user_id"])]})]

    with factory.begin() as session:
        pc = session.get(Agent, keys["Sami"]["agent_id"])
        assert pc is not None
        pc.last_seen_at = datetime.now(UTC) - timedelta(seconds=120)
    client.post("/agent/hello", json={"capabilities": {}}, headers=sami)

    assert len(sent) == 2, "gone for two minutes, back: resumed again"


def test_resuming_queues_the_makers_next_steps_and_nobody_elses(
    keys: dict[str, Any], factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime

    from cros.infrastructure.postgres.models import Asset, Campaign, Clip
    from cros.infrastructure.workers import maker_tasks

    sent: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(maker_tasks, "_send", lambda name, args: sent.append((name, args)))

    def campaign(session: Session, maker: uuid.UUID) -> uuid.UUID:
        made = Campaign(
            source="agent-api-test",
            external_id=f"ext-{uuid.uuid4().hex[:12]}",
            title="t",
            raw_brief="b",
            content_hash=uuid.uuid4().hex,
            state="ACTIVE",
            discovered_at=datetime.now(UTC),
            maker_id=maker,
        )
        session.add(made)
        session.flush()
        return made.id

    def asset(session: Session, campaign_id: uuid.UUID, state: str) -> uuid.UUID:
        made = Asset(media_type="video/mp4", state=state, campaign_id=campaign_id)
        session.add(made)
        session.flush()
        return made.id

    def clip(
        session: Session, campaign_id: uuid.UUID, asset_id: uuid.UUID, state: str
    ) -> uuid.UUID:
        made = Clip(
            campaign_id=campaign_id,
            asset_id=asset_id,
            content_type=ContentType.CREATIVE_CLIP.value,
            state=state,
        )
        session.add(made)
        session.flush()
        return made.id

    with factory.begin() as session:
        mine = campaign(session, keys["Sami"]["user_id"])
        theirs = campaign(session, keys["Nour"]["user_id"])
        stored = asset(session, mine, "STORED")
        transcribed = asset(session, mine, "TRANSCRIBED")
        uncut = asset(session, mine, "INDEXED")
        cut = asset(session, mine, "INDEXED")
        asset(session, mine, "FAILED")
        detected = clip(session, mine, cut, "MOMENT_DETECTED")
        generated = clip(session, mine, cut, "CLIP_GENERATED")
        clip(session, mine, cut, "HUMAN_APPROVED")
        asset(session, theirs, "STORED")

    try:
        maker_tasks.resume_maker(keys["Sami"]["user_id"])

        assert sorted(sent) == sorted(
            [
                ("cros.critical.advance_asset", [str(stored)]),
                ("cros.critical.advance_asset", [str(transcribed)]),
                ("cros.critical.advance_asset", [str(uncut)]),
                ("cros.critical.generate_clip", [str(detected)]),
                ("cros.critical.qc_clip", [str(generated)]),
            ]
        )
    finally:
        with factory.begin() as session:
            session.execute(delete(Clip).where(Clip.campaign_id.in_([mine, theirs])))
            session.execute(delete(Asset).where(Asset.campaign_id.in_([mine, theirs])))
            session.execute(delete(Campaign).where(Campaign.id.in_([mine, theirs])))
