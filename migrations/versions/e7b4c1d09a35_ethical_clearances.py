"""A human may release a deterministic ethical finding, and only in writing

The gap this closes was found on the first real brief CROS ever parsed, and it
is not exotic. The deterministic layer flagged ``crypto_assets`` on a brief
whose only mention of crypto was a *prohibition* - "do not use #crypto". The
model read it correctly and said so, and could not clear it: the gate's
invariant is that a model may harden a verdict, never soften one. Correct.

The problem was the exit. From ``REVIEW_REQUIRED`` the operator could re-run
the gates (same patterns, same brief, parks again), re-parse (same text, parks
again) or discard. There was no "I looked, it is fine, proceed", so a human who
reviewed a false positive could only loop or abandon a good campaign. Real
briefs list the tags they forbid, and forbidden tags are exactly where
sensitive words live, so this fires constantly.

This table is the release, and its shape is the safety argument:

* it names the **finding**, not the campaign, so a release for one category
  does not carry to another;
* it is scoped to the **brief's hash** and the **policy version**, so editing
  the brief or tightening the policy revokes it without anyone remembering to;
* the **reason is NOT NULL**, and every entry point refuses an empty one - six
  months later that sentence is the whole of why;
* and it is **append-only**, like ``ethical_reviews``: a release is evidence
  about what a person decided on a day.

What it deliberately cannot do: release a ``REJECT``. That lives in the policy
file, and a per-campaign exception would make the file advisory.

Revision ID: e7b4c1d09a35
Revises: c5d9e2a71b64
Create Date: 2026-08-25 18:40:00.000000+00:00

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "e7b4c1d09a35"
down_revision: str | None = "c5d9e2a71b64"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "ethical_clearances",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("campaign_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column("policy_version", sa.String(length=32), nullable=False),
        sa.Column(
            "categories",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("cleared_by", sa.String(length=128), nullable=False),
        sa.Column("cleared_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["campaign_id"],
            ["campaigns.id"],
            name=op.f("fk_ethical_clearances_campaign_id_campaigns"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ethical_clearances")),
    )
    op.create_index(
        "ix_ethical_clearances_campaign_id", "ethical_clearances", ["campaign_id"], unique=False
    )
    op.create_index(
        op.f("ix_ethical_clearances_created_at"), "ethical_clearances", ["created_at"], unique=False
    )
    op.create_index(
        "ix_ethical_clearances_lookup",
        "ethical_clearances",
        ["campaign_id", "content_hash", "policy_version"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_ethical_clearances_lookup", table_name="ethical_clearances")
    op.drop_index(op.f("ix_ethical_clearances_created_at"), table_name="ethical_clearances")
    op.drop_index("ix_ethical_clearances_campaign_id", table_name="ethical_clearances")
    op.drop_table("ethical_clearances")
