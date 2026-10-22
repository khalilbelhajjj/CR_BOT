"""What a scheduled sweep is allowed to touch, and what stops it.

"Nothing moves except because a human asked" was a property of CROS, not an
accident, and these tests are what replaces it. Each one is a way the sweeper
could have become the thing the feature was deferred to avoid: a machine that
spends money re-asking a question that already failed, or that walks past a
decision somebody was owed.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from cros.core.domain.enums import (
    CampaignState,
    ClipState,
    ConfidenceLevel,
    ContentType,
    SaturationLevel,
    ScoreVerdict,
)
from cros.core.domain.rules_spec import PayoutModel
from cros.core.economics.models import CampaignScore
from cros.core.ports.usage import Money
from cros.core.services.sweeper import SweepCandidate, SweepPolicy, decide
from cros.infrastructure.workers.celery_app import _beat_schedule
from cros.infrastructure.workers.pipeline import CLIP_STEPS, STEPS
from cros.infrastructure.workers.sweep_tasks import kinds_from

pytestmark = pytest.mark.unit

NOW = datetime(2026, 8, 25, 12, 0, tzinfo=UTC)
POLICY = SweepPolicy(stale_after=timedelta(minutes=15), max_attempts=3, batch_size=25)


def _candidate(
    state: str,
    *,
    minutes_ago: int = 60,
    attempts: int = 0,
    worth: CampaignScore | None = None,
    last_stall: str | None = None,
) -> SweepCandidate:
    return SweepCandidate(
        entity_id=uuid.uuid4(),
        state=state,
        state_changed_at=NOW - timedelta(minutes=minutes_ago),
        attempts=attempts,
        worth=worth,
        last_stall=last_stall,
    )


def _score(
    verdict: ScoreVerdict = ScoreVerdict.VIABLE, *, break_even: int | None = None
) -> CampaignScore:
    """A score with nothing on it but the two things the ranking reads."""
    return CampaignScore(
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
        scored_at=NOW,
    )


def _decide(*candidates: SweepCandidate, steps=STEPS, policy=POLICY):
    return decide(candidates, steps=steps, policy=policy, now=NOW)


class TestWhatItWillNotTouch:
    """One test per reason a state is absent from the pipeline's own table."""

    @pytest.mark.parametrize(
        "state",
        [
            CampaignState.RECOMMENDED,
            CampaignState.REVIEW_REQUIRED,
            CampaignState.MANUAL_JOIN_REQUIRED,
            CampaignState.ACTIVE,
            CampaignState.ABANDONED,
            CampaignState.REJECTED_ETHICAL,
            CampaignState.HUMAN_APPROVED,
        ],
    )
    def test_a_state_no_machine_advances_is_left_alone(self, state: str) -> None:
        [decision] = _decide(_candidate(state))

        assert decision.sweep is False
        assert "nothing in the pipeline advances" in decision.reason

    def test_the_allowlist_is_the_pipelines_own_table(self) -> None:
        """The property that makes every test above redundant, and is the
        reason there is no second list to keep in step.

        A state is sweepable exactly when the manual walk would advance it. Add
        a state to the pipeline and the sweeper covers it; add one that stops,
        and the sweeper stops too, with no edit here.
        """
        for state in CampaignState:
            [decision] = _decide(_candidate(state))
            assert decision.sweep is (state in STEPS), state

    def test_a_clip_waiting_to_be_watched_is_not_swept(self) -> None:
        """A machine cannot watch a video, and no timer changes that."""
        [decision] = _decide(_candidate(ClipState.VIDEO_REVIEW_REQUIRED), steps=CLIP_STEPS)

        assert decision.sweep is False

    def test_a_clip_whose_check_crashed_is_not_re_checked(self) -> None:
        """``QC_PENDING`` is only reachable inside ``qc_clip``. A clip found
        there had its check crash midway, and re-driving it would re-check a
        file nothing has changed."""
        [decision] = _decide(_candidate(ClipState.QC_PENDING), steps=CLIP_STEPS)

        assert decision.sweep is False


