"""M2 - record what each campaign is worth doing

``SCORING`` was reachable and nothing consumed it: the pipeline walked a
campaign through four gates and stopped at the door of an economic engine that
had nowhere to write. This table is that place.

Append-only and versioned, following ``ethical_reviews`` rather than
``campaign_rules``. Re-scoring after a price change must not overwrite the score
a past decision was taken under - ``policy_version`` and ``rules_content_hash``
together say which cost model judged which brief, and a row that could be
updated in place would make both meaningless.

A table rather than the audit event alone because the ranked recommendation list
has to be *queried*. ``events`` is append-only evidence protected by a trigger;
building the operator's daily list on it would turn the evidence log into a
load-bearing query surface.

**Nearly every value column is nullable, deliberately.** NULL means "could not
be derived from what the brief said", never zero. ``capacity_posts`` NULL is "no
posting rate is stated anywhere"; ``capacity_posts`` 0 is "the budget is spent
today". ``cost_per_clip`` NULL is "this production type has no recipe", which
must not look like a clip that costs nothing. Encoding either absence as 0 would
put a fabricated number in a decision record.

``break_even_views`` is a bigint rather than an int because it is unbounded by
construction: a small enough rate against a real cost produces an arbitrarily
large figure, and the honest answer there is a large number that then fails the
policy's reach ceiling - not an overflow.

Revision ID: 7c4e1b9a52d3
Revises: 3f1a7c9d24b8
Create Date: 2026-08-16 10:00:00.000000+00:00

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "7c4e1b9a52d3"
down_revision: str | None = "3f1a7c9d24b8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "campaign_scores",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("campaign_id", sa.UUID(), nullable=False),
        sa.Column("rules_content_hash", sa.String(length=64), nullable=False),
        sa.Column("content_type", sa.String(length=32), nullable=False),
        sa.Column("verdict", sa.String(length=32), nullable=False),
        sa.Column("payout_model", sa.String(length=32), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("cost_per_clip", sa.Numeric(precision=18, scale=6), nullable=True),
        sa.Column("revenue_per_unit", sa.Numeric(precision=18, scale=6), nullable=True),
        sa.Column("margin_per_unit", sa.Numeric(precision=18, scale=6), nullable=True),
        sa.Column("break_even_views", sa.BigInteger(), nullable=True),
        sa.Column("brief_minimum_views", sa.BigInteger(), nullable=True),
        sa.Column("capacity_posts", sa.Integer(), nullable=True),
        sa.Column("saturation", sa.String(length=16), nullable=False),
        sa.Column("confidence", sa.String(length=16), nullable=False),
        sa.Column("observation_count", sa.Integer(), nullable=False),
        sa.Column("expected_value", sa.Numeric(precision=18, scale=6), nullable=True),
        sa.Column(
            "factors",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("policy_version", sa.String(length=32), nullable=False),
        sa.Column("scored_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "content_type IN ('A_DIRECT_CLIP', 'B_CREATIVE_CLIP', 'C_CAMPAIGN_SPECIFIC', "
            "'D_NO_MODIFICATION', 'E_AI_UGC')",
            name=op.f("ck_campaign_scores_content_type_valid"),
        ),
        sa.CheckConstraint(
            "verdict IN ('VIABLE', 'NOT_WORTHWHILE', 'UNSCOREABLE')",
            name=op.f("ck_campaign_scores_verdict_valid"),
        ),
        sa.CheckConstraint(
            "saturation IN ('UNKNOWN', 'LOW', 'MEDIUM', 'HIGH')",
            name=op.f("ck_campaign_scores_saturation_valid"),
        ),
        sa.CheckConstraint(
            "confidence IN ('NO_DATA', 'LOW', 'MEDIUM', 'HIGH')",
            name=op.f("ck_campaign_scores_confidence_valid"),
        ),
        sa.ForeignKeyConstraint(
            ["campaign_id"],
            ["campaigns.id"],
            name=op.f("fk_campaign_scores_campaign_id_campaigns"),
            # CASCADE like campaign_rules and ethical_reviews: a score is a
            # statement about a campaign and has no meaning without it.
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_campaign_scores")),
    )
    # "The current score for this campaign" - ORDER BY scored_at DESC LIMIT 1.
    op.create_index(
        "ix_campaign_scores_campaign_scored_at",
        "campaign_scores",
        ["campaign_id", sa.text("scored_at DESC")],
        unique=False,
    )
    # The ranked list the CLI and M5's approval queue both read.
    op.create_index(
        "ix_campaign_scores_verdict_scored_at",
        "campaign_scores",
        ["verdict", "scored_at"],
        unique=False,
    )
    op.create_index(
        op.f("ix_campaign_scores_created_at"), "campaign_scores", ["created_at"], unique=False
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_campaign_scores_created_at"), table_name="campaign_scores")
    op.drop_index("ix_campaign_scores_verdict_scored_at", table_name="campaign_scores")
    op.drop_index("ix_campaign_scores_campaign_scored_at", table_name="campaign_scores")
    op.drop_table("campaign_scores")
