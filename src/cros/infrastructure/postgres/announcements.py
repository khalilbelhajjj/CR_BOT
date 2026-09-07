"""Reading the audit log forward, once.

A cursor over ``events`` rather than a queue table. The log is append-only by
database trigger and ordered by ``occurred_at``; remembering where the last
message got to is one row in ``system_flags``, and it means every call site
that already writes an event is already producing notifications without
knowing it.

**The cursor is a pair, not a timestamp.** Two events written in the same
microsecond are ordinary - one pipeline step often writes several - and a
cursor holding only a time would either re-send them or skip them depending on
which side of the comparison it fell. It holds ``(occurred_at, id)`` and orders
by both.

**It advances only after a message is delivered.** A crash between reading and
sending re-reads the same events, which is a duplicate message; the opposite
arrangement loses them silently, and of the two only one is recoverable by a
person who notices.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Final

from sqlalchemy import or_, select, tuple_
from sqlalchemy.orm import Session

from cros.core.clock import Clock, SystemClock, ensure_utc
from cros.core.domain.events import EventType
from cros.core.notify import ANNOUNCED, Announcement, Batch
from cros.infrastructure.postgres.flags import flag_store
from cros.infrastructure.postgres.models import Event

#: Key in ``system_flags``. One row, holding where the last message got to.
CURSOR_FLAG: Final[str] = "announcement_cursor"

#: The most events one pass will turn into a message. A catch-up after a week
#: offline must not become four hundred lines; the remainder is counted and
#: named rather than dropped, and the next pass takes the next batch.
MAX_PER_BATCH: Final[int] = 200

#: How much of an event's own reason a line may carry. Enough to identify which
#: campaign, short enough that ten of them still fit on a phone.
MAX_DETAIL: Final[int] = 90


class AnnouncementStore:
    """What has happened since the last message went out."""

    def __init__(self, clock: Clock | None = None) -> None:
        self._clock = clock or SystemClock()

    def pending(self, session: Session, *, limit: int = MAX_PER_BATCH) -> Batch:
        """Notable events since the cursor, oldest first.

        Only the types in :data:`~cros.core.notify.ANNOUNCED` are fetched, so a
        quiet pass is one indexed query returning nothing rather than a page of
        cost rows filtered in Python.
        """
        announced = [event_type.value for event_type in ANNOUNCED]
        statement = (
            select(Event)
            .where(Event.event_type.in_(announced))
            .order_by(Event.occurred_at.asc(), Event.id.asc())
        )

        cursor = self._cursor(session)
        if cursor is not None:
            moment, last_id = cursor
            statement = statement.where(
                or_(
                    Event.occurred_at > moment,
                    tuple_(Event.occurred_at, Event.id) > (moment, last_id),
                )
            )

        # One more than the cap, so "there are more" is known without a second
        # count query.
        rows = list(session.execute(statement.limit(limit + 1)).scalars())
        overflow = max(len(rows) - limit, 0)
        rows = rows[:limit]

        announcements: list[Announcement] = []
        counts: dict[EventType, int] = {}
        for row in rows:
            try:
                event_type = EventType(row.event_type)
            except ValueError:  # pragma: no cover - a type removed from the enum
                continue
            announcements.append(
                Announcement(
                    event_type=event_type,
                    occurred_at=ensure_utc(row.occurred_at),
                    detail=(row.reason or "")[:MAX_DETAIL],
                )
            )
            counts[event_type] = counts.get(event_type, 0) + 1

        return Batch(announcements=tuple(announcements), overflow=overflow, counts=counts)

    def advance_past(self, session: Session, batch: Batch) -> None:
        """Move the cursor to the last announcement in ``batch``.

        Called only after delivery. Takes the batch rather than a timestamp so
        the caller cannot advance past something it did not send.
        """
        if not batch.announcements:
            return
        last = batch.announcements[-1]
        row = session.execute(
            select(Event)
            .where(Event.occurred_at == last.occurred_at, Event.event_type == last.event_type.value)
            .order_by(Event.id.desc())
            .limit(1)
        ).scalar_one_or_none()
        if row is None:  # pragma: no cover - the row was just read
            return
        self._store(session, ensure_utc(row.occurred_at), row.id)

    def start_from_now(self, session: Session) -> None:
        """Skip everything already on file.

        Used the first time announcements are switched on. Without it, turning
        the feature on would replay months of history as one capped batch and
        then several more - which is a lot of noise about things the operator
        already lived through.
        """
        row = session.execute(
            select(Event).order_by(Event.occurred_at.desc(), Event.id.desc()).limit(1)
        ).scalar_one_or_none()
        if row is None:
            return
        self._store(session, ensure_utc(row.occurred_at), row.id)

    def has_cursor(self, session: Session) -> bool:
        return self._cursor(session) is not None

    # --- The flag -----------------------------------------------------------

    def _cursor(self, session: Session) -> tuple[datetime, uuid.UUID] | None:
        stored: dict[str, Any] = flag_store.get(session, CURSOR_FLAG) or {}
        raw_at, raw_id = stored.get("occurred_at"), stored.get("event_id")
        if not isinstance(raw_at, str) or not isinstance(raw_id, str):
            return None
        try:
            return ensure_utc(datetime.fromisoformat(raw_at)), uuid.UUID(raw_id)
        except ValueError:  # pragma: no cover - a hand-edited flag
            return None

    def _store(self, session: Session, moment: datetime, event_id: uuid.UUID) -> None:
        flag_store.set(
            session,
            CURSOR_FLAG,
            {"occurred_at": moment.isoformat(), "event_id": str(event_id)},
            reason="the last audit event announced to the operator",
            actor="announcer",
        )


announcement_store = AnnouncementStore()
