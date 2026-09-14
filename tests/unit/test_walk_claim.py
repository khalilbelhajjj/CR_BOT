"""A second walk of the same entity runs nothing, so it pays for nothing.

Found 2026-09-13: one Google Doc sent twice to ``/drive`` became two walks that
both paid for the brief parse, and the state guard refused the second only when
it tried to write the answer it had already bought.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from cros.infrastructure.postgres.walk_lock import lock_key
from cros.infrastructure.workers import pipeline


def _claim(owned: bool, seen: list[tuple[str, uuid.UUID]] | None = None) -> Any:
    @contextmanager
    def claim(entity_type: str, entity_id: uuid.UUID) -> Iterator[bool]:
        if seen is not None:
            seen.append((entity_type, entity_id))
        yield owned

    return claim


def _walk(owned: bool, calls: list[uuid.UUID], **kwargs: Any) -> pipeline.Walk:
    states = {"value": "DEDUPED"}

    def step(entity_id: uuid.UUID) -> dict[str, Any]:
        calls.append(entity_id)
        states["value"] = "PARSED"
        return {}

    return pipeline._walk(
        uuid.uuid4(),
        steps={"DEDUPED": step},
        read_state=lambda _: states["value"],
        entity_type="campaign",
        max_steps=4,
        claim=_claim(owned, **kwargs),
    )


def test_a_walk_already_running_elsewhere_runs_no_step() -> None:
    calls: list[uuid.UUID] = []

    walk = _walk(False, calls)

    assert calls == []
    assert not walk.moved
    assert walk.finished_in == "DEDUPED"
    assert walk.error is not None and "already advancing" in walk.error


def test_the_owner_walks_as_before() -> None:
    calls: list[uuid.UUID] = []

    walk = _walk(True, calls)

    assert len(calls) == 1
    assert walk.visited == ("DEDUPED", "PARSED")
    assert walk.error is None


def test_the_claim_names_the_entity_being_walked() -> None:
    seen: list[tuple[str, uuid.UUID]] = []

    walk = _walk(True, [], seen=seen)

    assert seen == [("campaign", walk.entity_id)]


def test_the_key_is_stable_and_separates_entity_types() -> None:
    """Python's own hash is salted per process, and two workers must agree."""
    entity = uuid.UUID("01a09a76-62a3-7a55-9ee7-74d9f2cf79c7")

    assert lock_key("campaign", entity) == lock_key("campaign", entity)
    assert lock_key("campaign", entity) != lock_key("clip", entity)
    assert -(2**63) <= lock_key("campaign", entity) < 2**63
