"""Deciding what a scheduled sweep is allowed to touch (Known gaps #2).

Pure. No database, no clock of its own, no Celery - this module answers one
question, and the answer is the whole safety argument for letting anything in
CROS move without a human asking:

    Given a batch of entities that have been sitting still, which of them is a
    *machine* owed work, and which of them has this sweeper already tried
    often enough?

**The allowlist is not written here, and that is the point.** An entity is
sweepable when its state is a key of the pipeline's own ``STEPS`` table - the
same table the manual walk reads. Every state absent from it is a stopping
point with a reason, and those reasons are exactly the ones a sweeper must
respect: ``RECOMMENDED`` and ``REVIEW_REQUIRED`` owe a human a decision,
``VIDEO_REVIEW_REQUIRED`` needs somebody to watch a video, ``QC_PENDING`` and
``DOWNLOADING`` are crashes whose retry would redo half-finished I/O, and every
terminal state is terminal. Writing a second list here would be writing a
second opinion, and the two would drift.

So the sweeper adds exactly two rules of its own, and both are about restraint:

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
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta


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
    """Judge every candidate, in the order given, up to the batch size.

    Returns a decision for *every* candidate considered, including the refused
    ones: the caller logs them, and "nine were over budget" is the sentence
    that tells an operator their pipeline is stuck rather than idle.

    The batch cap counts entities *swept*, not entities looked at. Refusing to
    look past the cap would let one over-budget entity at the front of the
    queue hide everything behind it.
    """
    decisions: list[SweepDecision] = []
    swept = 0

    for candidate in candidates:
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
                    reason=(
                        f"already swept {candidate.attempts} times without moving; "
                        "left for a human"
                    ),
                )
            )
            continue

        if swept >= policy.batch_size:
            decisions.append(
                SweepDecision(candidate, sweep=False, reason="over the batch size for this tick")
            )
            continue

        swept += 1
        decisions.append(SweepDecision(candidate, sweep=True, reason="stuck in a machine state"))

    return tuple(decisions)


def _is_still(candidate: SweepCandidate, stale_after: timedelta, now: datetime) -> bool:
    if candidate.state_changed_at is None:
        return True
    return now - candidate.state_changed_at >= stale_after


__all__ = ["SweepCandidate", "SweepDecision", "SweepPolicy", "decide"]
