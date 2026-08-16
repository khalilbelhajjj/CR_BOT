"""Injectable clock.

Time is a dependency like any other. Expirations, rate-limit windows and
idempotency TTLs are only testable when the domain never calls
``datetime.now()`` directly.

All CROS timestamps are timezone-aware UTC. Naive datetimes are rejected at the
boundary rather than silently interpreted.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Protocol, runtime_checkable

from cros.core.errors import CrosError


@runtime_checkable
class Clock(Protocol):
    """Source of the current time."""

    def now(self) -> datetime:
        """Return the current time as an aware UTC datetime."""
        ...


class SystemClock:
    """Real wall-clock time. The only implementation used in production."""

    __slots__ = ()

    def now(self) -> datetime:
        return datetime.now(UTC)


class FrozenClock:
    """Deterministic clock for tests.

    Time only moves when the test moves it, which makes expiry and window
    behaviour reproducible instead of flaky.
    """

    __slots__ = ("_now",)

    def __init__(self, start: datetime) -> None:
        self._now = ensure_utc(start)

    def now(self) -> datetime:
        return self._now

    def advance(self, seconds: float = 0.0, **kwargs: float) -> datetime:
        """Move the clock forward. Accepts ``timedelta`` keyword arguments."""
        delta = timedelta(seconds=seconds, **kwargs)
        if delta < timedelta(0):
            raise CrosError("FrozenClock cannot move backwards", delta=str(delta))
        self._now = self._now + delta
        return self._now

    def set(self, moment: datetime) -> datetime:
        self._now = ensure_utc(moment)
        return self._now


def ensure_utc(moment: datetime) -> datetime:
    """Normalise a datetime to aware UTC, refusing naive input.

    A naive datetime is an ambiguity, and an ambiguity in a system that decides
    when a payout window closed is a bug waiting to be paid for.
    """
    if moment.tzinfo is None:
        raise CrosError(
            "Naive datetime rejected; CROS requires timezone-aware UTC",
            value=moment.isoformat(),
        )
    return moment.astimezone(UTC)
