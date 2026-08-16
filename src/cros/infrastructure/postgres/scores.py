"""Storage for economic scores (SPEC 18, SPEC 46).

Append-only, following ``ethical_reviews``: a score is evidence of a decision
taken under one price table, and re-scoring after a price change writes a new
row rather than editing the old one. ``current`` is therefore "the newest", not
"the one flagged current" - there is no flag to get out of step with reality.

Reads exist here because the recommendation list has to be queried and the audit
log must not be a query surface. ``events`` is protected by an append-only
trigger precisely so it can be trusted as evidence; joining the operator's daily
list to it would make that evidence load-bearing and, eventually, negotiable.

Nothing in this module commits. The caller's ``session_scope`` owns the
transaction, so a score and the state transition it justifies either both land
or neither does.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from cros.core.domain.enums import ScoreVerdict
from cros.core.economics.models import CampaignScore as Score
from cros.infrastructure.postgres.models import CampaignScore


class ScoreStore:
    """Writer and reader over ``campaign_scores``."""

    def record(
        self,
        session: Session,
        *,
        campaign_id: uuid.UUID,
        rules_content_hash: str,
        score: Score,
    ) -> CampaignScore:
        """Append one score. Does not commit - the caller's scope does.

        Every optional figure is written exactly as the engine produced it,
        ``None`` included. Substituting a zero for an unknown here would undo
        the one thing the engine is careful about.
        """
        row = CampaignScore(
            campaign_id=campaign_id,
            rules_content_hash=rules_content_hash,
            content_type=score.content_type.value,
            verdict=score.verdict.value,
            payout_model=score.payout_model.value,
            currency=score.currency,
            cost_per_clip=None if score.cost_per_clip is None else score.cost_per_clip.amount,
            revenue_per_unit=(
                None if score.revenue_per_unit is None else score.revenue_per_unit.amount
            ),
            margin_per_unit=(
                None if score.margin_per_unit is None else score.margin_per_unit.amount
            ),
            break_even_views=score.break_even_views,
            brief_minimum_views=score.brief_minimum_views,
            capacity_posts=score.capacity_posts,
            saturation=score.saturation.value,
            confidence=score.confidence.value,
            observation_count=score.observation_count,
            expected_value=None if score.expected_value is None else score.expected_value.amount,
            factors=[factor.payload() for factor in score.factors],
            policy_version=score.policy_version,
            scored_at=score.scored_at,
        )
        session.add(row)
        return row

    def current(self, session: Session, campaign_id: uuid.UUID) -> CampaignScore | None:
        """The most recent score for one campaign, whatever its verdict.

        Includes parked and abandoned scores on purpose: "why was this not
        recommended?" is the question asked most often, and answering it needs
        the row that said so.
        """
        return session.execute(
            select(CampaignScore)
            .where(CampaignScore.campaign_id == campaign_id)
            .order_by(CampaignScore.scored_at.desc())
            .limit(1)
        ).scalar_one_or_none()

    def recommended(self, session: Session, *, limit: int = 20) -> list[CampaignScore]:
        """The newest viable scores, most recent first.

        Deliberately *not* ranked here. Ordering is
        ``cros.core.economics.ranking``'s job, on the domain objects, so that the
        CLI and M5's approval queue cannot drift into two different notions of
        "best" - one written in Python and one in SQL.
        """
        return list(
            session.execute(
                select(CampaignScore)
                .where(CampaignScore.verdict == ScoreVerdict.VIABLE.value)
                .order_by(CampaignScore.scored_at.desc())
                .limit(limit)
            )
            .scalars()
            .all()
        )


score_store = ScoreStore()
