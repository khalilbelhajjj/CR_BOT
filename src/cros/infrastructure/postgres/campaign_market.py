"""Recording and reading what a campaign's listing page said (SPEC 18).

Snapshots in, latest out. There is deliberately no update: the point of the
table is that a pool which was 14% spent last week and 90% spent today has a
history, and a row rewritten in place would have thrown it away.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from cros.core.domain.enums import EvidenceSource
from cros.core.economics.market import MarketSnapshot
from cros.core.ports.usage import Money
from cros.infrastructure.postgres.models import CampaignMarket


class CampaignMarketStore:
    def record(
        self,
        session: Session,
        campaign_id: uuid.UUID,
        snapshot: MarketSnapshot,
        *,
        observed_at: datetime,
        evidence_source: EvidenceSource = EvidenceSource.HUMAN_ENTRY,
        note: str | None = None,
    ) -> CampaignMarket:
        """Write down one reading of the page. Does not commit."""
        pool_total = snapshot.pool_total
        pool_spent = snapshot.pool_spent
        # Either amount carries the currency; a pool with neither has none.
        money = pool_total or pool_spent
        currency = money.currency if money is not None else None

        row = CampaignMarket(
            campaign_id=campaign_id,
            observed_at=observed_at,
            evidence_source=evidence_source.value,
            approval_rate=snapshot.approval_rate,
            pool_total=pool_total.amount if pool_total else None,
            pool_spent=pool_spent.amount if pool_spent else None,
            currency=currency,
            submissions=snapshot.submissions,
            top_submission_views=snapshot.top_submission_views,
            total_views=snapshot.total_views,
            minimum_views=snapshot.minimum_views,
            note=note,
        )
        session.add(row)
        session.flush()
        return row

    def latest(self, session: Session, campaign_id: uuid.UUID) -> MarketSnapshot | None:
        """The most recent reading, or ``None`` when nobody has looked.

        ``None`` rather than an empty snapshot: "nobody has read the page" and
        "the page said nothing" are different facts, and the assessment treats
        them differently.
        """
        row = session.execute(
            select(CampaignMarket)
            .where(CampaignMarket.campaign_id == campaign_id)
            .order_by(CampaignMarket.observed_at.desc())
            .limit(1)
        ).scalar_one_or_none()
        return None if row is None else self.snapshot_of(row)

    @staticmethod
    def snapshot_of(row: CampaignMarket) -> MarketSnapshot:
        currency = row.currency or "USD"
        return MarketSnapshot(
            approval_rate=_decimal(row.approval_rate),
            pool_total=_money(row.pool_total, currency),
            pool_spent=_money(row.pool_spent, currency),
            submissions=row.submissions,
            top_submission_views=row.top_submission_views,
            total_views=row.total_views,
            minimum_views=row.minimum_views,
        )


def _money(amount: Decimal | None, currency: str) -> Money | None:
    return None if amount is None else Money(amount=amount, currency=currency)


def _decimal(value: Decimal | None) -> Decimal | None:
    return None if value is None else Decimal(str(value))


campaign_market_store = CampaignMarketStore()
