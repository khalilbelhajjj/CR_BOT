"""The walk claim against a real PostgreSQL, because the unit test fakes it.

The same entity claimed from two connections must be refused on the second,
and a finished walk must hand the claim back - a lock that is never released is
a campaign nothing can advance again.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest
from sqlalchemy import Engine

from cros.infrastructure.postgres import session as session_module
from cros.infrastructure.postgres.walk_lock import claim_walk


@pytest.fixture
def wired(db_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(session_module, "_engine", db_engine)
    yield


@pytest.mark.usefixtures("wired")
class TestTheClaim:
    def test_a_second_claim_on_the_same_entity_is_refused(self) -> None:
        entity = uuid.uuid4()

        with claim_walk("campaign", entity) as first, claim_walk("campaign", entity) as second:
            assert first is True
            assert second is False

    def test_the_claim_is_handed_back_when_the_walk_ends(self) -> None:
        entity = uuid.uuid4()

        with claim_walk("campaign", entity) as first:
            assert first
        with claim_walk("campaign", entity) as again:
            assert again

    def test_the_claim_is_handed_back_when_the_walk_raises(self) -> None:
        entity = uuid.uuid4()

        with pytest.raises(RuntimeError), claim_walk("campaign", entity):
            raise RuntimeError("a step crashed")
        with claim_walk("campaign", entity) as again:
            assert again

    def test_different_entities_do_not_block_each_other(self) -> None:
        with (
            claim_walk("campaign", uuid.uuid4()) as one,
            claim_walk("campaign", uuid.uuid4()) as two,
        ):
            assert one and two
