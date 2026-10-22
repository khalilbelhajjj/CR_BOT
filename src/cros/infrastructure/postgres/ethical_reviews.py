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
from cros.infrastructure.postgres.models import EthicalReview, GateClearance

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
        llm_model: str | None = None,
    ) -> EthicalReview | None:
        """The most recent *reusable* verdict for this brief under this policy.

        Three rows are skipped rather than served, and all three were bugs.

        **A verdict another model gave.** ``llm_model`` is the reviewer asking.
        A row a different model wrote is that model's opinion, and serving it
        made switching models a no-op on every campaign already reviewed - found
        2026-10-22 replacing ``llama3.1``, which had deferred 85 of 88 briefs.
        A row with no model is the deterministic layer's and holds for anyone.
        ``None`` here (a caller that does not know its model) skips nothing.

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
            if llm_model is not None and row.llm_model not in (None, llm_model):
                continue
            payload = row.categories or {}
            if payload.get("llm_status") not in EthicalVerdict.AUTHORITATIVE:
                continue
            if frozenset(payload.get("cleared") or ()) != wanted:
                continue
            return row
        return None

    def latest(
        self,
        session: Session,
        *,
        campaign_id: uuid.UUID,
        content_hash: str,
        policy_version: str,
    ) -> EthicalReview | None:
        """The most recent verdict the model actually gave, whatever was released.

        A different question from :meth:`find`, and the difference matters.
        ``find`` asks "may I serve this instead of asking again?", so it
        compares the clearance the caller is asking *with*. This asks "what
        does the file say about this brief?", which is what a card needs before
        it can offer anything - and the answer must not change depending on
        what somebody has already released, or an operator who cleared one
        finding would be told there is nothing left to look at.
        """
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
            if (row.categories or {}).get("llm_status") in EthicalVerdict.AUTHORITATIVE:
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


class GateClearanceStore:
    """What a human released, and for which exact finding.

    Read on the way *into* a gate rather than applied on the way out, which is
    the whole reason a release is safe: the gate re-runs in full and the
    release only removes the findings it names. Everything else - another
    category, a harder model verdict, a tightened policy, a different risk
    factor - still parks the campaign.

    One store for every gate: the row shape is "a human looked at this finding
    on this brief under this policy and wrote down why", which is the same fact
    whichever gate produced the finding. What differs is which findings a gate
    will accept a release for, and that belongs to the gate.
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
                select(GateClearance).where(
                    GateClearance.campaign_id == campaign_id,
                    GateClearance.content_hash == content_hash,
                    GateClearance.policy_version == policy_version,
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
    ) -> GateClearance:
        """Append one release. Does not commit - the caller's scope does."""
        row = GateClearance(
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
gate_clearance_store = GateClearanceStore()
