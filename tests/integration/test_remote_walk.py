"""A maker's footage is transcribed and measured on his PC, end to end.

The asset walks the real pipeline against the test database. The worker's
adapters here are routed ones whose local half refuses to run, so a walk that
reached INDEXED can only have done its media work through ``agent_calls`` - and
a thread plays the maker's PC, answering each call with the fakes a PC's own
adapters would be.
"""

from __future__ import annotations

import threading
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import Engine, delete, select
from sqlalchemy.orm import Session, sessionmaker

from cros.agent import wire
from cros.core.domain.enums import AssetState, CostCategory
from cros.core.errors import CrosError
from cros.core.ports.transcription import TranscriptSegment
from cros.core.ports.usage import ProviderCall, Usage
from cros.core.render.dynamics import LoudnessEnvelope
from cros.infrastructure.fakes import FakeMediaFetcher, FakeTranscriptionClient, InMemoryStorage
from cros.infrastructure.postgres import agent_calls, agents, users
from cros.infrastructure.postgres import session as session_module
from cros.infrastructure.postgres.kill_switch import PostgresKillSwitch
from cros.infrastructure.postgres.models import Agent, AgentCall, Asset, Campaign, Cost, User
from cros.infrastructure.remote import routing
from cros.infrastructure.remote.adapters import (
    RemoteLoudnessProbe,
    RemoteTranscriber,
    RoutedLoudnessProbe,
    RoutedTranscriber,
)
from cros.infrastructure.workers import asset_tasks, guards, pipeline

URL = "https://media.example.com/maker.mp4"
PAYLOAD = b"\x00\x00\x00 ftypmp42" + b"maker footage" * 100
MAKER = "sami@remote-walk-test.invalid"
SPEECH = (
    "Welcome back to the show.",
    "Today we are talking about focus.",
    "Most people think focus is about willpower.",
    "It is not about willpower at all.",
    "It is about removing what interrupts you.",
    "Let me give you a concrete example.",
    "Last year I turned off every notification.",
    "The first week of that was awful.",
    "By the third week I got far more done.",
    "That is the entire trick.",
)


def _segments() -> tuple[TranscriptSegment, ...]:
    out, cursor = [], 0.0
    for index, text in enumerate(SPEECH):
        out.append(TranscriptSegment(cursor, cursor + 4.0, text, 0.92))
        cursor += 4.0 + (0.5 if index % 3 == 2 else 0.05)
    return tuple(out)


class Refuses:
    """The worker's own adapter: running it here would be the defect."""

    model_id = probe_id = "local"

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"the worker ran {name} itself instead of the maker's PC")


class LoudPc:
    """A PC's loudness probe: speech-level, so the transcript detector is chosen."""

    probe_id = "fake-loudness"

    def envelope(
        self, storage_key: str, *, start_s: Decimal, end_s: Decimal
    ) -> ProviderCall[LoudnessEnvelope]:
        windows = int((end_s - start_s) / Decimal("0.5"))
        return ProviderCall(
            result=LoudnessEnvelope(
                levels=tuple(Decimal("-18") for _ in range(windows)),
                start_s=start_s,
                window_s=Decimal("0.5"),
            ),
            usage=Usage.free("fake-loudness", CostCategory.OTHER),
        )


class FakePc(threading.Thread):
    """Plays the maker's PC: takes his calls and answers them with fakes."""

    def __init__(self, factory: sessionmaker[Session], agent_id: uuid.UUID) -> None:
        super().__init__(daemon=True)
        self.factory = factory
        self.agent_id = agent_id
        self.stop = threading.Event()
        self.kinds: list[str] = []
        self.ports: dict[str, Any] = {
            wire.TRANSCRIBE: FakeTranscriptionClient(segments=_segments()).transcribe,
            wire.LOUDNESS: LoudPc().envelope,
        }

    def run(self) -> None:
        while not self.stop.is_set():
            with self.factory.begin() as session:
                call = agent_calls.claim_next(session, self.agent_id)
                taken = None if call is None else (call.id, call.kind, call.request)
            if taken is None:
                self.stop.wait(0.05)
                continue
            call_id, kind, request = taken
            self.kinds.append(kind)
            try:
                result = wire.encode_result(
                    kind, self.ports[kind](**wire.decode_request(kind, request))
                )
                error = None
            except CrosError as exc:
                result, error = None, str(exc)
            with self.factory.begin() as session:
                agent_calls.finish(
                    session, call_id, agent_id=self.agent_id, result=result, error=error
                )


