"""Deciding what a scheduled sweep is allowed to touch (Known gaps #2).

Pure. No database, no clock of its own, no Celery - this module answers one
question, and the answer is the whole safety argument for letting anything in
CROS move without a human asking:

    Given a batch of entities that have been sitting still, which of them is a
    *machine* owed work, which of them has this sweeper already tried often
    enough, and - of those left - which is worth doing first?

**The allowlist is not written here, and that is the point.** An entity is
sweepable when its state is a key of the pipeline's own ``STEPS`` table - the
same table the manual walk reads. Every state absent from it is a stopping
point with a reason, and those reasons are exactly the ones a sweeper must
respect: ``RECOMMENDED`` and ``REVIEW_REQUIRED`` owe a human a decision,
``VIDEO_REVIEW_REQUIRED`` needs somebody to watch a video, ``QC_PENDING`` and
``DOWNLOADING`` are crashes whose retry would redo half-finished I/O, and every
terminal state is terminal. Writing a second list here would be writing a
second opinion, and the two would drift.

So the sweeper adds three rules of its own. Two are about restraint:

**Stillness.** An entity is only picked up once it has held its state longer
than the grace period. Without it the sweeper races the pipeline it exists to
rescue, and would happily re-enter a gate a worker is inside right now.

**A budget.** The objection this feature was deferred on for months is worth
quoting: *"a sweeper that retries a gate that just refused is a way to spend
money on the same refusal repeatedly"*. That is a real failure mode - a gate
that fails on a provider error leaves the state unchanged, so the entity
qualifies again on the next tick, for ever. Attempts are therefore counted, in
the audit log, and an entity over budget is left alone and reported. It comes
back into scope when a human moves it, which is the correct place for the
decision to restart.

The third is about order, and it is not borrowed from anywhere else either.

**Worth.** The batch cap means every tick chooses, and until phase 7 it chose by
age: whatever had been stuck longest went first. That answers "what has been
waiting?" rather than "what is the best use of the next hour?", and the two
diverge exactly where it matters - under a backlog, with a render's worth of
money about to be spent on one campaign's clip rather than another's. So the
candidates are ordered by :mod:`cros.core.economics.ranking`, the same key the
recommendation list sorts by, before the cap is applied. Age still decides
between two entities of one campaign, because the sort is stable.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta

from cros.core.economics.models import CampaignScore
from cros.core.economics.ranking import rank_key_of


@dataclass(frozen=True, slots=True)
class SweepCandidate:
    """One entity the sweeper is considering, as read from its row."""

    entity_id: uuid.UUID
    state: str
    #: When it entered that state. ``None`` for a row written before the
    #: transition service existed, which is treated as "long ago" rather than
    #: as "now": the alternative would make the oldest, most stuck entities in
    #: the database the only ones the sweeper never rescues.
    state_changed_at: datetime | None
    #: Sweeps of this entity already inside the window.
    attempts: int = 0
    #: The current score of the campaign this entity belongs to, which is what
    #: the batch is ordered by. ``None`` for a campaign nobody has priced yet,
    #: and for the clips and assets that belong to no campaign at all - both
    #: rank as :func:`~cros.core.economics.ranking.rank_key_of` says the unknown
    #: ranks, which is above what is known to be bad.
    worth: CampaignScore | None = None
    #: What stopped it the last time the sweeper picked it up, when that is on
    #: file. Carried so a refusal can say more than "it did not move".
    last_stall: str | None = None


@dataclass(frozen=True, slots=True)
class SweepDecision:
    """What the sweeper concluded about one candidate, and why.

    The refusals carry a sentence because they are the interesting half. A
    sweeper that silently skips is one nobody can tell apart from a sweeper
    that is not running.
    """

    candidate: SweepCandidate
    sweep: bool
    reason: str


@dataclass(frozen=True, slots=True)
class SweepPolicy:
    """The three numbers, kept together so a caller cannot pass two of them."""

    stale_after: timedelta
    max_attempts: int
    batch_size: int


def decide(
    candidates: Iterable[SweepCandidate],
    *,
    steps: Mapping[str, object],
    policy: SweepPolicy,
    now: datetime,
) -> tuple[SweepDecision, ...]:
    """Judge every candidate, best first, up to the batch size.

    Returns a decision for *every* candidate considered, including the refused
    ones: the caller logs them, and "nine were over budget" is the sentence
    that tells an operator their pipeline is stuck rather than idle.

    The batch cap counts entities *swept*, not entities looked at. Refusing to
    look past the cap would let one over-budget entity at the front of the
    queue hide everything behind it.

    **The order is decided here rather than by the caller**, and that is the
    sixth-and-seventh lesson of this codebase rather than a preference: a
    decision a caller has to remember to make is a decision that eventually
    nobody makes. Ordering is what turns the batch cap from "the oldest 25" into
    "the best 25", so it belongs with the cap.
    """
    decisions: list[SweepDecision] = []
    swept = 0

    for candidate in in_worth_order(candidates):
        if candidate.state not in steps:
            decisions.append(
                SweepDecision(
                    candidate,
                    sweep=False,
                    reason=f"nothing in the pipeline advances {candidate.state}",
                )
            )
            continue

        if not _is_still(candidate, policy.stale_after, now):
            decisions.append(
                SweepDecision(candidate, sweep=False, reason="moved too recently to be stuck")
            )
            continue

        if candidate.attempts >= policy.max_attempts:
            decisions.append(
                SweepDecision(
                    candidate,
                    sweep=False,
                    reason=_over_budget(candidate),
                )
            )
            continue

        if swept >= policy.batch_size:
            decisions.append(
                SweepDecision(candidate, sweep=False, reason="over the batch size for this tick")
            )
            continue

        swept += 1
        decisions.append(
            SweepDecision(
                candidate, sweep=True, reason=f"stuck in a machine state, {_worth(candidate)}"
            )
        )

    return tuple(decisions)


def in_worth_order(candidates: Iterable[SweepCandidate]) -> tuple[SweepCandidate, ...]:
    """Best campaign first; among equals, whatever order they arrived in.

    The whole of phase 7 is this function. Until it existed the sweeper worked
    on whatever had been sitting still longest, which is the right answer to
    "what has been waiting?" and the wrong answer to the question CROS exists to
    ask: *what is the best use of the next hour?* A clip for a campaign paying
    542% of its floor and a clip for one that cannot clear its own break-even
    are not equally worth rendering, and under any backlog at all the batch cap
    means picking one is picking against the other.

    So the order is :mod:`cros.core.economics.ranking`'s, unchanged - the same
    key the recommendation list and the approval queue sort by, because a
    sweeper with its own notion of "best" is a second opinion that drifts.

    The sort is **stable**, which is how the old behaviour survives inside the
    new one: callers hand candidates over oldest-first, so within one tier the
    entity that has been stuck longest still goes first. Ranking chooses between
    campaigns; age still chooses between clips of the same campaign.
    """
    return tuple(sorted(candidates, key=lambda candidate: rank_key_of(candidate.worth)))


def _over_budget(candidate: SweepCandidate) -> str:
    """Why it is being left alone, and what it said last time.

    The second half was missing until 2026-08-27 and it is the half an operator
    needs. "Already swept three times without moving" tells you the pipeline is
    stuck; it does not tell you that the worker has no transcriber, which is
    what those three sweeps actually hit.
    """
    left = f"already swept {candidate.attempts} times without moving; left for a human"
    return left if candidate.last_stall is None else f"{left} - last time: {candidate.last_stall}"


def _worth(candidate: SweepCandidate) -> str:
    """Why this one is in the batch rather than something else.

    The preview prints it. "Swept 25 of 300" tells an operator nothing about
    what the sweeper thought was worth their money; the verdict it ordered by
    does.
    """
    if candidate.worth is None:
        return "for a campaign nothing has been established about yet"
    return f"for a campaign scored {candidate.worth.verdict.value}"


def _is_still(candidate: SweepCandidate, stale_after: timedelta, now: datetime) -> bool:
    if candidate.state_changed_at is None:
        return True
    return now - candidate.state_changed_at >= stale_after


__all__ = ["SweepCandidate", "SweepDecision", "SweepPolicy", "decide", "in_worth_order"]
