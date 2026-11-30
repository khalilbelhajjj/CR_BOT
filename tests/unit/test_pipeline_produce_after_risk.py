"""The walk asks for the clips right after the risk gate.

Operator, 2026-11-30: *"lorsque j'appuie sur approuve il commence a faire le
decoupage montage tout"*. The risk gate is where an approved card used to stop
("Target platform is outside the brief"), so the question "did a person press
Approve?" is asked as soon as it has answered - whatever it answered. Whether
the answer is yes is ``production_tasks``' business, tested against
PostgreSQL in ``tests/integration/test_production.py``.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from cros.core.risk import RiskContext
from cros.infrastructure.workers import pipeline, production_tasks


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []

    def risk(campaign_id: uuid.UUID, types: Any, context: Any) -> dict[str, Any]:
        seen.append("risk")
        return {"state": "REVIEW_REQUIRED"}

    monkeypatch.setattr(pipeline, "_publishing", RiskContext())
    monkeypatch.setattr(pipeline, "_assessable_types", lambda campaign_id: ())
    monkeypatch.setattr(pipeline, "risk_context_for", lambda campaign_id: RiskContext())
    monkeypatch.setattr(pipeline, "risk_review_campaign_guarded", risk)
    return seen


def test_production_is_asked_for_after_the_risk_gate_answers(
    calls: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def produce(campaign_id: uuid.UUID) -> bool:
        calls.append("produce")
        return True

    monkeypatch.setattr(production_tasks, "produce_if_approved", produce)

    assert pipeline._risk_step(uuid.uuid4()) == {"state": "REVIEW_REQUIRED"}
    assert calls == ["risk", "produce"]


def test_a_failure_to_queue_the_clips_never_fails_the_gate(
    calls: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The verdict is committed by then; the walk must carry on reporting it."""

    def produce(campaign_id: uuid.UUID) -> bool:
        raise RuntimeError("broker down")

    monkeypatch.setattr(production_tasks, "produce_if_approved", produce)

    assert pipeline._risk_step(uuid.uuid4()) == {"state": "REVIEW_REQUIRED"}
    assert calls == ["risk"]
