"""One walk per entity at a time, claimed before anything is spent.

Found 2026-09-13: the same Google Doc sent twice to ``/drive`` queued two
``advance_campaign`` walks. Both read ``DEDUPED``, both called the model, and
only the second one's *transition* was refused - after it had paid for the
parse (~0.06 USD) and thrown the answer away. Every state check in the steps
runs when the step writes, and the paid call sits between the read and the
write on purpose, outside any transaction. So the check that matters has to
come first, and has to cover the whole walk rather than one step: the ethical
review and the render are paid too.

A PostgreSQL advisory lock rather than a column. A column claimed by a worker
that is then killed stays claimed until somebody notices; a session lock dies
with its connection, so a crashed walk releases itself. It is taken with
``pg_try_advisory_lock`` - a second walk is told no at once instead of queueing
behind the first and then re-reading a state the first one already moved.

The connection is held in autocommit for the length of the walk. Holding it
inside a transaction would leave it "idle in transaction" through a model call
that can take a minute, which is the thing ``statement_timeout`` in
:mod:`session` exists to stop.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import text

from cros.infrastructure.postgres.session import get_engine


def lock_key(entity_type: str, entity_id: uuid.UUID) -> int:
    """A signed 64-bit key, stable across processes.

    Python's ``hash`` is salted per process, so two workers would disagree on
    it; the entity type is part of the key because nothing guarantees a clip
    and a campaign never share an id.
    """
    digest = hashlib.sha256(f"{entity_type}:{entity_id}".encode()).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


@contextmanager
def claim_walk(entity_type: str, entity_id: uuid.UUID) -> Iterator[bool]:
    """Yield True if this process now owns the walk, False if another does."""
    key = lock_key(entity_type, entity_id)
    with get_engine().connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        owned = bool(conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": key}).scalar())
        try:
            yield owned
        finally:
            if owned:
                conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": key})
