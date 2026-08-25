"""Shared pytest fixtures.

Unit, contract, security and architecture tests run with no infrastructure at
all - that is the point of the ports-and-fakes design (SPEC 36).

Integration tests need a real PostgreSQL. They are skipped, not failed, when
``CROS_TEST_DATABASE_URL`` is unset, so ``pytest`` is useful on a laptop with
nothing running while CI still exercises the full set.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from datetime import UTC, datetime
from urllib.parse import urlsplit

import pytest
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from cros.core.clock import FrozenClock
from cros.core.config import Settings, reset_settings_cache
from cros.core.correlation import clear_context
from cros.core.ids import SequentialIdGenerator
from cros.infrastructure.fakes import (
    FakeAssistedPublisher,
    FakeBriefParser,
    FakeLLMClient,
    FakeNotificationProvider,
    FakeOfficialPublisher,
    FakeTranscriptionClient,
    InMemoryStorage,
)

TEST_DB_URL_ENV = "CROS_TEST_DATABASE_URL"

#: A fixed instant so that any test asserting on time is reproducible.
FIXED_NOW = datetime(2026, 1, 15, 12, 0, 0, tzinfo=UTC)


def pytest_configure(config: pytest.Config) -> None:
    """A test's ``Settings()`` must mean "a machine with nothing configured".

    ``Settings`` loads ``.env`` by design, and the suite runs from the repo
    root, so every ``Settings()`` built in a test was silently reading the
    developer's own credentials. It stayed invisible for as long as the local
    file held nothing the tests asserted about - then YouTube was configured on
    this machine and three wiring tests began failing on a working tree that
    had not changed, because the process really did hold a YouTube grant.

    The failure mode that matters is the opposite one: a test asserting
    ASSISTED would have *passed* on a machine with a grant if the assertion had
    been written the other way round, and CI would have disagreed with the
    laptop with no code to blame. So the file is taken away from the whole
    suite in one place rather than per test.

    Exported ``CROS_`` variables are deliberately left alone: the integration
    fixtures read ``CROS_TEST_DATABASE_URL`` from the same environment, and a
    variable someone exported for this run is an instruction, unlike a file
    that is merely lying around.
    """
    Settings.model_config["env_file"] = None
    # Fail on the command line rather than three minutes into the run, when
    # the first integration test finally asks for an engine.
    _test_database_url()


# =============================================================================
# Domain fixtures (no I/O)
# =============================================================================


@pytest.fixture
def clock() -> FrozenClock:
    return FrozenClock(FIXED_NOW)


@pytest.fixture
def ids() -> SequentialIdGenerator:
    return SequentialIdGenerator()


@pytest.fixture(autouse=True)
def _clean_correlation_context() -> Iterator[None]:
    """Stop one test's correlation id leaking into the next."""
    clear_context()
    yield
    clear_context()


@pytest.fixture
def test_settings() -> Iterator[Settings]:
    reset_settings_cache()
    settings = Settings(
        env="test",
        database_url="postgresql+psycopg://cros:test@localhost:5432/cros_test",
        redis_url="redis://localhost:6379/1",
        s3_bucket="cros-test",
    )
    yield settings
    reset_settings_cache()


# =============================================================================
# Fakes
# =============================================================================


@pytest.fixture
def storage() -> InMemoryStorage:
    return InMemoryStorage()


@pytest.fixture
def llm() -> FakeLLMClient:
    return FakeLLMClient()


@pytest.fixture
def transcriber() -> FakeTranscriptionClient:
    return FakeTranscriptionClient()


@pytest.fixture
def parser() -> FakeBriefParser:
    return FakeBriefParser()


@pytest.fixture
def notifier() -> FakeNotificationProvider:
    return FakeNotificationProvider()


@pytest.fixture
def official_publisher() -> FakeOfficialPublisher:
    return FakeOfficialPublisher()


@pytest.fixture
def assisted_publisher() -> FakeAssistedPublisher:
    return FakeAssistedPublisher()


# =============================================================================
# Integration: real PostgreSQL
# =============================================================================


#: Set to ``1`` to run the integration suite against a database whose name does
#: not look like a test database. It exists so the refusal below can be
#: overridden deliberately and never by accident.
ALLOW_ANY_DB_ENV = "CROS_TEST_ALLOW_ANY_DATABASE"

_NOT_A_TEST_DATABASE = """{env} points at {name!r}, which does not look like a test database.

The integration suite commits rows and reads the accounts and campaigns
already on file, so running it against a working database corrupts both that
data and its own verdicts. Create one instead:

  docker compose exec postgres psql -U cros -d postgres \
      -c "CREATE DATABASE cros_test OWNER cros;"
  CROS_DATABASE_URL=<...>/cros_test python -m alembic upgrade head

To override deliberately, set {allow}=1.
"""


def _test_database_url() -> str | None:
    """The integration database, refused unless it is one.

    The integration fixtures are not read-only. ``db_session`` rolls back, but
    ``db_session_factory`` commits by design, and every test that reads an
    inventory - the accounts table, the campaigns table - reads *whatever is
    already there*. Pointed at the operator's live database, that suite both
    leaves rows behind and decides differently depending on what the operator
    happens to own: linking one real YouTube channel turned nine passing tests
    red on a working tree nobody had touched, because a brief the fixtures
    expect nobody to qualify for suddenly had a qualifying channel.

    Neither half is a test bug. A suite that writes into production data is a
    data-loss path that has so far been lucky, and a suite whose verdict
    depends on the machine's real inventory is not a suite.

    The check is on the *name* rather than on emptiness, because an empty
    production database is still a production database, and the day it stops
    being empty is not the day to find this out.
    """
    url = os.environ.get(TEST_DB_URL_ENV)
    if not url or os.environ.get(ALLOW_ANY_DB_ENV) == "1":
        return url

    name = urlsplit(url).path.lstrip("/")
    if name and not (name.endswith("_test") or name.startswith("test_")):
        raise pytest.UsageError(
            _NOT_A_TEST_DATABASE.format(env=TEST_DB_URL_ENV, name=name, allow=ALLOW_ANY_DB_ENV)
        )
    return url


@pytest.fixture(scope="session")
def db_engine() -> Iterator[Engine]:
    url = _test_database_url()
    if not url:
        pytest.skip(f"{TEST_DB_URL_ENV} not set; integration tests skipped")

    engine = create_engine(url, pool_pre_ping=True, future=True)
    # The schema is applied by Alembic, never by create_all (SPEC 12).
    with engine.connect() as connection:
        connection.execute(text("SELECT 1"))
    yield engine
    engine.dispose()


@pytest.fixture
def db_session(db_engine: Engine) -> Iterator[Session]:
    """A session whose work is always rolled back.

    Each test runs inside an outer transaction that is discarded at the end, so
    tests never see each other's rows and the database needs no cleanup step
    that could itself fail.
    """
    connection = db_engine.connect()
    transaction = connection.begin()
    factory = sessionmaker(bind=connection, expire_on_commit=False, future=True)
    session = factory()
    try:
        yield session
    finally:
        session.close()
        transaction.rollback()
        connection.close()


@pytest.fixture
def db_session_factory(db_engine: Engine) -> Iterator[sessionmaker[Session]]:
    """A committing session factory for code that manages its own transactions.

    Used by tests of the kill switch and the idempotency store, which must
    genuinely commit for the behaviour under test to be meaningful. Such tests
    are responsible for their own cleanup.
    """
    factory = sessionmaker(bind=db_engine, expire_on_commit=False, future=True)
    yield factory
