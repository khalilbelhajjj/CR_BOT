"""The montage routes against a real database, with the broker stubbed out.

What can only be tested here is the half the unit file cannot reach: that the
*routes* refuse. Three refusals matter, and each one is a failure mode the
operator would read as "the button does nothing":

* **no header is a 403.** The page is served with a token and the mutating
  routes demand it, for the reason the board's do: loopback stops a stranger
  and does not stop the operator's own browser being aimed at us by somebody
  else's tab.
* **a stale button is a sentence, not a status code.** A tab open since before
  the asset moved must be told what happened, in a 200 - an HTTP error becomes a
  red toast with no content in it.
* **what is dispatched is asserted, not assumed.** A route that returns
  ``queued: true`` having sent the wrong task name, or no task at all, is the
  exact defect this page exists to stop.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, delete
from sqlalchemy.orm import Session, sessionmaker

from cros.api import montage as montage_api
from cros.core.domain.enums import AssetState, ClipState, ContentType
from cros.infrastructure.postgres import session as session_module
from cros.infrastructure.postgres.models import Asset, Campaign, Clip

pytestmark = pytest.mark.integration

OPERATOR = 4242


@pytest.fixture
def factory(db_engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=db_engine, expire_on_commit=False, future=True)


@pytest.fixture
def wired(
    db_engine: Engine, factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The routes commit for real, so they cannot use the rollback session."""
    monkeypatch.setattr(session_module, "_engine", db_engine)
    monkeypatch.setattr(session_module, "_session_factory", factory)


@pytest.fixture
def cleanup(factory: sessionmaker[Session]) -> Iterator[list[uuid.UUID]]:
    created: list[uuid.UUID] = []
    yield created
    session = factory()
    try:
        if created:
            session.execute(delete(Clip).where(Clip.asset_id.in_(created)))
            session.execute(delete(Asset).where(Asset.id.in_(created)))
        session.commit()
    finally:
        session.close()


