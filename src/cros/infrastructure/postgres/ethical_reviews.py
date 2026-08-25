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
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from cros.core.clock import Clock, SystemClock
from cros.core.domain.events import Actor
from cros.core.ethical.models import EthicalVerdict
from cros.infrastructure.postgres.models import EthicalClearance, EthicalReview

#: How far back ``find`` looks for a usable verdict. Small on purpose: the
#: rows above a good verdict are retries, and a campaign with more than a
#: handful of them has something wrong with it that a wider scan would hide.
_CACHE_SCAN = 10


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
        cleared: Sequence[str] = (),
    ) -> EthicalReview | None:
        """The most recent *reusable* verdict for this brief under this policy.

        Two rows are skipped rather than served, and both were bugs.

        **A verdict the model never gave.** Every outcome is recorded,
        including the deferrals that exist because the provider timed out. Once
        one of those was on file, "Re-run gates" read it straight back and
        parked the campaign again - the same answer, for ever, on an unchanged
        brief. A five-minute outage became a permanent verdict, and the only
        escape was discarding the campaign. The rows stay (they are evidence of
        what happened) but they are not answers, so they are not served.

        **A verdict taken under a different clearance.** A release granted
        after a review was cached would never be read: the cached park is
        newer than nothing and matches on hash and policy. Comparing the
        cleared set makes the two what they are - answers to different
        questions.

        A handful of rows are read rather than one, because the newest row is
        often the unusable one and the verdict underneath it is still perfectly
        good - which is the case a retry after an outage produces.
        """
        wanted = frozenset(cleared)
        rows = (
            session.execute(
                select(EthicalReview)
                .where(
                    EthicalReview.campaign_id == campaign_id,
                    EthicalReview.content_hash == content_hash,
                    EthicalReview.policy_version == policy_version,
                )
                .order_by(EthicalReview.reviewed_at.desc())
                .limit(_CACHE_SCAN)
            )
            .scalars()
            .all()
        )
        for row in rows:
            payload = row.categories or {}
            if payload.get("llm_status") not in EthicalVerdict.AUTHORITATIVE:
                continue
            if frozenset(payload.get("cleared") or ()) != wanted:
                continue
            return row
        return None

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


class EthicalClearanceStore:
    """What a human released, and for which exact finding.

    Read on the way *into* the gate rather than applied on the way out, which
    is the whole reason the release is safe: the gate re-runs in full, the
    model is asked again about the brief as written, and the release only
    removes the deterministic categories it names. Everything else - another
    category, a harder model verdict, a tightened policy - still parks the
    campaign.
    """

    def __init__(self, clock: Clock | None = None) -> None:
        self._clock = clock or SystemClock()

    def categories_for(
        self,
        session: Session,
        *,
        campaign_id: uuid.UUID,
        content_hash: str,
        policy_version: str,
    ) -> tuple[str, ...]:
        """Every category released for this exact brief under this exact policy.

        The union of the releases rather than the latest one: two flags cleared
        in two conversations are two decisions, and reading only the newest
        would silently un-clear the first.
        """
        rows = (
            session.execute(
                select(EthicalClearance).where(
                    EthicalClearance.campaign_id == campaign_id,
                    EthicalClearance.content_hash == content_hash,
                    EthicalClearance.policy_version == policy_version,
                )
            )
            .scalars()
            .all()
        )
        seen: dict[str, None] = {}
        for row in rows:
            for category in (row.categories or {}).get("cleared") or ():
                if isinstance(category, str):
                    seen.setdefault(category, None)
        return tuple(seen)

    def record(
        self,
        session: Session,
        *,
        campaign_id: uuid.UUID,
        content_hash: str,
        policy_version: str,
        categories: Sequence[str],
        reason: str,
        actor: Actor,
    ) -> EthicalClearance:
        """Append one release. Does not commit - the caller's scope does."""
        row = EthicalClearance(
            campaign_id=campaign_id,
            content_hash=content_hash,
            policy_version=policy_version,
            categories={"cleared": list(categories)},
            reason=reason,
            cleared_by=actor.render(),
            cleared_at=self._clock.now(),
        )
        session.add(row)
        return row


ethical_review_store = EthicalReviewStore()
ethical_clearance_store = EthicalClearanceStore()
