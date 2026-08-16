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


def _test_database_url() -> str | None:
    return os.environ.get(TEST_DB_URL_ENV)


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