class _Broker:
    """Every task the route asked for, and nothing sent anywhere."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def send_task(self, name: str, args: Any = None, kwargs: Any = None) -> None:
        self.sent.append((name, tuple(args or ()), dict(kwargs or {})))


@pytest.fixture
def broker(monkeypatch: pytest.MonkeyPatch) -> _Broker:
    from cros.infrastructure.workers import celery_app as celery_module

    stub = _Broker()
    monkeypatch.setattr(celery_module.celery_app, "send_task", stub.send_task)
    return stub


@pytest.fixture
def client(wired: None, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    from cros.api import board as board_api

    monkeypatch.setattr(board_api, "board_user_id", lambda *_a, **_k: OPERATOR)
    app = FastAPI()
    app.include_router(montage_api.router)
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def token() -> str:
    from cros.api.board import board_token

    return board_token()


def _asset(
    session: Session,
    *,
    state: str,
    source_url: str | None = None,
    extra: dict[str, Any] | None = None,
) -> Asset:
    asset = Asset(
        id=uuid.uuid4(),
        media_type="video/mp4",
        source_url=source_url,
        state=state,
        state_changed_at=datetime.now(UTC),
        extra=extra or {},
    )
    session.add(asset)
    session.commit()
    return asset


# =============================================================================
# The header
# =============================================================================


def test_ingest_without_the_header_is_refused(client: TestClient) -> None:
    response = client.post("/montage/ingest", json={"url": "https://example.com/a.mp4"})

    assert response.status_code == 403


def test_a_step_without_the_header_is_refused(client: TestClient) -> None:
    response = client.post("/montage/step", json={"kind": "asset", "id": str(uuid.uuid4())})

    assert response.status_code == 403


# =============================================================================
# Ingest
# =============================================================================


def test_a_plain_http_url_is_refused_before_anything_is_registered(
    client: TestClient, token: str, broker: _Broker
) -> None:
    """The fetcher refuses anything but https, and a registered row with a
    source nothing will ever fetch is a card that can only be discarded."""
    response = client.post(
        "/montage/ingest",
        json={"url": "http://example.com/a.mp4"},
        headers={"X-CROS-Board": token},
    )

    assert response.status_code == 400
    assert "https" in response.json()["detail"]
    assert broker.sent == []


def test_both_a_url_and_a_drive_link_is_refused(client: TestClient, token: str) -> None:
    response = client.post(
        "/montage/ingest",
        json={"url": "https://example.com/a.mp4", "drive": "https://drive.google.com/x"},
        headers={"X-CROS-Board": token},
    )

    assert response.status_code == 400


def test_neither_a_url_nor_a_drive_link_is_refused(client: TestClient, token: str) -> None:
    response = client.post(
        "/montage/ingest", json={"note": "nothing"}, headers={"X-CROS-Board": token}
    )

    assert response.status_code == 400


def test_a_url_is_registered_and_the_walk_is_queued_for_it(
    client: TestClient,
    token: str,
    broker: _Broker,
    factory: sessionmaker[Session],
    cleanup: list[uuid.UUID],
) -> None:
    response = client.post(
        "/montage/ingest",
        json={
            "url": "https://example.com/footage.mp4",
            "template": "aixfunded-vertical",
            "note": "from the test",
        },
        headers={"X-CROS-Board": token},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["queued"] is True
    asset_id = uuid.UUID(body["asset_id"])
    cleanup.append(asset_id)

    assert broker.sent == [("cros.critical.advance_asset", (str(asset_id),), {})]

    session = factory()
    try:
        row = session.get(Asset, asset_id)
        assert row is not None
        assert row.state == AssetState.REGISTERED.value
        assert row.source_url == "https://example.com/footage.mp4"
        assert (row.extra or {})["clip_template"] == "aixfunded-vertical"
    finally:
        session.close()


def test_a_drive_link_registers_nothing_here_and_goes_as_one_task(
    client: TestClient, token: str, broker: _Broker
) -> None:
    """One link can be a folder of forty videos, so what becomes an asset is
    only known once the folder has been resolved - by the worker."""
    response = client.post(
        "/montage/ingest",
        json={"drive": "https://drive.google.com/drive/folders/abc"},
        headers={"X-CROS-Board": token},
    )

    assert response.status_code == 200
    assert response.json()["asset_id"] is None
    assert len(broker.sent) == 1
    name, _args, kwargs = broker.sent[0]
    assert name == "cros.critical.ingest_from_drive"
    assert kwargs["link"] == "https://drive.google.com/drive/folders/abc"


def test_a_campaign_id_that_is_not_a_uuid_is_refused(client: TestClient, token: str) -> None:
    response = client.post(
        "/montage/ingest",
        json={"url": "https://example.com/a.mp4", "campaign_id": "the-payments-one"},
        headers={"X-CROS-Board": token},
    )

    assert response.status_code == 400


# =============================================================================
# A step
# =============================================================================


def test_a_step_on_a_stored_asset_queues_the_walk(
    client: TestClient,
    token: str,
    broker: _Broker,
    factory: sessionmaker[Session],
    cleanup: list[uuid.UUID],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pinned, because whether a transcriber exists is a fact about the machine.

    ``_can_transcribe`` reads the installed packages, and this extra is present
    in the host venv and absent in both containers - so left unpinned this test
    asserts the environment it happens to run in rather than the route.
    """
    monkeypatch.setattr(montage_api, "_can_transcribe", lambda: True)

    session = factory()
    try:
        asset = _asset(session, state=AssetState.STORED.value)
        cleanup.append(asset.id)
    finally:
        session.close()

    response = client.post(
        "/montage/step",
        json={"kind": "asset", "id": str(asset.id)},
        headers={"X-CROS-Board": token},
    )

    assert response.status_code == 200
    assert response.json()["queued"] is True
    assert broker.sent == [("cros.critical.advance_asset", (str(asset.id),), {})]


