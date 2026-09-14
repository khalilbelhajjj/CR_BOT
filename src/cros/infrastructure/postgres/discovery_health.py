"""Whether the ways in are still open.

Every fault CROS counts is a row in a state: a clip that failed QC, a payout
that never arrived. An ingress that has stopped working is not a row anywhere -
it is the *absence* of rows, and absence is exactly what a system built on
"nothing moves unless somebody asks" cannot tell from a quiet week.

That is not hypothetical. On 2026-09-07 the first poll after the source
registry was taught to hold both sources reported::

    Google refused the Drive refresh token (status=400)

A refresh token expires if it goes unused and is revoked by a password change,
so the folder had been unreadable for an unknown number of days. Nothing said
so. Under the previous single-source registry the mailbox was not polled
either, so *both* ways in were shut and the only evidence was an empty
campaigns table - which looks exactly like a quiet week.

**What is stored, and why it is not just a boolean.** One row per source,
holding when it last succeeded and when it started failing. "Failing" needs a
start, because a fault that carries no age cannot escalate, and the digest's
whole anti-repetition rule is built on whole days waited. "Last succeeded"
stays even while failing: an operator deciding whether to re-authorise wants to
know whether this broke this morning or in August.

**One row, replaced.** The audit log is where history lives; this is a status
board, and a table that accumulated one row per poll per source would be a
table somebody has to prune.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from sqlalchemy.orm import Session

from cros.core.attention import Bucket
from cros.core.clock import Clock, SystemClock, ensure_utc
from cros.infrastructure.postgres.flags import flag_store

#: Key in ``system_flags``. One row, holding every source's standing.
HEALTH_FLAG: Final[str] = "discovery_health"


@dataclass(frozen=True, slots=True)
class SourceHealth:
    """One ingress, and whether it is currently letting anything through."""

    source_id: str
    ok: bool
    last_ok: datetime | None = None
    failing_since: datetime | None = None
    error: str | None = None


class DiscoveryHealthStore:
    """Records how each poll went, and answers who is down."""

    def __init__(self, clock: Clock | None = None) -> None:
        self._clock = clock or SystemClock()

    def record(
        self, session: Session, source_id: str, *, ok: bool, error: str | None = None
    ) -> None:
        """Write down how one source's poll went.

        A success clears ``failing_since``; a failure sets it only if it is not
        already set, so the age of an outage is the age of the *outage* rather
        than of the most recent attempt. Getting that backwards would make a
        source polled every ten minutes look like it had been broken for ten
        minutes, forever.
        """
        now = self._clock.now()
        stored = self._raw(session)
        previous = stored.get(source_id, {})

        if ok:
            entry: dict[str, Any] = {
                "ok": True,
                "last_ok": now.isoformat(),
                "failing_since": None,
                "error": None,
            }
        else:
            entry = {
                "ok": False,
                "last_ok": previous.get("last_ok"),
                "failing_since": previous.get("failing_since") or now.isoformat(),
                # Truncated: this reaches a phone, and a stack trace in a digest
                # is a digest nobody reads to the end of.
                "error": (error or "")[:200] or None,
            }

        stored[source_id] = entry
        flag_store.set(
            session,
            HEALTH_FLAG,
            stored,
            reason="how each campaign source's last poll went",
            actor="discovery",
        )

    def forget(self, session: Session, source_id: str) -> None:
        """Remove a source's standing entirely.

        For an ingress that is no longer being read at all - a consent
        withdrawn, a folder unconfigured. Its last poll said something true
        about a world that no longer exists, and leaving that row is how a
        status board ends up reporting a platform nobody is watching. Absent
        rather than ``ok``: never polled and polled successfully are different
        claims and only one of them is being made here.
        """
        stored = self._raw(session)
        if source_id not in stored:
            return
        del stored[source_id]
        flag_store.set(
            session,
            HEALTH_FLAG,
            stored,
            reason=f"{source_id} is no longer an ingress being watched",
            actor="discovery",
        )

    def all(self, session: Session) -> tuple[SourceHealth, ...]:
        """Every source that has ever been polled, in name order."""
        return tuple(
            SourceHealth(
                source_id=source_id,
                ok=bool(entry.get("ok")),
                last_ok=_moment(entry.get("last_ok")),
                failing_since=_moment(entry.get("failing_since")),
                error=entry.get("error"),
            )
            for source_id, entry in sorted(self._raw(session).items())
        )

    def failing(self, session: Session) -> tuple[SourceHealth, ...]:
        return tuple(health for health in self.all(session) if not health.ok)

    def bucket(self, session: Session, *, watched: Collection[str] | None = None) -> Bucket:
        """The failing sources as a bucket, for the digest and the dashboard.

        ``since`` is the oldest outage rather than the newest, matching every
        other bucket: what the operator is owed is how long this has been
        wrong.

        ``watched`` is which ingresses something still polls, and a failure
        outside it is not counted. A row is only written by a poll, so an
        ingress whose poll was switched off keeps whatever its last run said,
        forever - and a digest that goes on reporting it, with a day count that
        climbs by itself, is reporting a fault in a thing that is not running.
        The row is still kept and still shown by ``/sources``: "the last attempt
        failed, and nothing has attempted since" is true and worth reading, and
        deleting it would answer the operator's next question - *has this ever
        worked?* - with silence. What it stops being is an unattended alarm.

        ``None`` counts everything, which is what a caller that does not know
        what is scheduled should get: over-reporting a fault is the safe
        direction for a monitor to fail in.
        """
        failing = self.failing(session)
        if watched is not None:
            failing = tuple(health for health in failing if health.source_id in watched)
        if not failing:
            return Bucket()
        moments = [health.failing_since for health in failing if health.failing_since]
        return Bucket(
            count=len(failing),
            since=min(moments) if moments else self._clock.now(),
        )

    def _raw(self, session: Session) -> dict[str, Any]:
        stored = flag_store.get(session, HEALTH_FLAG) or {}
        # Defensive: the flag is a JSONB column and something else could have
        # written a shape into it. A status board that raised would take the
        # digest down with it, which is the wrong direction for a thing whose
        # job is to notice trouble.
        return {key: value for key, value in stored.items() if isinstance(value, dict)}


def _moment(raw: object) -> datetime | None:
    if not isinstance(raw, str):
        return None
    try:
        return ensure_utc(datetime.fromisoformat(raw))
    except ValueError:  # pragma: no cover - a hand-edited flag
        return None


discovery_health_store = DiscoveryHealthStore()