class TestStillness:
    def test_something_that_just_moved_is_not_stuck(self) -> None:
        """Without this the sweeper races the pipeline it exists to rescue,
        and re-enters a gate a worker is inside right now."""
        [decision] = _decide(_candidate(CampaignState.PARSED, minutes_ago=1))

        assert decision.sweep is False
        assert "too recently" in decision.reason

    def test_the_boundary_is_inclusive(self) -> None:
        [decision] = _decide(_candidate(CampaignState.PARSED, minutes_ago=15))

        assert decision.sweep is True

    def test_a_row_with_no_transition_time_is_old_not_new(self) -> None:
        """Rows predating the transition service exist. Treating a missing
        timestamp as "just now" would make the most stuck entities in the
        database the only ones never rescued."""
        candidate = SweepCandidate(
            entity_id=uuid.uuid4(), state=CampaignState.PARSED, state_changed_at=None
        )

        [decision] = _decide(candidate)

        assert decision.sweep is True


class TestTheBudget:
    """The objection the whole feature was deferred on.

    A gate that fails on a provider error leaves the state unchanged, so the
    entity qualifies again on the next tick - for ever, at whatever the call
    costs. The budget is what makes that a bounded expense.
    """

    def test_an_entity_over_budget_is_left_for_a_human(self) -> None:
        [decision] = _decide(_candidate(CampaignState.PARSED, attempts=3))

        assert decision.sweep is False
        assert "left for a human" in decision.reason

    def test_it_is_spent_before_it_is_reached(self) -> None:
        assert _decide(_candidate(CampaignState.PARSED, attempts=2))[0].sweep is True
        assert _decide(_candidate(CampaignState.PARSED, attempts=3))[0].sweep is False

    def test_the_budget_is_per_entity(self) -> None:
        exhausted = _candidate(CampaignState.PARSED, attempts=5)
        fresh = _candidate(CampaignState.PARSED)

        first, second = _decide(exhausted, fresh)

        assert first.sweep is False
        assert second.sweep is True


class TestTheBatch:
    def test_the_cap_counts_what_is_swept_not_what_is_looked_at(self) -> None:
        """An over-budget entity at the front of the queue must not hide the
        working ones behind it."""
        policy = SweepPolicy(stale_after=timedelta(minutes=15), max_attempts=3, batch_size=2)
        blocked = _candidate(CampaignState.PARSED, attempts=9)
        others = [_candidate(CampaignState.PARSED) for _ in range(3)]

        decisions = _decide(blocked, *others, policy=policy)

        assert [d.sweep for d in decisions] == [False, True, True, False]

    def test_everything_considered_gets_a_decision(self) -> None:
        """The refusals are the interesting half: a sweeper that silently skips
        cannot be told apart from one that is not running."""
        decisions = _decide(
            _candidate(CampaignState.PARSED),
            _candidate(CampaignState.RECOMMENDED),
            _candidate(CampaignState.PARSED, attempts=99),
        )

        assert len(decisions) == 3
        assert all(decision.reason for decision in decisions)


class TestWhatMayRunUnattended:
    """Which machines a timer is allowed to walk, and the one that decides it.

    ``campaign`` was left out of ``sweeper_kinds``' default on 2026-09-08,
    after a timer walking campaign gates burned 1.80 USD in an hour. The
    setting remembered that; it could not know that pointing ``llm_provider``
    at a local model makes the same tick free, nor that pointing it back at a
    hosted one makes it expensive again. The provider is what actually decides,
    so it is what the code reads.
    """

    def test_a_local_model_sweeps_campaigns(self) -> None:
        from cros.core.config import Settings

        kinds = kinds_from(Settings(llm_provider="ollama", sweeper_kinds="campaign,asset,clip"))

        assert [kind.name for kind in kinds] == ["intake", "campaign", "clip", "asset"]

    def test_a_billed_model_does_not_sweep_campaigns_however_it_is_configured(self) -> None:
        """The setting is what an operator wanted once; the provider is what a
        tick would cost today, and only the second one is still true after
        somebody edits ``.env`` months later."""
        from cros.core.config import Settings

        kinds = kinds_from(Settings(llm_provider="anthropic", sweeper_kinds="campaign,asset,clip"))

        assert [kind.name for kind in kinds] == ["clip", "asset"]

    def test_declining_to_choose_still_does_not_buy_anything(self) -> None:
        """An empty setting means "all three" - which must not mean "and start
        paying" on a deployment wired to a hosted model."""
        from cros.core.config import Settings

        billed = kinds_from(Settings(llm_provider="anthropic", sweeper_kinds=""))
        free = kinds_from(Settings(llm_provider="ollama", sweeper_kinds=""))

        assert [kind.name for kind in billed] == ["clip", "asset"]
        assert "campaign" in [kind.name for kind in free]

    def test_a_list_naming_nothing_known_still_sweeps_nothing(self) -> None:
        """Unchanged, and the direction that matters: a typo must not fall back
        to sweeping everything."""
        from cros.core.config import Settings

        assert kinds_from(Settings(llm_provider="ollama", sweeper_kinds="campaigns")) == ()


