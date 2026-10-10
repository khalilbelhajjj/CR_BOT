"""Engine and session management.

A statement timeout is set on every connection. Without it, one pathological
query can hold a transaction open indefinitely, and in a system whose safety
depends on ``SELECT ... FOR UPDATE`` that is not a slow query - it is a stuck
state machine.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import Engine, create_engine, event, text
from sqlalchemy.orm import Session, sessionmaker

from cros.core.config import Settings, get_settings

_engine: Engine | None = None
_session_factory: sessionmaker[Session] | None = None


def create_db_engine(settings: Settings | None = None) -> Engine:
    settings = settings or get_settings()
    engine = create_engine(
        settings.database_url,
        pool_size=settings.database_pool_size,
        max_overflow=settings.database_max_overflow,
        # Recycle below the typical 5-minute idle cut-off imposed by proxies
        # and container networks, so a worker that has been quiet does not
        # discover a dead socket at the worst moment.
        pool_recycle=280,
        pool_pre_ping=True,
        future=True,
        echo=False,
        # **A connection attempt must not be able to block forever.** Without
        # this, an unreachable host - a container name that does not resolve
        # from wherever the process is actually running - makes every caller
        # hang instead of fail, and a command that hangs is diagnosed hours
        # later than one that errors. Found on 2026-09-07, when a unit test
        # suite stopped dead at 48% rather than reporting anything.
        #
        # Ten seconds is long enough for a cold container to answer and short
        # enough that a person watching a terminal learns something.
        connect_args={"connect_timeout": 10},
    )

    timeout_ms = settings.database_statement_timeout_ms
    idle_ms = settings.database_idle_session_timeout_ms

    @event.listens_for(engine, "connect")
    def _set_statement_timeout(dbapi_connection: object, _record: object) -> None:
        cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
        try:
            cursor.execute(f"SET statement_timeout = {int(timeout_ms)}")
            # A lock wait longer than the statement timeout can never succeed.
            cursor.execute(f"SET lock_timeout = {int(timeout_ms)}")
            # **The only thing that frees a walk lock nobody will release.** An
            # advisory lock lives on its session, and a session whose process
            # froze mid-walk - a laptop lid, 2026-10-09 - is alive, idle, and
            # holding it. See ``Settings.database_idle_session_timeout_ms`` for
            # why this is longer than the sweep task's own limits.
            cursor.execute(f"SET idle_session_timeout = {int(idle_ms)}")
            cursor.execute("SET TIME ZONE 'UTC'")
        finally:
            cursor.close()
        # **Hand the connection back with no transaction open.** psycopg is not
        # in autocommit here, so the three statements above have started one,
        # and a brand-new connection goes straight from this listener to its
        # caller without the pool's reset ever running. A caller that then asks
        # for ``isolation_level="AUTOCOMMIT"`` - which is what
        # :mod:`walk_lock` does to hold an advisory lock - is refused by the
        # driver with *can't change 'autocommit' now: connection in
        # transaction status INTRANS*, and since the walk lock is claimed
        # before any step runs, that refusal stopped **every** campaign,
        # asset and clip walk in the process. Found 2026-09-21 against a
        # database holding 59 campaigns that had never left ``DISCOVERED``.
        dbapi_connection.commit()  # type: ignore[attr-defined]

    return engine


def get_engine() -> Engine:
    global _engine
    if _engine is None:
        _engine = create_db_engine()
    return _engine


def get_session_factory() -> sessionmaker[Session]:
    global _session_factory
    if _session_factory is None:
        _session_factory = sessionmaker(
            bind=get_engine(),
            autoflush=False,
            expire_on_commit=False,
            future=True,
        )
    return _session_factory


@contextmanager
def session_scope() -> Iterator[Session]:
    """Transactional scope. Commits on success, rolls back on any exception.

    Every state transition and its audit event are written inside one of these,
    so an entity can never move without the event that explains why.
    """
    session = get_session_factory()()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def check_connection(session: Session) -> bool:
    """Cheap liveness probe used by ``/ready``."""
    session.execute(text("SELECT 1"))
    return True


def dispose_engine() -> None:
    """Drop the pooled connections. Used on shutdown and between test modules."""
    global _engine, _session_factory
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _session_factory = None
