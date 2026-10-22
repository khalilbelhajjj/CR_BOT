"""The sweep against a real database: what it picks up, and what stops it.

The unit tests prove the decision. What only a database shows is the half that
was never written down before: that the attempt is recorded *before* the walk,
so a step that kills its worker is spent out of budget rather than retried for
ever, and that the budget is read back from the log on the next tick.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import Engine, delete, select
from sqlalchemy.orm import Session, sessionmaker

from cros.core.clock import FrozenClock
from cros.core.config import Settings
from cros.core.domain.enums import (
    CampaignState,
    ConfidenceLevel,
    ContentType,
    SaturationLevel,
    ScoreVerdict,
)
from cros.core.domain.events import EventType
from cros.core.domain.rules_spec import PayoutModel, PayoutTerms, RulesSpec
from cros.core.economics.models import CampaignScore
from cros.core.ports.usage import Money
from cros.infrastructure.fakes import FakeBriefParser, FakeLLMClient
from cros.infrastructure.postgres import session as session_module
from cros.infrastructure.postgres.kill_switch import PostgresKillSwitch
from cros.infrastructure.postgres.models import Campaign, Cost, Event
from cros.infrastructure.postgres.scores import score_store
from cros.infrastructure.workers import campaign_tasks, guards, sweep_tasks

pytestmark = pytest.mark.integration

NOW = datetime(2026, 8, 25, 12, 0, tzinfo=UTC)

PARSED_SPEC = RulesSpec(
    advertiser="Acme",
    summary="Short vertical edits.",
    payout=PayoutTerms(model_type=PayoutModel.PER_THOUSAND_VIEWS, rate=Decimal("2")),
)


def _settings(**overrides: object) -> Settings:
    base: dict[str, object] = {
        "sweeper_enabled": True,
        "sweeper_stale_after_minutes": 15,
        "sweeper_max_attempts": 2,
        "sweeper_batch_size": 25,
    }
    return Settings(**{**base, **overrides})  # type: ignore[arg-type]


@pytest.fixture
def factory(db_engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=db_engine, expire_on_commit=False, future=True)


@pytest.fixture
def wired(
    db_engine: Engine,
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    monkeypatch.setattr(session_module, "_engine", db_engine)
    monkeypatch.setattr(session_module, "_session_factory", factory)
    switch = PostgresKillSwitch(session_factory=factory)
    guards.set_kill_switch(switch)
    switch.deactivate(reason="test setup", actor="tests")
    yield
    switch.deactivate(reason="test teardown", actor="tests")
    guards.set_kill_switch(None)
    campaign_tasks.reset_providers()


@pytest.fixture
def cleanup(factory: sessionmaker[Session]) -> Iterator[list[uuid.UUID]]:
    created: list[uuid.UUID] = []
    yield created

    session = factory()
    try:
        if created:
            session.execute(delete(Cost).where(Cost.campaign_id.in_(created)))
            session.execute(delete(Campaign).where(Campaign.id.in_(created)))
        session.commit()
    finally:
        session.close()


def _campaign(
    factory: sessionmaker[Session],
    created: list[uuid.UUID],
    *,
    state: str,
    minutes_ago: int = 60,
) -> uuid.UUID:
    session = factory()
    try:
        campaign = Campaign(
            source="sweep-test",
            external_id=f"ext-{uuid.uuid4().hex[:12]}",
            title="Sweeper test campaign",
            raw_brief=f"brief {uuid.uuid4().hex}",
            content_hash=uuid.uuid4().hex * 2,
            state=state,
            state_reason="set up by a test",
            state_changed_at=NOW - timedelta(minutes=minutes_ago),
            discovered_at=NOW - timedelta(minutes=minutes_ago),
        )
        session.add(campaign)
        session.commit()
        created.append(campaign.id)
        return campaign.id
    finally:
        session.close()


def _state(factory: sessionmaker[Session], campaign_id: uuid.UUID) -> str:
    session = factory()
    try:
        row = session.get(Campaign, campaign_id)
        assert row is not None
        return row.state
    finally:
        session.close()


def _stalls(factory: sessionmaker[Session], entity_id: uuid.UUID) -> list[str]:
    session = factory()
    try:
        return [
            event.reason
            for event in session.execute(
                select(Event)
                .where(
                    Event.entity_id == entity_id,
                    Event.event_type == EventType.SWEEP_STALLED.value,
                )
                .order_by(Event.occurred_at.asc())
            )
            .scalars()
            .all()
        ]
    finally:
        session.close()


def _sweep_attempts(factory: sessionmaker[Session], entity_id: uuid.UUID) -> int:
    session = factory()
    try:
        return len(
            session.execute(
                select(Event).where(
                    Event.entity_id == entity_id,
                    Event.event_type == EventType.SWEEP_ATTEMPTED.value,
                )
            )
            .scalars()
            .all()
        )
    finally:
        session.close()


def _score(
    factory: sessionmaker[Session],
    campaign_id: uuid.UUID,
    *,
    verdict: ScoreVerdict,
    break_even: int | None = None,
) -> None:
    """Give a campaign a score, through the store the engine writes with."""
    session = factory()
    try:
        score_store.record(
            session,
            campaign_id=campaign_id,
            rules_content_hash=uuid.uuid4().hex * 2,
            score=CampaignScore(
                verdict=verdict,
                content_type=ContentType.CREATIVE_CLIP,
                payout_model=PayoutModel.PER_THOUSAND_VIEWS,
                currency="USD",
                cost_per_clip=Money(Decimal("0.10"), "USD"),
                revenue_per_unit=Money(Decimal("2"), "USD"),
                margin_per_unit=None,
                break_even_views=break_even,
                brief_minimum_views=None,
                capacity_posts=None,
                saturation=SaturationLevel.UNKNOWN,
                confidence=ConfidenceLevel.NO_DATA,
                observation_count=0,
                expected_value=None,
                factors=(),
                policy_version="test+000000000000",
                scored_at=NOW - timedelta(minutes=5),
            ),
        )
        session.commit()
    finally:
        session.close()


def _campaigns_only() -> tuple[sweep_tasks._Kind, ...]:
    """Only the campaign walker.

    Clips and assets are swept by the same code path; restricting the tick
    keeps these tests from picking up rows another test left in the shared
    database, which would make them pass or fail depending on run order.
    """
    return tuple(kind for kind in sweep_tasks.KINDS if kind.name == "campaign")


@pytest.mark.usefixtures("wired")
class TestOneTick:
    def test_it_is_off_until_it_is_turned_on(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        campaign_id = _campaign(factory, cleanup, state=CampaignState.DEDUPED)

        result = sweep_tasks.sweep(
            settings=_settings(sweeper_enabled=False),
            clock=FrozenClock(NOW),
            kinds=_campaigns_only(),
        )

        assert result["enabled"] is False
        assert _sweep_attempts(factory, campaign_id) == 0

    def test_a_campaign_stuck_in_a_machine_state_is_carried_on(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """The whole point: a brief that arrived at 03:00 is scored by 03:10
        without anybody being asked twice."""
        campaign_tasks.configure_providers(
            llm=FakeLLMClient(model_id="m").queue_json({"verdict": "APPROVE", "reasoning": "-"}),
            parser=FakeBriefParser(spec_factory=lambda _: PARSED_SPEC),
        )
        campaign_id = _campaign(factory, cleanup, state=CampaignState.DEDUPED)

        sweep_tasks.sweep(settings=_settings(), clock=FrozenClock(NOW), kinds=_campaigns_only())

        assert _state(factory, campaign_id) != CampaignState.DEDUPED.value
        assert _sweep_attempts(factory, campaign_id) == 1

    def test_a_campaign_waiting_for_a_person_is_never_touched(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        for state in (
            CampaignState.RECOMMENDED,
            CampaignState.REVIEW_REQUIRED,
            CampaignState.MANUAL_JOIN_REQUIRED,
        ):
            campaign_id = _campaign(factory, cleanup, state=state)

            sweep_tasks.sweep(settings=_settings(), clock=FrozenClock(NOW), kinds=_campaigns_only())

            assert _state(factory, campaign_id) == state.value
            assert _sweep_attempts(factory, campaign_id) == 0

    def test_the_attempt_is_on_file_even_when_the_walk_fails(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """Recorded before the walk, deliberately.

        A step that dies hard - or kills its worker - must still spend budget,
        or the entity is retried until somebody reads a bill.
        """
        campaign_tasks.reset_providers()  # no parser: the walk will fail
        campaign_id = _campaign(factory, cleanup, state=CampaignState.DEDUPED)

        result = sweep_tasks.sweep(
            settings=_settings(), clock=FrozenClock(NOW), kinds=_campaigns_only()
        )

        assert _state(factory, campaign_id) == CampaignState.DEDUPED.value
        assert _sweep_attempts(factory, campaign_id) == 1
        assert result["totals"]["failed"] >= 1

    def test_a_failing_entity_runs_out_of_attempts(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """The bound on "a way to spend money on the same refusal repeatedly".

        Three ticks, a budget of two: the third finds the entity over budget
        and leaves it, so a broken gate costs a fixed number of calls rather
        than one per tick until it is noticed.
        """
        campaign_tasks.reset_providers()
        campaign_id = _campaign(factory, cleanup, state=CampaignState.DEDUPED)

        for _ in range(3):
            sweep_tasks.sweep(
                settings=_settings(sweeper_max_attempts=2),
                clock=FrozenClock(NOW),
                kinds=_campaigns_only(),
            )

        assert _sweep_attempts(factory, campaign_id) == 2

    def test_the_budget_ages_out(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """It is a rolling window, not a life sentence: a provider that was
        down yesterday should be asked again today."""
        campaign_tasks.reset_providers()
        campaign_id = _campaign(factory, cleanup, state=CampaignState.DEDUPED)

        for _ in range(3):
            sweep_tasks.sweep(
                settings=_settings(sweeper_max_attempts=2),
                clock=FrozenClock(NOW),
                kinds=_campaigns_only(),
            )
        sweep_tasks.sweep(
            settings=_settings(sweeper_max_attempts=2, sweeper_attempt_window_hours=1),
            clock=FrozenClock(NOW + timedelta(hours=2)),
            kinds=_campaigns_only(),
        )

        assert _sweep_attempts(factory, campaign_id) == 3

    def test_something_that_just_moved_is_left_alone(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        campaign_id = _campaign(factory, cleanup, state=CampaignState.DEDUPED, minutes_ago=1)

        sweep_tasks.sweep(settings=_settings(), clock=FrozenClock(NOW), kinds=_campaigns_only())

        assert _sweep_attempts(factory, campaign_id) == 0

    def test_a_halted_system_sweeps_nothing_forward(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """The kill switch is inherited rather than re-implemented: every step
        in the pipeline's table is already a guarded task."""
        campaign_tasks.configure_providers(
            llm=FakeLLMClient(model_id="m").queue_json({"verdict": "APPROVE", "reasoning": "-"}),
            parser=FakeBriefParser(spec_factory=lambda _: PARSED_SPEC),
        )
        campaign_id = _campaign(factory, cleanup, state=CampaignState.DEDUPED)
        switch = PostgresKillSwitch(session_factory=factory)
        switch.activate(reason="test halt", actor="tests")
        try:
            sweep_tasks.sweep(settings=_settings(), clock=FrozenClock(NOW), kinds=_campaigns_only())
        finally:
            switch.deactivate(reason="test end", actor="tests")

        assert _state(factory, campaign_id) == CampaignState.DEDUPED.value


