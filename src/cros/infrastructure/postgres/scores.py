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
from collections.abc import Sequence
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.orm import Session

from cros.core.domain.enums import (
    ConfidenceLevel,
    ContentType,
    SaturationLevel,
    ScoreVerdict,
)
from cros.core.domain.rules_spec import PayoutModel
from cros.core.economics.models import CampaignScore as Score
from cros.core.economics.models import ScoreFactor, ScoreImpact
from cros.core.ports.usage import Money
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

    def current_many(
        self, session: Session, campaign_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, CampaignScore]:
        """:meth:`current`, for a batch, in one query.

        The sweeper's reason for existing in this form: it ranks up to a
        hundred candidates per tick and a per-entity ``current`` would make
        ordering the batch cost a hundred round trips. ``DISTINCT ON`` is
        PostgreSQL's, which is the only database this project runs on and the
        one whose ordering guarantee makes "newest per campaign" a single scan.

        Campaigns with no score are simply absent from the mapping. There is no
        placeholder row: "never scored" is a different fact from any verdict,
        and the ranking has a place for it.
        """
        if not campaign_ids:
            return {}
        rows = (
            session.execute(
                select(CampaignScore)
                .where(CampaignScore.campaign_id.in_(list(campaign_ids)))
                .ext(distinct_on(CampaignScore.campaign_id))
                .order_by(CampaignScore.campaign_id, CampaignScore.scored_at.desc())
            )
            .scalars()
            .all()
        )
        return {row.campaign_id: row for row in rows}

    @staticmethod
    def score_of(row: CampaignScore) -> Score:
        """Rehydrate the stored score into the domain object.

        The mirror of ``CampaignRulesStore.spec_of``, and it exists for the
        same reason: the control plane ranks and renders scores, and it must do
        so through ``cros.core.economics`` rather than by reading columns. A
        second renderer working off the ORM row is how the operator's queue
        and the CLI end up disagreeing about what "best" means.

        ``None`` survives as ``None`` in every optional field. Rehydrating an
        absent cost as zero here would undo, in one line, the distinction the
        engine and the schema both go out of their way to keep.
        """
        currency = row.currency
        return Score(
            verdict=ScoreVerdict(row.verdict),
            content_type=ContentType(row.content_type),
            payout_model=PayoutModel(row.payout_model),
            currency=currency,
            cost_per_clip=_money(row.cost_per_clip, currency),
            revenue_per_unit=_money(row.revenue_per_unit, currency),
            margin_per_unit=_money(row.margin_per_unit, currency),
            break_even_views=row.break_even_views,
            brief_minimum_views=row.brief_minimum_views,
            capacity_posts=row.capacity_posts,
            saturation=SaturationLevel(row.saturation),
            confidence=ConfidenceLevel(row.confidence),
            observation_count=row.observation_count,
            expected_value=_money(row.expected_value, currency),
            factors=tuple(
                ScoreFactor(
                    code=str(factor["code"]),
                    label=str(factor["label"]),
                    impact=ScoreImpact(factor["impact"]),
                    detail=str(factor["detail"]),
                )
                for factor in row.factors
            ),
            policy_version=row.policy_version,
            scored_at=row.scored_at,
        )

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


def _money(amount: Decimal | None, currency: str) -> Money | None:
    """An absent amount stays absent. ``None`` is never a zero."""
    return None if amount is None else Money(amount, currency)


score_store = ScoreStore()
