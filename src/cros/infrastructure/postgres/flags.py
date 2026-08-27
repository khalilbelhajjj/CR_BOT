"""Small durable facts that belong to the system rather than to any entity.

``system_flags`` was built for the kill switch (SPEC 31, SPEC 32) and is a
key/JSONB table, which is exactly what a second such fact needs. In Postgres
rather than Redis for the reason the kill switch is: it has to survive an
eviction, a restart and a broker wipe.

Deliberately not a cache. Nothing here may hold a value that could be
recomputed from the rest of the database - the one thing a flag is for is a
fact about *this process's* past behaviour, such as what it has already told
somebody, which no other table records.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from cros.infrastructure.postgres.models import SystemFlag


class FlagStore:
    def get(self, session: Session, key: str) -> dict[str, Any] | None:
        """The stored value, or ``None`` when nothing has ever written one."""
        row = session.execute(select(SystemFlag).where(SystemFlag.key == key)).scalar_one_or_none()
        return dict(row.value) if row is not None else None

    def set(
        self,
        session: Session,
        key: str,
        value: dict[str, Any],
        *,
        reason: str | None = None,
        actor: str | None = None,
    ) -> None:
        """Write it, replacing whatever was there.

        An upsert rather than a read-then-write: two processes writing the same
        flag is not a conflict worth an error, and the loser of the race is a
        value that was true a millisecond earlier.
        """
        session.execute(
            pg_insert(SystemFlag)
            .values(key=key, value=value, reason=reason, actor=actor, updated_at=func.now())
            .on_conflict_do_update(
                index_elements=[SystemFlag.key],
                # ``updated_at`` is written by hand: an ``onupdate`` default is
                # an ORM-level hook and this is a Core upsert, so a row that
                # was replaced would otherwise keep the timestamp of the row it
                # replaced - a flag that quietly lies about when it last moved.
                set_={
                    "value": value,
                    "reason": reason,
                    "actor": actor,
                    "updated_at": func.now(),
                },
            )
        )


flag_store = FlagStore()

__all__ = ["FlagStore", "flag_store"]