class TestIntake:
    """New campaigns are read on the next tick, not after the gate's backlog.

    Measured 2026-10-22: a campaign discovered on the 11th was still
    ``DISCOVERED`` on the 22nd, because the oldest-first window was full of
    ten-minute gate walks and parsing waited its turn behind them.
    """

    def test_intake_comes_with_campaigns_and_runs_first(self) -> None:
        from cros.core.config import Settings

        kinds = kinds_from(Settings(llm_provider="ollama", sweeper_kinds="campaign"))

        assert [kind.name for kind in kinds] == ["intake", "campaign"]

    def test_intake_is_not_a_name_that_switches_anything_on_alone(self) -> None:
        from cros.core.config import Settings

        assert kinds_from(Settings(llm_provider="ollama", sweeper_kinds="intake,clip")) == (
            kinds_from(Settings(llm_provider="ollama", sweeper_kinds="clip"))
        )

    def test_intake_walks_only_to_the_gate(self) -> None:
        from cros.infrastructure.workers.pipeline import INTAKE_STEPS

        assert set(INTAKE_STEPS) == {CampaignState.DISCOVERED, CampaignState.DEDUPED}

    def test_the_big_batch_is_only_for_a_parse_that_calls_no_model(self) -> None:
        from cros.core.config import Settings

        rules = kinds_from(
            Settings(llm_provider="ollama", sweeper_kinds="campaign", llm_parse_strategy="rules")
        )
        model = kinds_from(
            Settings(
                llm_provider="ollama", sweeper_kinds="campaign", llm_parse_strategy="sectioned"
            )
        )

        assert rules[0].name == "intake" and rules[0].batch_size == 25
        assert model[0].name == "intake" and model[0].batch_size is None


class TestTheSchedule:
    def test_nothing_is_scheduled_unless_it_is_turned_on(self) -> None:
        from cros.core.config import Settings

        assert _beat_schedule(Settings(sweeper_enabled=False)) == {}

    def test_turning_it_on_registers_exactly_one_entry(self) -> None:
        from cros.core.config import Settings

        schedule = _beat_schedule(Settings(sweeper_enabled=True, sweeper_interval_minutes=10))

        assert list(schedule) == ["sweep"]
        assert schedule["sweep"]["task"] == "cros.default.sweep"
        assert schedule["sweep"]["schedule"] == timedelta(minutes=10)

    def test_a_tick_that_overruns_its_interval_expires(self) -> None:
        """Queueing a tick behind the one still running turns a slow sweep into
        a growing backlog of sweeps."""
        from cros.core.config import Settings

        schedule = _beat_schedule(Settings(sweeper_enabled=True, sweeper_interval_minutes=7))

        assert schedule["sweep"]["options"]["expires"] == 7 * 60


