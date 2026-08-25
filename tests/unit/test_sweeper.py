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

import pytest

from cros.core.domain.enums import CampaignState, ClipState
from cros.core.services.sweeper import SweepCandidate, SweepPolicy, decide
from cros.infrastructure.workers.celery_app import _beat_schedule
from cros.infrastructure.workers.pipeline import CLIP_STEPS, STEPS

pytestmark = pytest.mark.unit

NOW = datetime(2026, 8, 25, 12, 0, tzinfo=UTC)
POLICY = SweepPolicy(stale_after=timedelta(minutes=15), max_attempts=3, batch_size=25)


def _candidate(
    state: str, *, minutes_ago: int = 60, attempts: int = 0
) -> SweepCandidate:
    return SweepCandidate(
        entity_id=uuid.uuid4(),
        state=state,
        state_changed_at=NOW - timedelta(minutes=minutes_ago),
        attempts=attempts,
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
        [decision] = _decide(
            _candidate(ClipState.VIDEO_REVIEW_REQUIRED), steps=CLIP_STEPS
        )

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
