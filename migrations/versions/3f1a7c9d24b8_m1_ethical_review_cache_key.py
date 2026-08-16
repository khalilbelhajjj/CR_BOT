"""M1 - carry the brief hash on every ethical verdict

``ethical_reviews`` recorded which policy version produced a verdict but not
which text it judged. That made the cache the state machine relies on
impossible to express: re-entry from ``REVIEW_REQUIRED`` always returns to
``ETHICAL_REVIEW``, so the gate re-runs, and without a content hash the only
choices were to pay for the model again or to trust a verdict that might have
been about a brief since edited.

Adding the column denormalises ``campaigns.content_hash`` on purpose. If a
brief is updated in place, the past verdict stays attached to the words it was
actually reached on, and the cache misses - which is the correct outcome.

Backfill: existing rows inherit their campaign's current hash. That is exact
for every row written before this migration, because until now a campaign row's
brief was written once at ingestion and never modified.

Revision ID: 3f1a7c9d24b8
Revises: 086228c1a042
Create Date: 2026-08-09 11:20:00.000000+00:00

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "3f1a7c9d24b8"
down_revision: str | None = "086228c1a042"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Nullable first: a NOT NULL column cannot be added to a table that may
    # already hold rows without giving them a value.
    op.add_column(
        "ethical_reviews",
        sa.Column("content_hash", sa.String(length=64), nullable=True),
    )
    op.execute(
        """
        UPDATE ethical_reviews AS er
        SET content_hash = c.content_hash
        FROM campaigns AS c
        WHERE c.id = er.campaign_id AND er.content_hash IS NULL
        """
    )
    op.alter_column("ethical_reviews", "content_hash", nullable=False)

    op.create_index(
        "ix_ethical_reviews_cache",
        "ethical_reviews",
        ["campaign_id", "content_hash", "policy_version"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_ethical_reviews_cache", table_name="ethical_reviews")
    op.drop_column("ethical_reviews", "content_hash")
