"""Which cached ethical verdict may be served instead of asking again.

Against PostgreSQL because the question is which *row* comes back. Added
2026-10-22 when the gate's model was being replaced: a verdict is the opinion
of the model that gave it, so another model must not be handed it as its own.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy.orm import Session

from cros.core.domain.enums import Verdict
from cros.core.ethical.models import EthicalVerdict
from cros.infrastructure.postgres.ethical_reviews import ethical_review_store
from cros.infrastructure.postgres.models import Campaign

pytestmark = pytest.mark.integration

POLICY = "3.0+test"
HASH = "c" * 64


def _campaign(session: Session) -> uuid.UUID:
    campaign = Campaign(
        source="cache-test",
        external_id=f"ext-{uuid.uuid4().hex[:12]}",
        title="Cache test campaign",
        raw_brief="Clip the podcast.",
        content_hash=HASH,
        state="REVIEW_REQUIRED",
        discovered_at=datetime.now(UTC),
    )
    session.add(campaign)
    session.flush()
    return campaign.id


def _record(session: Session, campaign_id: uuid.UUID, verdict: EthicalVerdict) -> None:
    ethical_review_store.record(
        session, campaign_id=campaign_id, content_hash=HASH, verdict=verdict
    )
    session.flush()


def _by(model: str | None, verdict: Verdict, status: str = "ok") -> EthicalVerdict:
    return EthicalVerdict(
        verdict=verdict,
        reasoning="test",
        policy_version=POLICY,
        llm_model=model,
        llm_status=status,
    )


def _find(session: Session, campaign_id: uuid.UUID, model: str | None) -> Verdict | None:
    row = ethical_review_store.find(
        session,
        campaign_id=campaign_id,
        content_hash=HASH,
        policy_version=POLICY,
        llm_model=model,
    )
    return None if row is None else Verdict(row.verdict)


def test_another_models_verdict_is_not_served_as_this_ones(db_session: Session) -> None:
    campaign_id = _campaign(db_session)
    _record(db_session, campaign_id, _by("ollama:llama3.1", Verdict.REVIEW_REQUIRED))

    assert _find(db_session, campaign_id, "ollama:qwen3:8b") is None
    assert _find(db_session, campaign_id, "ollama:llama3.1") is Verdict.REVIEW_REQUIRED


def test_a_deterministic_verdict_holds_whichever_model_asks(db_session: Session) -> None:
    campaign_id = _campaign(db_session)
    _record(
        db_session,
        campaign_id,
        _by(None, Verdict.REJECT, status="skipped_deterministic_reject"),
    )

    assert _find(db_session, campaign_id, "ollama:qwen3:8b") is Verdict.REJECT


def test_a_caller_that_does_not_know_its_model_is_served_as_before(
    db_session: Session,
) -> None:
    campaign_id = _campaign(db_session)
    _record(db_session, campaign_id, _by("ollama:llama3.1", Verdict.APPROVE))

    assert _find(db_session, campaign_id, None) is Verdict.APPROVE
