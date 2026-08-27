"""Where the automation went, and what it has to show for it (phase 8).

Pure. The sweeper decides what to touch and in what order; this answers the
question that comes afterwards and that nothing in CROS could answer before:

    Over the last N days, which campaigns did the machine spend its ticks on,
    how many of those ticks achieved anything, and what came back?

**Why it is a report rather than a number.** The ordering the sweeper works in
is a claim - "this campaign is the best use of the next hour" - and until now
that claim was never checked against anything. A calibrated expected value is
what should eventually replace the break-even proxy, and it needs exactly this:
work spent, per campaign, beside what that campaign returned. This module is
the first half of that record. It computes no expected value and no rate of
return, because with no matured observations either would be an invented
number, and the whole system is built not to produce one.

**``moved`` is an inference, and worth stating as one.** ``SWEEP_ATTEMPTED`` is
written before every walk and ``SWEEP_STALLED`` after every walk that changed
nothing, including the one that raised, so the two are exhaustive and
``moved = attempts - stalls`` needs no third counter that could disagree with
them. What it cannot know is an attempt recorded *before* the stall record
existed: those have no outcome on file at all and this arithmetic counts them as
movement. The renderer says which it is doing, once, rather than printing a
number whose derivation is invisible.

**An unmeasured campaign reports nothing, not zero.** A campaign with no payout
rows has not earned nothing; nobody has looked. ``earned`` is ``None`` there,
and the renderer says so in words.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from cros.core.economics.models import CampaignScore
from cros.core.economics.ranking import rank_key_of
from cros.core.ports.usage import Money


@dataclass(frozen=True, slots=True)
class SweepTally:
    """The raw counts for one entity, as read from the audit log."""

    entity_id: uuid.UUID
    entity_type: str
    #: ``None`` for a clip or asset that belongs to no campaign, and for the
    #: campaign machine it is the entity itself.
    campaign_id: uuid.UUID | None
    attempts: int
    stalls: int
    last_stall: str | None = None


@dataclass(frozen=True, slots=True)
class CampaignWork:
    """What the sweeper spent on one campaign, and what came back."""

    campaign_id: uuid.UUID | None
    title: str
    worth: CampaignScore | None
    attempts: int
    stalls: int
    entities: int
    last_stall: str | None
    #: What has actually been received against this campaign. ``None`` means no
    #: payout has been recorded at all - which is not the same as zero, and the
    #: difference is the whole reason this field is optional.
    earned: Money | None

    @property
    def moved(self) -> int:
        """Attempts with no stall recorded beside them.

        Which is movement, because a stall is written on every walk that
        changes nothing - and is *unknown* for any attempt older than that
        record. See the module docstring.
        """
        return self.attempts - self.stalls

    @property
    def verdict(self) -> str:
        return "never scored" if self.worth is None else self.worth.verdict.value


@dataclass(frozen=True, slots=True)
class SweepWorkReport:
    """One period of automation, per campaign, best campaign first."""

    days: int
    work: tuple[CampaignWork, ...]

    @property
    def attempts(self) -> int:
        return sum(item.attempts for item in self.work)

    @property
    def stalls(self) -> int:
        return sum(item.stalls for item in self.work)

    @property
    def moved(self) -> int:
        return self.attempts - self.stalls

    @property
    def every_move_inferred(self) -> bool:
        """Whether *nothing* in this window recorded a stall.

        The shape that makes ``moved`` worth a caveat rather than a footnote.
        With no stall subtracted from anything, every "moved" here is the
        inference and none of it is a reading - including any attempt made
        before the sweeper began writing stalls down, which is a window this
        report cannot see the edge of. A phone has room for one sentence, and
        this is when it earns its place.
        """
        return self.attempts > 0 and self.stalls == 0

    @property
    def anything_measured(self) -> bool:
        """Whether a single payout has been recorded against any of it.

        The sentence a reader needs before they read a column of blanks: the
        campaigns have not earned nothing, the earning has not been measured.
        """
        return any(item.earned is not None for item in self.work)


def build(
    tallies: Iterable[SweepTally],
    *,
    days: int,
    titles: Mapping[uuid.UUID, str],
    scores: Mapping[uuid.UUID, CampaignScore],
    earned: Mapping[uuid.UUID, Money],
) -> SweepWorkReport:
    """Fold per-entity tallies into per-campaign work, ranked.

    Ranked by the *same* key the sweeper chose with, so the report reads in the
    order the work was picked - and a campaign near the top with many attempts
    and no movement is the one sentence this whole feature exists to produce.

    Entities with no campaign are folded into a single row rather than dropped.
    Footage ingested before anybody decided what it was for is still work the
    machine did, and hiding it would make the totals disagree with the log.
    """
    grouped: dict[uuid.UUID | None, list[SweepTally]] = {}
    for tally in tallies:
        grouped.setdefault(tally.campaign_id, []).append(tally)

    work = [
        _fold(campaign_id, items, titles=titles, scores=scores, earned=earned)
        for campaign_id, items in grouped.items()
    ]
    work.sort(key=_order)
    return SweepWorkReport(days=days, work=tuple(work))


def _fold(
    campaign_id: uuid.UUID | None,
    items: list[SweepTally],
    *,
    titles: Mapping[uuid.UUID, str],
    scores: Mapping[uuid.UUID, CampaignScore],
    earned: Mapping[uuid.UUID, Money],
) -> CampaignWork:
    # The most recent stall among the entities, which is what a reader wants:
    # "what is stopping this campaign right now", not a list of six.
    stalls = [item.last_stall for item in items if item.last_stall]
    return CampaignWork(
        campaign_id=campaign_id,
        title=(
            "work with no campaign" if campaign_id is None else titles.get(campaign_id, "untitled")
        ),
        worth=None if campaign_id is None else scores.get(campaign_id),
        attempts=sum(item.attempts for item in items),
        stalls=sum(item.stalls for item in items),
        entities=len(items),
        last_stall=stalls[0] if stalls else None,
        earned=None if campaign_id is None else earned.get(campaign_id),
    )


def _order(item: CampaignWork) -> tuple[Any, ...]:
    """The sweeper's own ranking, then the busiest, then a stable tiebreak."""
    return (
        rank_key_of(item.worth),
        -Decimal(item.attempts),
        str(item.campaign_id or ""),
    )


__all__ = ["CampaignWork", "SweepTally", "SweepWorkReport", "build"]
