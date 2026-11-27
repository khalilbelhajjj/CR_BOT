"""The maker role, a campaign's maker, and the rows a friend's PC lives in.

Against PostgreSQL, because the role is enforced twice - by ``users.ROLES``
and by the table's CHECK - and a role the code accepts and the database
refuses would only show up here.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy.orm import Session

from cros.core.errors import CrosError
from cros.infrastructure.postgres import users
from cros.infrastructure.postgres.models import Agent, AgentCall, Campaign

PASSWORD = "a long enough password"


def _campaign(session: Session) -> Campaign:
    campaign = Campaign(
        source="test",
        external_id=f"maker-{uuid.uuid4()}",
        title="A campaign a friend makes",
        raw_brief="brief",
        content_hash=uuid.uuid4().hex + uuid.uuid4().hex,
        state="DISCOVERED",
        discovered_at=datetime.now(UTC),
    )
    session.add(campaign)
    session.flush()
    return campaign


def test_maker_role_can_be_added(db_session: Session) -> None:
    made = users.add(
        db_session,
        email="maker@agents-test.invalid",
        display_name="Sami",
        role=users.MAKER,
        password=PASSWORD,
    )
    db_session.flush()

    assert made.role == "maker"
    assert made.is_maker
    assert not made.is_admin


def test_unknown_role_refused(db_session: Session) -> None:
    with pytest.raises(CrosError):
        users.add(
            db_session,
            email="boss@agents-test.invalid",
            display_name="Nobody",
            role="boss",
            password=PASSWORD,
        )


def test_campaign_maker_and_agent_rows_round_trip(db_session: Session) -> None:
    maker = users.add(
        db_session,
        email="pc-owner@agents-test.invalid",
        display_name="Sami",
        role=users.MAKER,
        password=PASSWORD,
    )
    campaign = _campaign(db_session)
    campaign.maker_id = maker.user_id
    agent = Agent(user_id=maker.user_id, name="Sami's PC", key_sha256="ab" * 32, capabilities={})
    db_session.add(agent)
    db_session.flush()
    call = AgentCall(agent_id=agent.id, kind="probe", request={"storage_key": "k"}, lease_s=300)
    db_session.add(call)
    db_session.flush()
    db_session.expire_all()

    assert db_session.get(Campaign, campaign.id).maker_id == maker.user_id  # type: ignore[union-attr]
    stored = db_session.get(AgentCall, call.id)
    assert stored is not None
    assert stored.state == "queued"
    assert stored.agent_id == agent.id
    assert stored.request == {"storage_key": "k"}
    assert stored.result is None
    assert db_session.get(Agent, agent.id).revoked_at is None  # type: ignore[union-attr]
