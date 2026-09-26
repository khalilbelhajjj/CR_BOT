"""The title repair against a real database, through the command.

The decision is unit-tested; what only a database can show is the half that
writes: that a run without ``--write`` leaves every row exactly as it was, that
a run with it keeps the page's own title on ``extra``, and that running it twice
does not record the trimmed title as the given one - which would quietly destroy
the thing the key exists to preserve.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime

import pytest
from sqlalchemy import Engine, delete, select
from sqlalchemy.orm import Session, sessionmaker

from cros.campaign.discovery.retitle import TITLE_AS_GIVEN
from cros.cli import discover as cli
from cros.infrastructure.postgres import session as session_module
from cros.infrastructure.postgres.models import Campaign

pytestmark = pytest.mark.integration

GIVEN = "Join Drake Campaign | CLIPPING | CLIPPING"
TRIMMED = "Join Drake Campaign"


@pytest.fixture
def factory(db_engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=db_engine, expire_on_commit=False, future=True)


@pytest.fixture
def wired(
    db_engine: Engine,
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The command commits, so it cannot run on the rollback session."""
    monkeypatch.setattr(session_module, "_engine", db_engine)
    monkeypatch.setattr(session_module, "_session_factory", factory)


@pytest.fixture
def campaign(factory: sessionmaker[Session]) -> Iterator[uuid.UUID]:
    session = factory()
    row = Campaign(
        source="listing:clipping.net",
        external_id=f"ext-{uuid.uuid4().hex[:12]}",
        url="https://clipping.net/c/drake",
        title=GIVEN,
        raw_brief="pays per 100k views",
        content_hash=uuid.uuid4().hex,
        state="REVIEW_REQUIRED",
        discovered_at=datetime.now(UTC),
        extra={"site": "clipping.net"},
    )
    session.add(row)
    session.commit()
    created = row.id
    session.close()
    yield created
    session = factory()
    try:
        session.execute(delete(Campaign).where(Campaign.id == created))
        session.commit()
    finally:
        session.close()


def _row(factory: sessionmaker[Session], campaign_id: uuid.UUID) -> Campaign:
    session = factory()
    try:
        return session.execute(select(Campaign).where(Campaign.id == campaign_id)).scalar_one()
    finally:
        session.close()


class TestShowing:
    def test_without_write_nothing_changes(
        self,
        wired: None,
        factory: sessionmaker[Session],
        campaign: uuid.UUID,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        assert cli.main(["--retitle"]) == 0

        printed = capsys.readouterr().out
        assert TRIMMED in printed
        assert "Nothing was written" in printed
        stored = _row(factory, campaign)
        assert stored.title == GIVEN
        assert TITLE_AS_GIVEN not in stored.extra


class TestWriting:
    def test_the_trim_is_kept_and_the_given_title_survives(
        self,
        wired: None,
        factory: sessionmaker[Session],
        campaign: uuid.UUID,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        assert cli.main(["--retitle", "--write"]) == 0

        stored = _row(factory, campaign)
        assert stored.title == TRIMMED
        assert stored.extra[TITLE_AS_GIVEN] == GIVEN
        # Whatever else was on extra is still there: a repair that dropped the
        # listing facts to save a title would be a bad trade.
        assert stored.extra["site"] == "clipping.net"
        assert "trimmed" in capsys.readouterr().out

    def test_a_second_run_finds_nothing_and_keeps_the_first_answer(
        self,
        wired: None,
        factory: sessionmaker[Session],
        campaign: uuid.UUID,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """The pass is idempotent, and that matters for one reason beyond
        tidiness: a second write must not overwrite ``title_as_given`` with the
        title the first one produced."""
        assert cli.main(["--retitle", "--write"]) == 0
        capsys.readouterr()

        assert cli.main(["--retitle", "--write"]) == 0

        stored = _row(factory, campaign)
        assert stored.title == TRIMMED
        assert stored.extra[TITLE_AS_GIVEN] == GIVEN
        # Asserted as "this campaign is not offered again" rather than as "the
        # pass found nothing": the integration database is shared, and what
        # another row needs is not this test's subject.
        assert GIVEN not in capsys.readouterr().out
