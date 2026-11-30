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
from cros.core.domain.events import Actor, EntityType, EventType
from cros.core.risk import RISK_CLEARANCE_SCOPE
from cros.infrastructure.postgres import session as session_module
from cros.infrastructure.postgres.audit import audit_log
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
    brief: str = "",
    reason: str = "set up by a test",
) -> uuid.UUID:
    with factory.begin() as session:
        campaign = Campaign(
            source="test-source",
            external_id=f"ext-{uuid.uuid4().hex[:12]}",
            title="Production test campaign",
            raw_brief=f"brief {uuid.uuid4().hex} {brief}",
            content_hash=uuid.uuid4().hex * 2,
            state=state,
            state_reason=reason,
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

    def test_a_drive_link_in_the_brief_text_is_fetched_too(
        self,
        queued: list[tuple[str, dict[str, Any]]],
        factory: sessionmaker[Session],
        created: list[uuid.UUID],
    ) -> None:
        """Four real briefs carry their footage folder in the description and
        not under the reference materials (counted 2026-11-30)."""
        campaign_id = _campaign(
            factory,
            created,
            state=CampaignState.MANUAL_JOIN_REQUIRED,
            materials=[["Google Docs", DOC]],
            brief=f"Footage here: {FOLDER}. Clip the best parts.",
        )

        production_tasks.produce_campaign(campaign_id)

        assert queued == [
            (
                "cros.critical.ingest_from_drive",
                {"kwargs": {"link": FOLDER, "campaign_id": str(campaign_id), "note": ""}},
            )
        ]

    def test_a_brief_whose_files_open_once_joined_says_to_join_first(
        self,
        queued: list[tuple[str, dict[str, Any]]],
        factory: sessionmaker[Session],
        created: list[uuid.UUID],
    ) -> None:
        """ "German Captions", 2026-11-30: "Reference materials 4 files Visible
        once you join". The sentence names the join and the page for the link."""
        campaign_id = _campaign(
            factory,
            created,
            state=CampaignState.MANUAL_JOIN_REQUIRED,
            brief="Reference materials 4 files Visible once you join Join to unlock 4 files",
        )

        production_tasks.produce_campaign(campaign_id)

        reason = str(_row(factory, campaign_id).state_reason)
        assert "once you join" in reason
        assert "Make a video page" in reason
        assert queued == []


def _gates_read_it(factory: sessionmaker[Session], campaign_id: uuid.UUID) -> None:
    """What the walk leaves once the ethical and legal gates let it through."""
    with factory.begin() as session:
        audit_log.record(
            session,
            event_type=EventType.RISK_REVIEWED,
            entity_type=EntityType.CAMPAIGN,
            entity_id=campaign_id,
            actor=Actor.system("tests"),
            reason="HIGH (NO_DATA confidence): Target platform is outside the brief.",
        )


PARKED_ON_PLATFORM = "HIGH (NO_DATA confidence): Target platform is outside the brief."


class TestTheVideoDoesNotWaitForThePostingGates:
    """Operator, 2026-11-30: *"lorsque j'appuie sur approuve il commence a faire
    le decoupage montage tout il telecharge la video il fait tout"*. Measured
    the same morning: Approve on "German Captions" was noted, the gates ran
    again, and the risk gate parked it on the platform - nothing downloaded."""

    def test_a_parked_campaign_approved_on_the_card_is_produced_once_the_gates_read_it(
        self,
        queued: list[tuple[str, dict[str, Any]]],
        factory: sessionmaker[Session],
        created: list[uuid.UUID],
    ) -> None:
        campaign_id = _campaign(
            factory,
            created,
            state=CampaignState.REVIEW_REQUIRED,
            materials=[["Footage", FOLDER]],
            reason=PARKED_ON_PLATFORM,
        )
        production_tasks.record_operator_approval(campaign_id, actor=OPERATOR)
        _gates_read_it(factory, campaign_id)

        assert production_tasks.produce_if_approved(campaign_id) is True
        assert queued == [("cros.critical.produce_campaign", {"args": [str(campaign_id)]})]

        queued.clear()
        result = production_tasks.produce_campaign(campaign_id)

        assert result["queued"] == 1
        assert queued[0][0] == "cros.critical.ingest_from_drive"
        row = _row(factory, campaign_id)
        assert row.state == CampaignState.REVIEW_REQUIRED  # the state machine is not bent
        assert str(row.state_reason).startswith("Approved. Making the clips")
        # What still stands before a post stays on the card.
        assert f"Before posting: {PARKED_ON_PLATFORM}" in str(row.state_reason)

    def test_before_the_gates_have_read_it_again_nothing_is_made(
        self,
        queued: list[tuple[str, dict[str, Any]]],
        factory: sessionmaker[Session],
        created: list[uuid.UUID],
    ) -> None:
        """The press sends it back through the ethical and legal gates first."""
        campaign_id = _campaign(
            factory, created, state=CampaignState.REVIEW_REQUIRED, materials=[["Footage", FOLDER]]
        )
        _gates_read_it(factory, campaign_id)  # an old reading, before the press
        production_tasks.record_operator_approval(campaign_id, actor=OPERATOR)

        assert production_tasks.produce_if_approved(campaign_id) is False
        with pytest.raises(Exception, match="approved"):
            production_tasks.produce_campaign(campaign_id)
        assert queued == []

    def test_an_ethical_rejection_is_never_produced(
        self,
        queued: list[tuple[str, dict[str, Any]]],
        factory: sessionmaker[Session],
        created: list[uuid.UUID],
    ) -> None:
        campaign_id = _campaign(
            factory, created, state=CampaignState.REJECTED_ETHICAL, materials=[["Footage", FOLDER]]
        )
        production_tasks.record_operator_approval(campaign_id, actor=OPERATOR)
        _gates_read_it(factory, campaign_id)

        assert production_tasks.produce_if_approved(campaign_id) is False
        with pytest.raises(Exception, match="approved"):
            production_tasks.produce_campaign(campaign_id)
        assert queued == []

    def test_without_a_press_a_parked_campaign_is_not_produced(
        self,
        queued: list[tuple[str, dict[str, Any]]],
        factory: sessionmaker[Session],
        created: list[uuid.UUID],
    ) -> None:
        campaign_id = _campaign(
            factory, created, state=CampaignState.REVIEW_REQUIRED, materials=[["Footage", FOLDER]]
        )
        _gates_read_it(factory, campaign_id)

        assert production_tasks.produce_if_approved(campaign_id) is False
        assert queued == []

    def test_an_approved_campaign_is_left_to_the_approval_path(
        self,
        queued: list[tuple[str, dict[str, Any]]],
        factory: sessionmaker[Session],
        created: list[uuid.UUID],
    ) -> None:
        """At the manual join the approval itself queued production; a second
        queueing here would be a second download racing the first."""
        campaign_id = _campaign(
            factory,
            created,
            state=CampaignState.MANUAL_JOIN_REQUIRED,
            materials=[["Footage", FOLDER]],
        )

        assert production_tasks.produce_if_approved(campaign_id) is False
        assert queued == []
