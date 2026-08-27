"""What a campaign's own listing page said, at one moment

A brief states the terms - rate, minimum views, cap - and says nothing about
whether anybody is clearing them. That lives on the campaign's listing page:
how much of the pool is spent, how many creators submitted, what the best of
them earned, and what fraction of submissions is approved.

Those numbers decide profitability more than the rate does. The operator worked
it out by hand once: Boxer AI paid $1 per thousand views and needed 30,000 for
its first dollar, and the best clipper on the whole campaign was at 205 views.
AiXFunded paid $6, needed 2,000, and its best was at 10,847. Reading the rate
alone gets that backwards.

**Snapshots, not a mutable row**, for the reason ``metrics`` is: a pool that was
14% spent last week and 90% spent today is a fact about the campaign, and a row
updated in place would erase it. Every column is nullable because every one of
them can genuinely be absent, and a page that does not publish its approval rate
is not a page reporting zero.

Money is stored the way every other amount in this schema is, so a pool in
euros and a pool in dollars cannot be added by accident.

Revision ID: c8a2f47d91e3
Revises: d7e41b93c60a
Create Date: 2026-08-27 01:45:00.000000+00:00

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "c8a2f47d91e3"
down_revision: str | None = "d7e41b93c60a"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

MONEY = sa.Numeric(18, 6)


def upgrade() -> None:
    op.create_table(
        "campaign_market",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "campaign_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("campaigns.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "evidence_source",
            sa.String(32),
            nullable=False,
            comment="How this reached CROS. HUMAN_ENTRY until a platform publishes it.",
        ),
        sa.Column(
            "approval_rate",
            sa.Numeric(6, 4),
            nullable=True,
            comment="A fraction between 0 and 1. 0.1400 is the 14% a page displays.",
        ),
        sa.Column("pool_total", MONEY, nullable=True),
        sa.Column("pool_spent", MONEY, nullable=True),
        sa.Column("currency", sa.String(3), nullable=True),
        sa.Column("submissions", sa.BigInteger(), nullable=True),
        sa.Column(
            "top_submission_views",
            sa.BigInteger(),
            nullable=True,
            comment=(
                "Views on the best submission the page shows. The single most "
                "informative number on it, and one no brief states."
            ),
        ),
        sa.Column("total_views", sa.BigInteger(), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.create_index(
        "ix_campaign_market_campaign_observed",
        "campaign_market",
        ["campaign_id", "observed_at"],
    )
    op.create_check_constraint(
        "ck_campaign_market_approval_rate_is_a_fraction",
        "campaign_market",
        "approval_rate IS NULL OR (approval_rate >= 0 AND approval_rate <= 1)",
    )
    op.create_check_constraint(
        "ck_campaign_market_counts_not_negative",
        "campaign_market",
        (
            "(submissions IS NULL OR submissions >= 0) AND "
            "(top_submission_views IS NULL OR top_submission_views >= 0) AND "
            "(total_views IS NULL OR total_views >= 0)"
        ),
    )
    op.create_check_constraint(
        # An amount with no currency cannot be compared with anything, and a
        # currency with no amount says nothing. Neither half is usable alone.
        "ck_campaign_market_money_has_currency",
        "campaign_market",
        "(pool_total IS NULL AND pool_spent IS NULL) OR currency IS NOT NULL",
    )


def downgrade() -> None:
    op.drop_index("ix_campaign_market_campaign_observed", table_name="campaign_market")
    op.drop_table("campaign_market")
