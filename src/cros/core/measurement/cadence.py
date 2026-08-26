"""When a live post is worth measuring again (SPEC 27).

Pure, so the answer can be checked without a clock, a database or an API.

**Why a schedule rather than "every hour".** A short earns most of what it will
ever earn in its first day and then flattens, so an even cadence spends most of
its requests learning nothing while missing the shape of the part that matters.
The offsets are dense early and sparse late for that reason.

**Why the largest due offset wins, and only one.** A post published a week ago
on a machine that was switched off has nine offsets behind it. Recording nine
snapshots at once would put nine rows in the history bearing the same
timestamp and the same counter - a fortnight of "evidence" manufactured in a
second, which the median in :mod:`cros.core.measurement.history` would then
treat as nine posts' worth of anything but one. So a catch-up records the one
observation it can honestly make: what the post looks like now.

**A post is never measured twice for the same offset.** The check is against
what has already been observed, not against a stored cursor, because the
observations are the record and a cursor is a second thing to keep in step.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Final

#: When to look, as minutes after publication. Dense early because that is when
#: a short's fate is decided, sparse afterwards because a post that has settled
#: settles slowly. Overridable per deployment - this is the default, not a law.
DEFAULT_OFFSETS_MINUTES: Final[tuple[int, ...]] = (
    10,
    30,
    60,
    3 * 60,
    6 * 60,
    12 * 60,
    24 * 60,
    48 * 60,
    7 * 24 * 60,
)


def parse_offsets(raw: str) -> tuple[int, ...]:
    """Read ``"10,30,60"`` into minutes, sorted, deduplicated.

    Refuses rather than repairs: a schedule with a zero or a negative in it is
    a typo, and silently dropping it would leave an operator believing they had
    configured something they had not.
    """
    values: list[int] = []
    for part in raw.split(","):
        text = part.strip()
        if not text:
            continue
        try:
            minutes = int(text)
        except ValueError as exc:
            raise ValueError(f"{text!r} is not a number of minutes") from exc
        if minutes <= 0:
            raise ValueError(f"an offset must be positive, got {minutes}")
        values.append(minutes)
    if not values:
        raise ValueError("a measurement schedule needs at least one offset")
    return tuple(sorted(set(values)))


def due_offset(
    *,
    published_at: datetime,
    now: datetime,
    observed_at: Sequence[datetime],
    offsets_minutes: Sequence[int] = DEFAULT_OFFSETS_MINUTES,
) -> int | None:
    """The offset this post is due for, or ``None`` if it is up to date.

    Returns the *largest* offset whose moment has passed and which no existing
    observation covers. See the module docstring for why one and not all.

    ``observed_at`` is every observation already recorded for this post, in any
    order. An offset counts as covered when an observation exists at or after
    the moment it names - so a post measured late still satisfies the offsets
    it overtook, which is the honest reading: the number was read after that
    point, so it includes everything up to it.
    """
    if now < published_at:
        # A clock that disagrees with the database is not a reason to record a
        # measurement of something that has not happened.
        return None

    latest = max(observed_at) if observed_at else None
    for minutes in sorted(offsets_minutes, reverse=True):
        moment = published_at + timedelta(minutes=minutes)
        if now < moment:
            continue
        if latest is not None and latest >= moment:
            # This offset and every smaller one are already covered.
            return None
        return minutes
    return None


def is_due(
    *,
    published_at: datetime,
    now: datetime,
    observed_at: Sequence[datetime],
    offsets_minutes: Sequence[int] = DEFAULT_OFFSETS_MINUTES,
) -> bool:
    """Whether this post should be measured now."""
    return (
        due_offset(
            published_at=published_at,
            now=now,
            observed_at=observed_at,
            offsets_minutes=offsets_minutes,
        )
        is not None
    )


__all__ = ["DEFAULT_OFFSETS_MINUTES", "due_offset", "is_due", "parse_offsets"]
