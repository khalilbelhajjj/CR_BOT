"""Where the poll loop left off, stored durably (SPEC 32).

Telegram keeps an unacknowledged update for 24 hours and redelivers it to the
next ``getUpdates`` that does not acknowledge past it. So a control plane that
holds its offset in memory replays a day of commands after every restart -
including, in the worst case, a ``/resume`` that releases the kill switch
somebody threw an hour ago.

The offset therefore lives in ``system_flags``, beside the kill switch, in
Postgres. Redis would be the obvious place and the wrong one for exactly the
reason the kill switch is not there either: it is a cache, and a cache that
loses this value loses it silently (SPEC 32).

Button presses are already replay-proof - a consumed token cannot be consumed
again - so the offset is not the only thing standing between a restart and a
double approval. It is what stands between a restart and a re-run *command*,
which has no token.
"""

from __future__ import annotations

from typing import Final

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from cros.infrastructure.postgres.models import SystemFlag
from cros.infrastructure.postgres.session import session_scope

#: Key of the row in ``system_flags``.
UPDATE_OFFSET_FLAG: Final[str] = "telegram_update_offset"


class UpdateOffsetStore:
    """The id of the last update this bot has finished with."""

    def read(self) -> int:
        with session_scope() as session:
            return self._read_in(session)

    def write(self, offset: int) -> None:
        """Record the high-water mark.

        Only ever moves forward. An out-of-order write - two pollers running,
        which is a misconfiguration rather than a design - must not rewind the
        mark and redeliver everything in between.
        """
        with session_scope() as session:
            current = self._read_in(session)
            if offset <= current:
                return
            session.execute(
                pg_insert(SystemFlag)
                .values(
                    key=UPDATE_OFFSET_FLAG,
                    value={"offset": offset},
                    reason="Telegram long-poll high-water mark.",
                    actor="control_plane",
                )
                .on_conflict_do_update(
                    index_elements=[SystemFlag.key],
                    set_={"value": {"offset": offset}},
                )
            )

    @staticmethod
    def _read_in(session: Session) -> int:
        row = session.execute(
            select(SystemFlag).where(SystemFlag.key == UPDATE_OFFSET_FLAG)
        ).scalar_one_or_none()
        if row is None:
            return 0
        return int((row.value or {}).get("offset", 0))


class MemoryOffsetStore:
    """Non-durable equivalent, for a poller running without a database."""

    def __init__(self, offset: int = 0) -> None:
        self._offset = offset

    def read(self) -> int:
        return self._offset

    def write(self, offset: int) -> None:
        self._offset = max(self._offset, offset)
