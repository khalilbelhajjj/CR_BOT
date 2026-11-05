"""An Approve becomes clips, against PostgreSQL.

Operator decision, 2026-11-05: *"si j'approuve une campagne il prend pas
l'action et fais le video dans le site"*. Measured on the live rows, an Approve
on a parked card re-ran the gates and the risk gate parked it again on the
clauses, and an approval that did get through stopped at the manual join with
nothing producing. So the click is the reading of the rules: it is carried to
where the gates finish, it lifts the clause factor, and production starts.
What it never lifts is an ethical REJECT - those campaigns do not reach
``RECOMMENDED`` - and the originality gate on the clip.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import Engine, delete, select
from sqlalchemy.orm import Session, sessionmaker

from cros.campaign.discovery.site_source import MATERIALS
from cros.core.domain.enums import AssetState, CampaignState
from cros.core.domain.events import Actor, EventType
from cros.core.risk import RISK_CLEARANCE_SCOPE
from cros.infrastructure.postgres import session as session_module
from cros.infrastructure.postgres.ethical_reviews import gate_clearance_store
from cros.infrastructure.postgres.kill_switch import PostgresKillSwitch
from cros.infrastructure.postgres.models import Asset, Campaign, Event
from cros.infrastructure.workers import guards, production_tasks

pytestmark = pytest.mark.integration

NOW = datetime(2026, 11, 5, 12, 0, tzinfo=UTC)
OPERATOR = Actor.human("111")
FOLDER = "https://drive.google.com/drive/folders/1AbCdEfGhIjKlMnOpQrStUvWxYz012345"
DOC = "https://docs.google.com/document/d/1lFtp9XxhvNDmKZcNU88QPr-nXE8AX32bs8D/edit"


@pytest.fixture
def factory(db_engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=db_engine, expire_on_commit=False, future=True)


@pytest.fixture
def queued(
    db_engine: Engine, factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> Iterator[list[tuple[str, dict[str, Any]]]]:
    monkeypatch.setattr(session_module, "_engine", db_engine)
    monkeypatch.setattr(session_module, "_session_factory", factory)
    switch = PostgresKillSwitch(session_factory=factory)
    guards.set_kill_switch(switch)
    switch.deactivate(reason="test setup", actor="tests")

    sent: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        production_tasks, "_queue", lambda name, **kwargs: sent.append((name, kwargs))
    )
    yield sent
    guards.set_kill_switch(None)


@pytest.fixture
def created(factory: sessionmaker[Session]) -> Iterator[list[uuid.UUID]]:
    ids: list[uuid.UUID] = []
    yield ids
    with factory.begin() as session:
        session.execute(delete(Asset).where(Asset.campaign_id.in_(ids)))
        session.execute(delete(Campaign).where(Campaign.id.in_(ids)))


def _campaign(
    factory: sessionmaker[Session],
    created: list[uuid.UUID],
    *,
    state: str,
    materials: list[list[str]] | None = None,
) -> uuid.UUID:
    with factory.begin() as session:
        campaign = Campaign(
            source="test-source",
            external_id=f"ext-{uuid.uuid4().hex[:12]}",
            title="Production test campaign",
            raw_brief=f"brief {uuid.uuid4().hex}",
            content_hash=uuid.uuid4().hex * 2,
            state=state,
            state_reason="set up by a test",
            discovered_at=NOW,
            extra={MATERIALS: materials or []},
        )
        session.add(campaign)
        session.flush()
        created.append(campaign.id)
        return campaign.id


def _row(factory: sessionmaker[Session], campaign_id: uuid.UUID) -> Campaign:
    with factory() as session:
        campaign = session.get(Campaign, campaign_id)
        assert campaign is not None
        return campaign


def _events(factory: sessionmaker[Session], campaign_id: uuid.UUID) -> list[tuple[str, str]]:
    with factory() as session:
        return [
            (str(row.event_type), str(row.actor))
            for row in session.execute(
                select(Event).where(Event.entity_id == campaign_id).order_by(Event.occurred_at)
            ).scalars()
        ]


class TestTheApprovalIsCarried:
    def test_it_lifts_the_clause_factor_before_the_risk_gate_has_run(
        self,
        queued: list[tuple[str, dict[str, Any]]],
        factory: sessionmaker[Session],
        created: list[uuid.UUID],
    ) -> None:
        """ "Join Kick Clipping Campaign", 2026-10-22: the Approve released the
        ethical flag, the gates ran, and the risk gate parked it on its clauses
        - a factor nobody could release, because it had not been raised yet."""
        campaign_id = _campaign(factory, created, state=CampaignState.ETHICAL_REVIEW)

        production_tasks.record_operator_approval(campaign_id, actor=OPERATOR)

        content_hash = _row(factory, campaign_id).content_hash
        with factory() as session:
            assert "risk:unparsed_clauses" in gate_clearance_store.categories_for(
                session,
                campaign_id=campaign_id,
                content_hash=content_hash,
                policy_version=RISK_CLEARANCE_SCOPE,
            )
        assert (EventType.OPERATOR_APPROVAL_NOTED.value, "HUMAN:111") in _events(
            factory, campaign_id
        )

    def test_a_recommended_campaign_with_the_approval_on_file_is_approved_by_that_person(
        self,
        queued: list[tuple[str, dict[str, Any]]],
        factory: sessionmaker[Session],
        created: list[uuid.UUID],
    ) -> None:
        campaign_id = _campaign(factory, created, state=CampaignState.RECOMMENDED)
        production_tasks.record_operator_approval(campaign_id, actor=OPERATOR)

        assert production_tasks.honour_operator_approval(campaign_id) is True

        assert _row(factory, campaign_id).state == CampaignState.MANUAL_JOIN_REQUIRED
        assert (EventType.CAMPAIGN_APPROVED.value, "HUMAN:111") in _events(factory, campaign_id)
        assert queued == [("cros.critical.produce_campaign", {"args": [str(campaign_id)]})]

    def test_without_an_approval_a_recommended_campaign_waits_for_a_person(
        self,
        queued: list[tuple[str, dict[str, Any]]],
        factory: sessionmaker[Session],
        created: list[uuid.UUID],
    ) -> None:
        campaign_id = _campaign(factory, created, state=CampaignState.RECOMMENDED)

        assert production_tasks.honour_operator_approval(campaign_id) is False

        assert _row(factory, campaign_id).state == CampaignState.RECOMMENDED
        assert queued == []

    def test_an_approval_of_other_words_does_not_count(
        self,
        queued: list[tuple[str, dict[str, Any]]],
        factory: sessionmaker[Session],
        created: list[uuid.UUID],
    ) -> None:
        """The operator read a brief. An edited brief is words nobody read."""
        campaign_id = _campaign(factory, created, state=CampaignState.RECOMMENDED)
        production_tasks.record_operator_approval(campaign_id, actor=OPERATOR)
        with factory.begin() as session:
            campaign = session.get(Campaign, campaign_id)
            assert campaign is not None
            campaign.content_hash = uuid.uuid4().hex * 2

        assert production_tasks.honour_operator_approval(campaign_id) is False
        assert _row(factory, campaign_id).state == CampaignState.RECOMMENDED


class TestProduction:
    def test_a_drive_folder_in_the_materials_is_queued_for_the_campaign(
        self,
        queued: list[tuple[str, dict[str, Any]]],
        factory: sessionmaker[Session],
        created: list[uuid.UUID],
    ) -> None:
        campaign_id = _campaign(
            factory,
            created,
            state=CampaignState.MANUAL_JOIN_REQUIRED,
            materials=[["Google Docs", DOC], ["Footage", FOLDER]],
        )

        result = production_tasks.produce_campaign(campaign_id)

        assert result["queued"] == 1
        assert queued == [
            (
                "cros.critical.ingest_from_drive",
                {"kwargs": {"link": FOLDER, "campaign_id": str(campaign_id), "note": ""}},
            )
        ]
        assert "Clips page" in str(_row(factory, campaign_id).state_reason)
        assert EventType.PRODUCTION_STARTED.value in [e for e, _ in _events(factory, campaign_id)]

    def test_footage_already_attached_is_walked_rather_than_fetched_again(
        self,
        queued: list[tuple[str, dict[str, Any]]],
        factory: sessionmaker[Session],
        created: list[uuid.UUID],
    ) -> None:
        campaign_id = _campaign(factory, created, state=CampaignState.MANUAL_JOIN_REQUIRED)
        with factory.begin() as session:
            asset = Asset(
                campaign_id=campaign_id,
                media_type="video/mp4",
                state=AssetState.STORED,
                state_reason="set up by a test",
            )
            session.add(asset)
            session.flush()
            asset_id = asset.id

        production_tasks.produce_campaign(campaign_id)

        assert queued == [("cros.critical.advance_asset", {"args": [str(asset_id)]})]

    def test_no_footage_says_where_to_put_it(
        self,
        queued: list[tuple[str, dict[str, Any]]],
        factory: sessionmaker[Session],
        created: list[uuid.UUID],
    ) -> None:
        """A Google Doc is the rules, not the footage. Saying nothing here is
        the dead button again, so the card names the page that takes a video."""
        campaign_id = _campaign(
            factory,
            created,
            state=CampaignState.MANUAL_JOIN_REQUIRED,
            materials=[["Google Docs", DOC]],
        )

        result = production_tasks.produce_campaign(campaign_id)

        assert result["queued"] == 0
        assert queued == []
        assert "Montage page" in str(_row(factory, campaign_id).state_reason)

    def test_it_runs_once(
        self,
        queued: list[tuple[str, dict[str, Any]]],
        factory: sessionmaker[Session],
        created: list[uuid.UUID],
    ) -> None:
        campaign_id = _campaign(
            factory,
            created,
            state=CampaignState.MANUAL_JOIN_REQUIRED,
            materials=[["Footage", FOLDER]],
        )
        production_tasks.produce_campaign(campaign_id)

        second = production_tasks.produce_campaign(campaign_id)

        assert second["queued"] == 0
        assert len(queued) == 1

    def test_a_campaign_nobody_approved_is_not_produced(
        self,
        queued: list[tuple[str, dict[str, Any]]],
        factory: sessionmaker[Session],
        created: list[uuid.UUID],
    ) -> None:
        campaign_id = _campaign(
            factory, created, state=CampaignState.RECOMMENDED, materials=[["Footage", FOLDER]]
        )

        with pytest.raises(Exception, match="approved"):
            production_tasks.produce_campaign(campaign_id)
        assert queued == []