class TestWhatItDoesFirst:
    """Phase 7: the batch is spent on the best campaign, not the oldest entity.

    Every one of these is a tick that can only afford some of what qualifies,
    which is the only situation in which the order is a decision at all. The
    thing being protected is simple to state and easy to lose: a render is
    money, and spending it on the campaign that cannot clear its own break-even
    while a viable one waits is the failure the score exists to prevent.
    """

    def test_the_batch_goes_to_the_better_campaign_not_the_older_entity(self) -> None:
        policy = SweepPolicy(stale_after=timedelta(minutes=15), max_attempts=3, batch_size=1)
        stale_and_losing = _candidate(
            CampaignState.PARSED, minutes_ago=600, worth=_score(ScoreVerdict.NOT_WORTHWHILE)
        )
        fresh_and_viable = _candidate(
            CampaignState.PARSED, minutes_ago=30, worth=_score(break_even=400)
        )

        decisions = _decide(stale_and_losing, fresh_and_viable, policy=policy)

        assert [d.candidate for d in decisions] == [fresh_and_viable, stale_and_losing]
        assert [d.sweep for d in decisions] == [True, False]
        assert "over the batch size" in decisions[1].reason

    def test_age_still_decides_between_two_entities_of_one_campaign(self) -> None:
        """The old behaviour survives inside the new one, because the sort is
        stable and the caller still hands them over oldest first."""
        worth = _score(break_even=400)
        older = _candidate(CampaignState.PARSED, minutes_ago=600, worth=worth)
        newer = _candidate(CampaignState.PARSED, minutes_ago=30, worth=worth)

        decisions = _decide(older, newer)

        assert [d.candidate for d in decisions] == [older, newer]

    def test_a_campaign_nobody_has_priced_yet_is_not_ranked_last(self) -> None:
        """Being priced is what the sweep is about to do to it. Ranking the
        unscored behind the unprofitable would mean a campaign is never advanced
        far enough to find out it was the best one available."""
        policy = SweepPolicy(stale_after=timedelta(minutes=15), max_attempts=3, batch_size=1)
        losing = _candidate(
            CampaignState.PARSED, minutes_ago=600, worth=_score(ScoreVerdict.NOT_WORTHWHILE)
        )
        unscored = _candidate(CampaignState.DEDUPED, minutes_ago=30)

        decisions = _decide(losing, unscored, policy=policy)

        assert decisions[0].candidate is unscored
        assert decisions[0].sweep is True

    def test_a_cheaper_break_even_goes_first_among_viable_campaigns(self) -> None:
        """The ranking's own key, unchanged - not a second opinion about which
        campaign is better."""
        expensive = _candidate(CampaignState.PARSED, minutes_ago=600, worth=_score(break_even=9000))
        cheap = _candidate(CampaignState.PARSED, minutes_ago=30, worth=_score(break_even=400))

        decisions = _decide(expensive, cheap)

        assert [d.candidate for d in decisions] == [cheap, expensive]

    def test_the_reason_names_the_verdict_it_was_ordered_by(self) -> None:
        """ "Swept 25 of 300" says nothing about what the sweeper thought was
        worth the money. The preview prints this line."""
        [swept] = _decide(_candidate(CampaignState.PARSED, worth=_score()))
        [unscored] = _decide(_candidate(CampaignState.PARSED))

        assert ScoreVerdict.VIABLE.value in swept.reason
        assert "nothing has been established" in unscored.reason

    def test_ordering_does_not_promote_anything_the_sweeper_refuses(self) -> None:
        """A viable campaign parked where a human owes a decision is still
        parked. Worth reorders the queue; it never opens a gate."""
        waiting_on_a_human = _candidate(CampaignState.RECOMMENDED, worth=_score(break_even=1))
        over_budget = _candidate(CampaignState.PARSED, attempts=99, worth=_score(break_even=1))
        ordinary = _candidate(CampaignState.PARSED)

        decisions = _decide(waiting_on_a_human, over_budget, ordinary)

        swept = [d.candidate for d in decisions if d.sweep]
        assert swept == [ordinary]


class TestSayingWhyItIsStuck:
    """An attempt with no outcome beside it is the half that does not help.

    Seven real assets sat at ``STORED`` with three sweep attempts each and a
    history that said "re-entering the pipeline unasked" three times and nothing
    about the refusal that met them. The worker had no transcriber. Nothing in
    the entity's own record could have said so.
    """

    def test_the_refusal_carries_what_stopped_it_last_time(self) -> None:
        stuck = _candidate(
            CampaignState.PARSED,
            attempts=9,
            last_stall="stayed in STORED, then stopped: No transcription client is configured",
        )

        [decision] = _decide(stuck)

        assert decision.sweep is False
        assert "already swept 9 times" in decision.reason
        assert "No transcription client is configured" in decision.reason

    def test_it_still_refuses_plainly_when_nothing_was_recorded(self) -> None:
        """Rows swept before this existed, and entities that failed by crashing
        the worker before anything could be written."""
        [decision] = _decide(_candidate(CampaignState.PARSED, attempts=9))

        assert decision.reason.endswith("left for a human")

    def test_a_stall_does_not_make_something_sweepable_or_not(self) -> None:
        """It explains a refusal; it is not an input to one."""
        with_reason = _candidate(CampaignState.PARSED, last_stall="anything at all")

        [decision] = _decide(with_reason)

        assert decision.sweep is True