def test_a_step_on_a_purged_asset_is_a_sentence_and_not_a_dispatch(
    client: TestClient,
    token: str,
    broker: _Broker,
    factory: sessionmaker[Session],
    cleanup: list[uuid.UUID],
) -> None:
    session = factory()
    try:
        asset = _asset(session, state=AssetState.PURGED.value)
        cleanup.append(asset.id)
    finally:
        session.close()

    response = client.post(
        "/montage/step",
        json={"kind": "asset", "id": str(asset.id)},
        headers={"X-CROS-Board": token},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["queued"] is False
    assert "media is gone" in body["message"]
    assert broker.sent == []


def test_a_step_on_an_indexed_asset_already_cut_repeats_the_planners_refusal(
    client: TestClient,
    token: str,
    broker: _Broker,
    factory: sessionmaker[Session],
    cleanup: list[uuid.UUID],
) -> None:
    """The refusal comes from ``cut_plan_for``, which is what the worker asks.

    This is the case that had no button and needed one least: an asset stays at
    ``INDEXED`` after its first clip, so the step table names a step for it for
    ever, and the sweeper had been re-asking the same no-op for days.
    """
    session = factory()
    try:
        asset = _asset(session, state=AssetState.INDEXED.value)
        cleanup.append(asset.id)
        session.add(
            Clip(
                id=uuid.uuid4(),
                asset_id=asset.id,
                content_type=ContentType.CREATIVE_CLIP.value,
                state=ClipState.VIDEO_REVIEW_REQUIRED.value,
                state_changed_at=datetime.now(UTC),
            )
        )
        session.commit()
    finally:
        session.close()

    response = client.post(
        "/montage/step",
        json={"kind": "asset", "id": str(asset.id)},
        headers={"X-CROS-Board": token},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["queued"] is False
    assert "already cut into 1 clip(s)" in body["message"]
    assert broker.sent == []


def test_a_step_on_an_asset_that_does_not_exist_is_a_404(
    client: TestClient, token: str, broker: _Broker
) -> None:
    response = client.post(
        "/montage/step",
        json={"kind": "asset", "id": str(uuid.uuid4())},
        headers={"X-CROS-Board": token},
    )

    assert response.status_code == 404
    assert broker.sent == []


def test_a_bad_kind_is_refused(client: TestClient, token: str) -> None:
    response = client.post(
        "/montage/step",
        json={"kind": "campaign", "id": str(uuid.uuid4())},
        headers={"X-CROS-Board": token},
    )

    assert response.status_code == 400


# =============================================================================
# The reads
# =============================================================================


def test_the_json_and_the_page_show_the_same_asset(
    client: TestClient,
    factory: sessionmaker[Session],
    cleanup: list[uuid.UUID],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(montage_api, "_can_transcribe", lambda: True)

    session = factory()
    try:
        asset = _asset(
            session,
            state=AssetState.STORED.value,
            source_url="https://example.com/seen.mp4",
        )
        cleanup.append(asset.id)
    finally:
        session.close()

    data = client.get("/montage.json")
    page = client.get("/montage")

    assert data.status_code == 200
    rows = {row["asset_id"]: row for row in data.json()["rows"]}
    assert str(asset.id) in rows
    assert rows[str(asset.id)]["next"]["label"] == "Transcribe it"

    assert page.status_code == 200
    assert str(asset.id) in page.text
    assert "Transcribe it" in page.text


# =============================================================================
# Letting the model cut, which is the half that produces anything good
# =============================================================================


def _campaign(session: Session, *, title: str = "A campaign") -> Campaign:
    campaign = Campaign(
        id=uuid.uuid4(),
        source="test",
        external_id=str(uuid.uuid4()),
        title=title,
        raw_brief="A brief with nothing in it that matters here.",
        content_hash=uuid.uuid4().hex,
        state="ACTIVE",
        state_changed_at=datetime.now(UTC),
        discovered_at=datetime.now(UTC),
    )
    session.add(campaign)
    session.commit()
    return campaign


def test_an_edit_without_the_header_is_refused(client: TestClient) -> None:
    response = client.post(
        "/montage/edit", json={"campaign_id": str(uuid.uuid4()), "template": "x"}
    )

    assert response.status_code == 403


def test_an_edit_naming_no_template_is_refused(client: TestClient, token: str) -> None:
    """Two templates are two different products and picking one is a decision -
    the same sentence the cut planner refuses with."""
    response = client.post(
        "/montage/edit",
        json={"campaign_id": str(uuid.uuid4())},
        headers={"X-CROS-Board": token},
    )

    assert response.status_code == 400
    assert "template" in response.json()["detail"].lower()


def test_an_edit_naming_a_template_nothing_has_is_refused(
    client: TestClient, token: str, broker: _Broker
) -> None:
    response = client.post(
        "/montage/edit",
        json={"campaign_id": str(uuid.uuid4()), "template": "not-a-template"},
        headers={"X-CROS-Board": token},
    )

    assert response.status_code == 400
    assert broker.sent == []


def test_a_campaign_with_no_transcribed_footage_gets_the_editors_own_sentence(
    client: TestClient,
    token: str,
    broker: _Broker,
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Not a 400: there is nothing wrong with the request, the footage is simply
    not ready - and the sentence that says so names the remedy."""
    monkeypatch.setattr(montage_api, "_templates", lambda _s: ("aixfunded-edit",))

    session = factory()
    try:
        campaign = _campaign(session)
    finally:
        session.close()

    response = client.post(
        "/montage/edit",
        json={"campaign_id": str(campaign.id), "template": "aixfunded-edit"},
        headers={"X-CROS-Board": token},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["queued"] is False
    assert "no transcribed footage" in body["message"]
    assert broker.sent == []

    session = factory()
    try:
        session.execute(delete(Campaign).where(Campaign.id == campaign.id))
        session.commit()
    finally:
        session.close()


def test_one_clip_goes_to_edit_campaign_and_several_go_to_edit_batch(
    client: TestClient, token: str, broker: _Broker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The two tasks are not interchangeable. ``edit_campaign`` makes one edit;
    ``edit_batch`` asks the model for an *angle* per clip first, so eight clips
    are eight different takes rather than eight variants of one."""
    monkeypatch.setattr(montage_api, "_templates", lambda _s: ("aixfunded-edit",))
    monkeypatch.setattr(montage_api, "_editable", lambda _s, _c: (3, None))
    campaign_id = str(uuid.uuid4())

    one = client.post(
        "/montage/edit",
        json={"campaign_id": campaign_id, "template": "aixfunded-edit", "count": 1},
        headers={"X-CROS-Board": token},
    )
    many = client.post(
        "/montage/edit",
        json={
            "campaign_id": campaign_id,
            "template": "aixfunded-edit",
            "count": 8,
            "seconds": 45,
        },
        headers={"X-CROS-Board": token},
    )

    assert one.status_code == 200 and one.json()["queued"] is True
    assert many.status_code == 200 and many.json()["queued"] is True

    names = [name for name, _args, _kwargs in broker.sent]
    assert names == ["cros.critical.edit_campaign", "cros.critical.edit_batch"]

    _, _, single = broker.sent[0]
    assert single == {
        "campaign_id": campaign_id,
        "template_name": "aixfunded-edit",
        "target_max_s": None,
        "angle": None,
    }
    _, _, batch = broker.sent[1]
    assert batch == {
        "campaign_id": campaign_id,
        "template_name": "aixfunded-edit",
        "count": 8,
        "target_max_s": 45,
    }


def test_a_count_outside_the_range_is_refused(
    client: TestClient, token: str, broker: _Broker, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(montage_api, "_templates", lambda _s: ("aixfunded-edit",))

    response = client.post(
        "/montage/edit",
        json={"campaign_id": str(uuid.uuid4()), "template": "aixfunded-edit", "count": 99},
        headers={"X-CROS-Board": token},
    )

    assert response.status_code == 400
    assert broker.sent == []
