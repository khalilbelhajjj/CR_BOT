"""Make a video: one line per campaign, one button, a sentence that says where it is."""

from __future__ import annotations

import io
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import delete
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from cros.api import auth, make
from cros.api.board import TOKEN_HEADER, board_token
from cros.core.domain.enums import ContentType
from cros.core.domain.events import Actor, EntityType, EventType
from cros.infrastructure.fakes import InMemoryStorage
from cros.infrastructure.postgres import agents, users
from cros.infrastructure.postgres import session as session_module
from cros.infrastructure.postgres.audit import audit_log
from cros.infrastructure.postgres.models import Asset, Campaign, Clip, GateClearance, User
from cros.infrastructure.workers import production_tasks

PASSWORD = "a long enough password"
BOSS = "boss@make-test.invalid"
SAMI = "sami@make-test.invalid"
NOUR = "nour@make-test.invalid"
TAG = "make-test"


@pytest.fixture
def factory(db_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> Iterator[sessionmaker[Session]]:
    made = sessionmaker(bind=db_engine, expire_on_commit=False, future=True)
    monkeypatch.setattr(session_module, "_engine", db_engine)
    monkeypatch.setattr(session_module, "_session_factory", made)

    def clear() -> None:
        with made.begin() as session:
            ids = [c.id for c in session.query(Campaign).filter(Campaign.source == TAG)]
            if ids:
                session.execute(delete(Clip).where(Clip.campaign_id.in_(ids)))
                session.execute(delete(Asset).where(Asset.campaign_id.in_(ids)))
                session.execute(delete(GateClearance).where(GateClearance.campaign_id.in_(ids)))
                session.execute(delete(Campaign).where(Campaign.id.in_(ids)))
            session.execute(delete(User).where(User.email.in_([BOSS, SAMI, NOUR])))

    clear()
    yield made
    clear()


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    queued: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(make, "_send", lambda name, **kw: queued.append((name, kw)))
    return queued


@pytest.fixture
def storage(monkeypatch: pytest.MonkeyPatch) -> InMemoryStorage:
    store = InMemoryStorage()
    monkeypatch.setattr(make, "_storage", lambda: store)
    return store


@pytest.fixture
def people(factory: sessionmaker[Session]) -> dict[str, uuid.UUID]:
    with factory.begin() as session:
        boss = users.add(
            session, email=BOSS, display_name="Boss", role=users.ADMIN, password=PASSWORD
        )
        sami = users.add(
            session, email=SAMI, display_name="Sami", role=users.MAKER, password=PASSWORD
        )
        nour = users.add(
            session, email=NOUR, display_name="Nour", role=users.MAKER, password=PASSWORD
        )
        return {"boss": boss.user_id, "sami": sami.user_id, "nour": nour.user_id}


def _pc(factory: sessionmaker[Session], owner: uuid.UUID, *, online: bool) -> uuid.UUID:
    with factory.begin() as session:
        pc, _ = agents.create(session, user_id=owner, name="PC")
        if online:
            agents.touch(session, pc, capabilities={})
        return pc.id


def _campaign(
    factory: sessionmaker[Session],
    title: str,
    *,
    state: str = "MANUAL_JOIN_REQUIRED",
    maker_id: uuid.UUID | None = None,
    asset_state: str | None = None,
    clip_key: str | None = None,
) -> uuid.UUID:
    with factory.begin() as session:
        campaign = Campaign(
            source=TAG,
            external_id=f"ext-{uuid.uuid4().hex[:12]}",
            title=title,
            raw_brief="Clip this.",
            content_hash=uuid.uuid4().hex,
            state=state,
            discovered_at=datetime.now(UTC),
            maker_id=maker_id,
        )
        session.add(campaign)
        session.flush()
        if asset_state is not None:
            asset = Asset(
                media_type="video/mp4",
                state=asset_state,
                campaign_id=campaign.id,
                source_url="https://media.example.com/a.mp4",
            )
            session.add(asset)
            session.flush()
            if clip_key is not None:
                session.add(
                    Clip(
                        campaign_id=campaign.id,
                        asset_id=asset.id,
                        content_type=ContentType.CREATIVE_CLIP.value,
                        state="CLIP_GENERATED",
                        storage_key=clip_key,
                    )
                )
        return campaign.id


@pytest.fixture
def client(factory: sessionmaker[Session]) -> Iterator[TestClient]:
    auth._failures.clear()
    app = FastAPI()
    app.middleware("http")(auth.gate)
    app.include_router(auth.router)
    app.include_router(make.router)
    with TestClient(app, follow_redirects=False) as test_client:
        yield test_client


def _sign_in(client: TestClient, email: str) -> None:
    assert client.post("/login", data={"email": email, "password": PASSWORD}).status_code == 303


def _start(client: TestClient, body: dict[str, Any]) -> Any:
    return client.post("/make/start", json=body, headers={TOKEN_HEADER: board_token()})


def _row(client: TestClient, campaign_id: uuid.UUID) -> dict[str, Any]:
    rows = client.get("/make.json").json()["rows"]
    return next(row for row in rows if row["campaign_id"] == str(campaign_id))


# =============================================================================
# What the page lists, and the one sentence on each line
# =============================================================================


def test_each_line_says_where_its_video_is(
    client: TestClient, factory: sessionmaker[Session], people: dict[str, uuid.UUID]
) -> None:
    _pc(factory, people["sami"], online=True)
    _pc(factory, people["nour"], online=False)
    fresh = _campaign(factory, "Fresh approved")
    on_sami = _campaign(factory, "On Sami", maker_id=people["sami"], asset_state="STORED")
    on_nour = _campaign(factory, "On Nour", maker_id=people["nour"], asset_state="TRANSCRIBED")
    ready = _campaign(factory, "Ready one", asset_state="INDEXED", clip_key="clips/r.mp4")
    hidden = _campaign(factory, "Not approved, no footage", state="DISCOVERED")
    _sign_in(client, BOSS)

    listed = {row["campaign_id"] for row in client.get("/make.json").json()["rows"]}

    assert str(hidden) not in listed
    assert _row(client, fresh)["says"] == "Not started"
    assert _row(client, on_sami)["says"] == "On Sami's PC: transcribing the footage"
    assert _row(client, on_nour)["says"] == "Waiting: Nour's PC is offline"
    assert _row(client, ready)["says"].startswith("Ready - watch")


def test_a_maker_sees_what_is_free_and_what_is_his_not_another_makers(
    client: TestClient, factory: sessionmaker[Session], people: dict[str, uuid.UUID]
) -> None:
    free = _campaign(factory, "Free")
    mine = _campaign(factory, "Mine", maker_id=people["sami"], asset_state="STORED")
    nours = _campaign(factory, "Nour's", maker_id=people["nour"], asset_state="STORED")
    _sign_in(client, SAMI)

    listed = {row["campaign_id"] for row in client.get("/make.json").json()["rows"]}

    assert {str(free), str(mine)} <= listed
    assert str(nours) not in listed


def test_a_ready_clip_plays_on_the_page_through_the_dashboard(
    client: TestClient,
    factory: sessionmaker[Session],
    people: dict[str, uuid.UUID],
    storage: InMemoryStorage,
) -> None:
    """Through the dashboard, not a link to the object store: a friend reaches
    the dashboard and nothing else."""
    storage.put("clips/r.mp4", io.BytesIO(b"the finished video"), content_type="video/mp4")
    campaign = _campaign(factory, "Ready one", asset_state="INDEXED", clip_key="clips/r.mp4")
    _sign_in(client, SAMI)

    clip_id = _row(client, campaign)["clips"][0]
    page = client.get("/make").text
    video = client.get(f"/make/video/{clip_id}")

    assert f'<video controls preload="metadata" playsinline src="/make/video/{clip_id}"' in page
    assert video.status_code == 200
    assert video.content == b"the finished video"
    assert video.headers["content-type"] == "video/mp4"


# =============================================================================
# The one button
# =============================================================================


def test_a_maker_pressing_takes_the_campaign_and_queues_it(
    client: TestClient,
    factory: sessionmaker[Session],
    people: dict[str, uuid.UUID],
    sent: list[tuple[str, dict[str, Any]]],
) -> None:
    _pc(factory, people["sami"], online=True)
    campaign = _campaign(factory, "Fresh approved")
    _sign_in(client, SAMI)

    response = _start(client, {"campaign_id": str(campaign)})

    assert response.status_code == 200, response.text
    assert response.json()["queued"] is True
    assert sent == [("cros.critical.produce_campaign", {"args": [str(campaign)]})]
    with factory() as session:
        stored = session.get(Campaign, campaign)
        assert stored is not None and stored.maker_id == people["sami"]


def test_a_link_is_fetched_for_the_campaign(
    client: TestClient,
    factory: sessionmaker[Session],
    people: dict[str, uuid.UUID],
    sent: list[tuple[str, dict[str, Any]]],
) -> None:
    _pc(factory, people["sami"], online=True)
    campaign = _campaign(factory, "Footage by link", state="DISCOVERED")
    _sign_in(client, SAMI)

    drive = _start(
        client,
        {"campaign_id": str(campaign), "link": "https://drive.google.com/drive/folders/abc"},
    )
    direct = _start(client, {"campaign_id": str(campaign), "link": "https://cdn.example.com/v.mp4"})

    assert drive.status_code == 200 and direct.status_code == 200, (drive.text, direct.text)
    assert sent[0] == (
        "cros.critical.ingest_from_drive",
        {
            "kwargs": {
                "link": "https://drive.google.com/drive/folders/abc",
                "campaign_id": str(campaign),
                "note": "Make a video",
            }
        },
    )
    assert sent[1][0] == "cros.critical.advance_asset"


def test_the_boss_chooses_who_makes_it_or_makes_it_here(
    client: TestClient,
    factory: sessionmaker[Session],
    people: dict[str, uuid.UUID],
    sent: list[tuple[str, dict[str, Any]]],
) -> None:
    _pc(factory, people["nour"], online=True)
    for_nour = _campaign(factory, "For Nour")
    here = _campaign(factory, "Here", maker_id=people["sami"])
    _sign_in(client, BOSS)

    assert (
        _start(client, {"campaign_id": str(for_nour), "maker_id": str(people["nour"])}).status_code
        == 200
    )
    assert _start(client, {"campaign_id": str(here), "maker_id": None}).status_code == 200

    with factory() as session:
        assert session.get(Campaign, for_nour).maker_id == people["nour"]  # type: ignore[union-attr]
        assert session.get(Campaign, here).maker_id is None  # type: ignore[union-attr]
    assert len(sent) == 2


def test_an_offline_pc_is_refused_with_a_sentence_and_nothing_changes(
    client: TestClient,
    factory: sessionmaker[Session],
    people: dict[str, uuid.UUID],
    sent: list[tuple[str, dict[str, Any]]],
) -> None:
    _pc(factory, people["sami"], online=False)
    campaign = _campaign(factory, "Fresh approved")
    _sign_in(client, SAMI)

    response = _start(client, {"campaign_id": str(campaign)})

    assert response.status_code == 409
    assert "Your PC is offline" in response.json()["detail"]
    assert sent == []
    with factory() as session:
        assert session.get(Campaign, campaign).maker_id is None  # type: ignore[union-attr]


def test_nothing_to_make_is_said_rather_than_queued(
    client: TestClient,
    factory: sessionmaker[Session],
    people: dict[str, uuid.UUID],
    sent: list[tuple[str, dict[str, Any]]],
) -> None:
    _pc(factory, people["sami"], online=True)
    campaign = _campaign(factory, "Not approved, no footage", state="DISCOVERED")
    _sign_in(client, SAMI)

    response = _start(client, {"campaign_id": str(campaign)})

    assert response.status_code == 409
    assert "Paste a video link" in response.json()["detail"]
    assert sent == []


def test_a_campaign_approved_on_the_card_while_parked_is_listed_and_waits_for_the_gates(
    client: TestClient,
    factory: sessionmaker[Session],
    people: dict[str, uuid.UUID],
    sent: list[tuple[str, dict[str, Any]]],
) -> None:
    """Operator, 2026-11-30: Approve starts the video. A parked card's press
    sends the brief back through the gates first, and the line says so."""
    _pc(factory, people["sami"], online=True)
    parked = _campaign(factory, "Parked, approved", state="REVIEW_REQUIRED")
    production_tasks.record_operator_approval(parked, actor=Actor.human("111"))
    _sign_in(client, SAMI)

    assert _row(client, parked)["approved"] is True
    response = _start(client, {"campaign_id": str(parked)})

    assert response.status_code == 409
    assert "gates are reading the brief again" in response.json()["detail"]
    assert sent == []


def test_once_the_gates_read_it_again_the_button_produces_it(
    client: TestClient,
    factory: sessionmaker[Session],
    people: dict[str, uuid.UUID],
    sent: list[tuple[str, dict[str, Any]]],
) -> None:
    _pc(factory, people["sami"], online=True)
    parked = _campaign(factory, "Parked, approved, read", state="REVIEW_REQUIRED")
    production_tasks.record_operator_approval(parked, actor=Actor.human("111"))
    with factory.begin() as session:
        audit_log.record(
            session,
            event_type=EventType.RISK_REVIEWED,
            entity_type=EntityType.CAMPAIGN,
            entity_id=parked,
            actor=Actor.system("tests"),
            reason="HIGH (NO_DATA confidence): Target platform is outside the brief.",
        )
    _sign_in(client, SAMI)

    response = _start(client, {"campaign_id": str(parked)})

    assert response.status_code == 200
    assert sent == [("cros.critical.produce_campaign", {"args": [str(parked)]})]


def test_a_maker_cannot_take_another_makers_campaign(
    client: TestClient,
    factory: sessionmaker[Session],
    people: dict[str, uuid.UUID],
    sent: list[tuple[str, dict[str, Any]]],
) -> None:
    _pc(factory, people["sami"], online=True)
    nours = _campaign(factory, "Nour's", maker_id=people["nour"])
    _sign_in(client, SAMI)

    response = _start(client, {"campaign_id": str(nours)})

    assert response.status_code == 403
    assert sent == []


def test_a_press_without_the_page_token_is_refused(
    client: TestClient, factory: sessionmaker[Session], people: dict[str, uuid.UUID]
) -> None:
    campaign = _campaign(factory, "Fresh approved")
    _sign_in(client, SAMI)

    assert client.post("/make/start", json={"campaign_id": str(campaign)}).status_code == 403