@pytest.fixture
def factory(db_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> Iterator[sessionmaker[Session]]:
    made = sessionmaker(bind=db_engine, expire_on_commit=False, future=True)
    monkeypatch.setattr(session_module, "_engine", db_engine)
    monkeypatch.setattr(session_module, "_session_factory", made)
    guards.set_kill_switch(PostgresKillSwitch(session_factory=made))
    asset_tasks.configure_content(
        storage=InMemoryStorage(),
        fetcher=FakeMediaFetcher().register(URL, PAYLOAD),
        transcriber=RoutedTranscriber(Refuses(), RemoteTranscriber()),
        loudness=RoutedLoudnessProbe(Refuses(), RemoteLoudnessProbe()),
    )
    yield made
    guards.set_kill_switch(None)
    asset_tasks.reset_content()


@pytest.fixture
def maker_campaign(factory: sessionmaker[Session]) -> Iterator[dict[str, Any]]:
    """Sami, his PC, and a campaign he makes the videos of."""
    with factory.begin() as session:
        session.execute(delete(User).where(User.email == MAKER))
    with factory.begin() as session:
        sami = users.add(
            session, email=MAKER, display_name="Sami", role=users.MAKER, password="a" * 20
        )
        agent, _ = agents.create(session, user_id=sami.user_id, name="Sami's PC")
        campaign = Campaign(
            source="test-source",
            external_id=f"ext-{uuid.uuid4().hex[:12]}",
            title="Made on Sami's PC",
            raw_brief="Clip this.",
            content_hash=uuid.uuid4().hex,
            state="DISCOVERED",
            discovered_at=datetime.now(UTC),
            maker_id=sami.user_id,
        )
        session.add(campaign)
        session.flush()
        made = {"agent_id": agent.id, "campaign_id": campaign.id, "assets": []}
    yield made
    with factory.begin() as session:
        if made["assets"]:
            session.execute(delete(Cost).where(Cost.asset_id.in_(made["assets"])))
            session.execute(delete(Asset).where(Asset.id.in_(made["assets"])))
        session.execute(delete(Campaign).where(Campaign.id == made["campaign_id"]))
        session.execute(delete(User).where(User.email == MAKER))


def _stored_asset(made: dict[str, Any]) -> uuid.UUID:
    asset_id = asset_tasks.register_asset(
        media_type="video/mp4", source_url=URL, campaign_id=made["campaign_id"]
    )
    made["assets"].append(asset_id)
    return asset_id


def _walk(asset_id: uuid.UUID) -> pipeline.Walk:
    binding = routing.binding_for_task("cros.critical.advance_asset", [str(asset_id)], {})
    with routing.bound(binding):
        return pipeline.advance_asset(asset_id)


def test_a_makers_task_is_routed_to_the_remote_queue(
    factory: sessionmaker[Session], maker_campaign: dict[str, Any]
) -> None:
    asset_id = _stored_asset(maker_campaign)

    assert routing.route_task("cros.critical.advance_asset", [str(asset_id)], {}) == {
        "queue": routing.REMOTE_QUEUE
    }
    assert routing.route_task("cros.critical.parse_campaign", [str(asset_id)], {}) is None


def test_the_walk_runs_on_the_makers_pc(
    factory: sessionmaker[Session], maker_campaign: dict[str, Any]
) -> None:
    with factory.begin() as session:
        pc = session.get(Agent, maker_campaign["agent_id"])
        assert pc is not None
        agents.touch(session, pc, capabilities={})
    asset_id = _stored_asset(maker_campaign)
    the_pc = FakePc(factory, maker_campaign["agent_id"])
    the_pc.start()
    try:
        walk = _walk(asset_id)
    finally:
        the_pc.stop.set()
        the_pc.join(timeout=5)

    assert walk.error is None, walk.error
    assert walk.finished_in == AssetState.INDEXED.value
    assert wire.TRANSCRIBE in the_pc.kinds and wire.LOUDNESS in the_pc.kinds
    with factory() as session:
        states = session.scalars(
            select(AgentCall.state).where(AgentCall.agent_id == maker_campaign["agent_id"])
        ).all()
    assert states and set(states) == {"done"}


def test_with_the_makers_pc_offline_the_asset_waits_and_says_whose_pc(
    factory: sessionmaker[Session], maker_campaign: dict[str, Any]
) -> None:
    asset_id = _stored_asset(maker_campaign)

    walk = _walk(asset_id)

    assert walk.finished_in == AssetState.STORED.value
    assert walk.error is not None and "Sami's PC is offline" in walk.error
    with factory() as session:
        assert (
            session.scalars(
                select(AgentCall).where(AgentCall.agent_id == maker_campaign["agent_id"])
            ).all()
            == []
        ), "nothing was queued for a PC that is not there"
