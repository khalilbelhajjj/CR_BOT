"""Storage and cache for EthicalGate verdicts (SPEC 5).

The cache key is ``(campaign_id, content_hash, policy_version)``. All three
matter:

* **content_hash** - the same campaign rediscovered with an edited brief is a
  different question, and must be asked again.
* **policy_version** - it carries a digest of the policy file, so tightening a
  category invalidates every verdict taken under the looser one automatically.
  Nobody has to remember to purge anything.

The cache is what makes the state machine's re-entry rule affordable. A
campaign parked in ``REVIEW_REQUIRED`` re-enters the pipeline at
``ETHICAL_REVIEW``, not at the gate it was parked at, so earlier gates re-run -
and on an unchanged brief under an unchanged policy that re-run is a single
indexed SELECT rather than another paid call.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from cros.core.clock import Clock, SystemClock
from cros.core.ethical.models import EthicalVerdict
from cros.infrastructure.postgres.models import EthicalReview


class EthicalReviewStore:
    def __init__(self, clock: Clock | None = None) -> None:
        self._clock = clock or SystemClock()

    def find(
        self,
        session: Session,
        *,
        campaign_id: uuid.UUID,
        content_hash: str,
        policy_version: str,
    ) -> EthicalReview | None:
        """The most recent verdict for this exact brief under this exact policy."""
        return session.execute(
            select(EthicalReview)
            .where(
                EthicalReview.campaign_id == campaign_id,
                EthicalReview.content_hash == content_hash,
                EthicalReview.policy_version == policy_version,
            )
            .order_by(EthicalReview.reviewed_at.desc())
            .limit(1)
        ).scalar_one_or_none()

    def record(
        self,
        session: Session,
        *,
        campaign_id: uuid.UUID,
        content_hash: str,
        verdict: EthicalVerdict,
    ) -> EthicalReview:
        """Append a verdict. Does not commit - the caller's scope does.

        The prompt and the raw response are stored in full. They are what makes
        a decision defensible months later, when the model has been replaced and
        "the old model said it was fine" is not an answer anybody accepts.
        """
        row = EthicalReview(
            campaign_id=campaign_id,
            content_hash=content_hash,
            verdict=verdict.verdict.value,
            deterministic_rule=verdict.deterministic_rule,
            categories=verdict.categories_payload(),
            reasoning=verdict.reasoning,
            llm_model=verdict.llm_model,
            llm_prompt=verdict.llm_prompt,
            llm_response=verdict.llm_response,
            policy_version=verdict.policy_version,
            reviewed_at=self._clock.now(),
        )
        session.add(row)
        return row


ethical_review_store = EthicalReviewStore()
