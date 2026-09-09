"""When a campaign should stop being offered, and on what evidence.

**The complaint this exists for, in the operator's words:** *"AiXFunded I did
that a long time ago - it's weird, you keep repeating the same old
opportunities."* They were right, and it was two separate defects sitting on
top of each other.

``CampaignState.EXPIRED`` exists. ``EventType.CAMPAIGN_EXPIRED`` exists. The
notification vocabulary even has wording for it - *"campaign window closed"*.
**Nothing in the system has ever produced one.** A state, an event and a
sentence, with no code path that fires them, so a campaign recommended on the
26th of August was still being offered as work three weeks later, every single
day, alongside a hundred others.

And underneath: **not one campaign in the database has an ``ends_at``.** So
even a correct expiry rule would have fired for nothing. The deadline is the
field the parser most often cannot find, because most briefs state it in prose
this system deliberately refuses to guess at.

**Two rules, and the distinction between them is the whole design.**

*Closed* is a fact about the campaign. ``ends_at`` is in the past, the window
is over, and CROS says so and retires it. No judgement, no threshold.

*Stale* is a fact about **the operator**, not the campaign. Nobody has touched
it in weeks. That is not evidence the campaign is over - it may be running
happily and simply never have been worth an hour - so this module refuses to
mark it ``EXPIRED``, because that would be CROS writing down a fact about the
world that it inferred from somebody's inbox habits. What staleness earns is
*silence*: the campaign stops being counted as work waiting, and stays exactly
where it is, findable, until a human says otherwise.

That asymmetry is the point. Retiring something on a guess is how a system
starts lying quietly; re-offering it forever is how it becomes noise nobody
reads. Only one of those two is fixed by inventing a date.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final

from cros.core.domain.enums import CampaignState

#: After this long untouched at a human gate, a campaign stops being counted as
#: work waiting. Three weeks, because clipping campaigns run days to weeks and
#: something nobody has opened in three of them is not a decision anybody is
#: still making. It silences; it never retires.
DEFAULT_STALE_AFTER_DAYS: Final[int] = 21

#: The gates a campaign can sit at waiting for a person. Kept here rather than
#: imported from the attention store so this module stays pure - it is the
#: policy, and the store is a query.
HUMAN_GATES: Final[tuple[str, ...]] = (
    CampaignState.RECOMMENDED.value,
    CampaignState.MANUAL_JOIN_REQUIRED.value,
    CampaignState.REVIEW_REQUIRED.value,
)

#: Where a campaign whose window has closed goes, by the state it was in.
#:
#: ``REVIEW_REQUIRED`` is absent from the ``EXPIRED`` side deliberately and the
#: state machine agrees: a campaign that could never be read is not a campaign
#: whose window closed, whatever the calendar says. It is abandoned, which is
#: the honest description of a brief nobody could parse and nobody resolved.
_CLOSED_TARGET: Final[dict[str, str]] = {
    CampaignState.RECOMMENDED.value: CampaignState.EXPIRED.value,
    CampaignState.MANUAL_JOIN_REQUIRED.value: CampaignState.EXPIRED.value,
    CampaignState.ACTIVE.value: CampaignState.EXPIRED.value,
    CampaignState.REVIEW_REQUIRED.value: CampaignState.ABANDONED.value,
}


@dataclass(frozen=True, slots=True)
class Retirement:
    """What should happen to one campaign, and why in the operator's words."""

    to_state: str
    reason: str


def closed_window(state: str, ends_at: datetime | None, *, now: datetime) -> Retirement | None:
    """Retire a campaign whose stated window has passed. ``None`` to leave it.

    The only automatic retirement in CROS, and it acts on a date somebody
    wrote in the brief rather than on any inference. A campaign with no
    ``ends_at`` is never retired here - "we were not told when this closes" is
    not "this has closed", and today that is every campaign in the database.
    """
    if ends_at is None or ends_at > now:
        return None

    target = _CLOSED_TARGET.get(state)
    if target is None:
        return None

    days = max((now - ends_at).days, 0)
    closed = ends_at.date().isoformat()
    if target == CampaignState.ABANDONED.value:
        return Retirement(
            to_state=target,
            reason=(
                f"The campaign's window closed on {closed} and the brief was never "
                "resolved, so there is nothing left to decide."
            ),
        )
    return Retirement(
        to_state=target,
        reason=(
            f"The campaign's window closed on {closed}" + (f", {days} day(s) ago." if days else ".")
        ),
    )


def is_stale(
    state: str,
    state_changed_at: datetime | None,
    *,
    now: datetime,
    after_days: int = DEFAULT_STALE_AFTER_DAYS,
) -> bool:
    """Whether this campaign should stop being counted as work waiting.

    **Silence, not retirement.** A stale campaign keeps its state and stays in
    ``/queue`` where it can be found; what it loses is its place in the daily
    count of things needing a human. Nothing about it is written down as a fact,
    because nothing new is known about it - the only thing that changed is how
    long it has been ignored, and that is a fact about the operator.

    A campaign whose state has never changed is not stale on that account: an
    unknown age is unknown, and treating it as old would silence the newest
    thing in the system on the strength of a missing timestamp.
    """
    if state not in HUMAN_GATES or state_changed_at is None:
        return False
    return now - state_changed_at > timedelta(days=after_days)


#: The states :func:`closed_window` can move a campaign out of. Exported so a
#: query can narrow to them without a second copy of the mapping.
RETIREABLE_STATES: Final[tuple[str, ...]] = tuple(sorted(_CLOSED_TARGET))


__all__ = [
    "DEFAULT_STALE_AFTER_DAYS",
    "HUMAN_GATES",
    "RETIREABLE_STATES",
    "Retirement",
    "closed_window",
    "is_stale",
]