@pytest.mark.usefixtures("wired")
class TestWhatItPicksUpFirst:
    """Phase 7 against a real database.

    The unit tests prove the ordering. What only a database shows is that the
    ordering is *fed* - that the tick reads each candidate's score out of
    ``campaign_scores`` instead of ranking a batch of ``None``. That is the
    exact shape of every "wired nothing" defect this project has found: correct
    code, in a process that never gave it anything to work with.
    """

    def test_the_worth_of_each_candidate_is_read_from_the_database(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        scored = _campaign(factory, cleanup, state=CampaignState.DEDUPED)
        _score(factory, scored, verdict=ScoreVerdict.VIABLE, break_even=400)
        unscored = _campaign(factory, cleanup, state=CampaignState.DEDUPED)

        session = factory()
        try:
            candidates = {
                candidate.entity_id: candidate
                for candidate in sweep_tasks._candidates(
                    session,
                    _campaigns_only()[0],
                    policy=sweep_tasks.SweepPolicy(
                        stale_after=timedelta(minutes=15), max_attempts=3, batch_size=25
                    ),
                    window=timedelta(hours=24),
                    now=NOW,
                )
            }
        finally:
            session.close()

        assert candidates[scored].worth is not None
        assert candidates[scored].worth.verdict is ScoreVerdict.VIABLE
        assert candidates[scored].worth.break_even_views == 400
        assert candidates[unscored].worth is None

    def test_the_better_campaign_is_planned_before_the_older_one(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """The one that matters. Age put the unprofitable campaign first for as
        long as the sweeper existed; the score is what changes the answer."""
        losing = _campaign(factory, cleanup, state=CampaignState.DEDUPED, minutes_ago=600)
        _score(factory, losing, verdict=ScoreVerdict.NOT_WORTHWHILE)
        viable = _campaign(factory, cleanup, state=CampaignState.DEDUPED, minutes_ago=30)
        _score(factory, viable, verdict=ScoreVerdict.VIABLE, break_even=400)

        planned = sweep_tasks.plan(
            settings=_settings(), clock=FrozenClock(NOW), kinds=_campaigns_only()
        )

        order = [
            decision.candidate.entity_id
            for decision in planned["campaign"]
            if decision.candidate.entity_id in {losing, viable}
        ]
        assert order == [viable, losing]

    def test_the_preview_says_which_verdict_it_ordered_by(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        campaign_id = _campaign(factory, cleanup, state=CampaignState.DEDUPED)
        _score(factory, campaign_id, verdict=ScoreVerdict.VIABLE, break_even=400)

        planned = sweep_tasks.plan(
            settings=_settings(), clock=FrozenClock(NOW), kinds=_campaigns_only()
        )

        [decision] = [
            item for item in planned["campaign"] if item.candidate.entity_id == campaign_id
        ]
        assert ScoreVerdict.VIABLE.value in decision.reason


@pytest.mark.usefixtures("wired")
class TestSayingWhyNothingMoved:
    """The other half of the record, added 2026-08-27.

    A ``SWEEP_ATTEMPTED`` row says the machine picked something up. Until this
    existed, nothing said what happened next - so seven real assets accumulated
    twenty-one attempts between them and a history that explained none of it.
    """

    def test_a_sweep_that_moves_nothing_records_what_stopped_it(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        campaign_tasks.reset_providers()
        campaign_id = _campaign(factory, cleanup, state=CampaignState.DEDUPED)

        sweep_tasks.sweep(settings=_settings(), clock=FrozenClock(NOW), kinds=_campaigns_only())

        [stall] = _stalls(factory, campaign_id)
        assert "No brief parser is configured" in stall
        assert _state(factory, campaign_id) == CampaignState.DEDUPED.value

    def test_a_sweep_that_moves_something_records_nothing_extra(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """The transitions already say what happened. A second row repeating
        them is noise in a table that cannot be pruned."""
        campaign_tasks.configure_providers(
            llm=FakeLLMClient(model_id="m").queue_json({"verdict": "APPROVE", "reasoning": "-"}),
            parser=FakeBriefParser(spec_factory=lambda _: PARSED_SPEC),
        )
        campaign_id = _campaign(factory, cleanup, state=CampaignState.DEDUPED)

        sweep_tasks.sweep(settings=_settings(), clock=FrozenClock(NOW), kinds=_campaigns_only())

        assert _stalls(factory, campaign_id) == []

    def test_the_refusal_that_follows_repeats_the_reason(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """The question the CLI exists to answer. "Already swept twice without
        moving" says the pipeline is stuck; this says the worker has no parser,
        which is the sentence that ends the search."""
        campaign_tasks.reset_providers()
        campaign_id = _campaign(factory, cleanup, state=CampaignState.DEDUPED)

        for _ in range(3):
            sweep_tasks.sweep(
                settings=_settings(sweeper_max_attempts=2),
                clock=FrozenClock(NOW),
                kinds=_campaigns_only(),
            )
        planned = sweep_tasks.plan(
            settings=_settings(sweeper_max_attempts=2),
            clock=FrozenClock(NOW),
            kinds=_campaigns_only(),
        )

        [decision] = [
            item for item in planned["campaign"] if item.candidate.entity_id == campaign_id
        ]
        assert decision.sweep is False
        assert "already swept 2 times" in decision.reason
        assert "No brief parser is configured" in decision.reason

    def test_the_outcome_is_not_counted_against_the_budget(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """``SWEEP_ATTEMPTED`` is the budget. Counting the outcome as a second
        attempt would silently halve it."""
        campaign_tasks.reset_providers()
        campaign_id = _campaign(factory, cleanup, state=CampaignState.DEDUPED)

        for _ in range(3):
            sweep_tasks.sweep(
                settings=_settings(sweeper_max_attempts=2),
                clock=FrozenClock(NOW),
                kinds=_campaigns_only(),
            )

        assert _sweep_attempts(factory, campaign_id) == 2
        assert len(_stalls(factory, campaign_id)) == 2


@pytest.mark.usefixtures("wired")
class TestWhatItHasSpentItsTicksOn:
    """Phase 8 against a real database.

    The unit tests prove the folding. What only a database shows is that the
    counts are *read* - out of the append-only log the budget is already
    counted from, joined to the campaign each entity belongs to and the score it
    was ranked by. Every number here has one source, and it is the same source
    the sweeper decides with.
    """

    def test_the_attempts_and_the_stall_come_back_as_one_row(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        campaign_tasks.reset_providers()
        campaign_id = _campaign(factory, cleanup, state=CampaignState.DEDUPED)
        _score(factory, campaign_id, verdict=ScoreVerdict.VIABLE, break_even=400)

        sweep_tasks.sweep(settings=_settings(), clock=FrozenClock(NOW), kinds=_campaigns_only())
        report = sweep_tasks.work_done(days=7, settings=_settings(), clock=FrozenClock(NOW))

        [row] = [item for item in report.work if item.campaign_id == campaign_id]
        assert (row.attempts, row.stalls, row.moved) == (1, 1, 0)
        assert row.verdict == ScoreVerdict.VIABLE.value
        assert row.last_stall is not None and "No brief parser" in row.last_stall

    def test_a_campaign_nobody_has_paid_reports_nothing_rather_than_zero(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        campaign_tasks.reset_providers()
        campaign_id = _campaign(factory, cleanup, state=CampaignState.DEDUPED)

        sweep_tasks.sweep(settings=_settings(), clock=FrozenClock(NOW), kinds=_campaigns_only())
        report = sweep_tasks.work_done(days=7, settings=_settings(), clock=FrozenClock(NOW))

        [row] = [item for item in report.work if item.campaign_id == campaign_id]
        assert row.earned is None

    def test_a_window_that_predates_the_work_reports_none_of_it(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        """The window is real, not decoration: attempts are counted from the
        log by time, exactly as the budget is."""
        campaign_tasks.reset_providers()
        campaign_id = _campaign(factory, cleanup, state=CampaignState.DEDUPED)

        sweep_tasks.sweep(settings=_settings(), clock=FrozenClock(NOW), kinds=_campaigns_only())
        later = FrozenClock(NOW + timedelta(days=30))
        report = sweep_tasks.work_done(days=1, settings=_settings(), clock=later)

        assert [item for item in report.work if item.campaign_id == campaign_id] == []


@pytest.mark.usefixtures("wired")
class TestIntakeDoesNotWaitBehindTheGate:
    """Against a real table: a backlog of gate walks older than a new campaign,
    and a batch of one - the configuration that kept a campaign ``DISCOVERED``
    for eleven days (2026-10-11 to the 22nd)."""

    def test_a_new_campaign_is_picked_up_on_the_next_tick(
        self, factory: sessionmaker[Session], cleanup: list[uuid.UUID]
    ) -> None:
        campaign_tasks.reset_providers()
        backlog = [
            _campaign(factory, cleanup, state=CampaignState.ETHICAL_REVIEW, minutes_ago=600 + i)
            for i in range(6)
        ]
        fresh = _campaign(factory, cleanup, state=CampaignState.DISCOVERED, minutes_ago=60)
        kinds = tuple(k for k in sweep_tasks.KINDS if k.name in ("intake", "campaign"))

        sweep_tasks.sweep(
            settings=_settings(sweeper_batch_size=1), clock=FrozenClock(NOW), kinds=kinds
        )

        assert _sweep_attempts(factory, fresh) >= 1
        assert _state(factory, fresh) != CampaignState.DISCOVERED
        # The gate's batch of one still went to the backlog, not to the new one.
        assert sum(_sweep_attempts(factory, cid) for cid in backlog) == 1
