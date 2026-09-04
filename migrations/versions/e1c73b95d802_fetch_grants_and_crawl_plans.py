"""Written consent to read a platform, and what CROS does with it

Campaign discovery has been manual since M1, and the reason was researched
rather than assumed (2026-08-27): the platforms that list clipping campaigns
publish no discovery endpoint, and their terms prohibit reading the pages by
machine *"without our written consent"*. That clause names the thing that lifts
it. These two tables are what makes the lifting checkable.

``fetch_grants`` is correspondence, transcribed. Who granted it, on what date,
where the written reply can be read, which paths it covers, what rate the
operator undertook, and under what user-agent the platform will see us. A
missing row is a refusal - which is the state every platform is in until
somebody records otherwise, and why this cannot be turned on by accident.

``crawl_plans`` is ours: which page to read and which of its links are
campaigns. Kept apart from the grant deliberately. The grant is evidence in a
disagreement and nobody should be editing it because a menu moved; the plan is
the thing that changes when a menu moves. A plan whose domain has no live grant
never runs, so a plan can be written the day before consent arrives and does
nothing until it does.

Revision ID: e1c73b95d802
Revises: d4f8b1a63c50
Create Date: 2026-09-01 13:30:00.000000+00:00

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "e1c73b95d802"
down_revision: str | None = "d4f8b1a63c50"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "fetch_grants",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "domain",
            sa.String(253),
            nullable=False,
            unique=True,
            comment=(
                "The host the consent covers, lower-case, no port. Subdomains are not "
                "included: consent to read one host is not consent to read another."
            ),
        ),
        sa.Column("granted_by", sa.Text(), nullable=False),
        sa.Column("granted_on", sa.Date(), nullable=False),
        sa.Column(
            "evidence",
            sa.Text(),
            nullable=False,
            comment=(
                "Where the written consent can be read. Nothing can verify it; requiring "
                "it is what stops a grant from being somebody's memory of a conversation."
            ),
        ),
        sa.Column(
            "scope_prefixes",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            comment='Path prefixes covered. A whole-site grant is ["/"] and must be written out.',
        ),
        sa.Column(
            "requests_per_minute",
            sa.Integer(),
            nullable=False,
            comment=(
                "What the operator undertook when asking. The platform evaluated this, so "
                "this is what binds - a constraint on us, not a permission for us."
            ),
        ),
        sa.Column("user_agent", sa.Text(), nullable=False),
        sa.Column("expires_on", sa.Date(), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_reason", sa.Text(), nullable=True),
        sa.Column(
            "overrides_robots",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
            comment=(
                "Whether the written consent supersedes the site's robots.txt. Never "
                "inferred: two instructions from one organisation disagreeing is "
                "something a person resolves and records."
            ),
        ),
        sa.Column("notes", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )

    op.create_table(
        "crawl_plans",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("domain", sa.String(253), nullable=False, index=True),
        sa.Column("listing_url", sa.Text(), nullable=False),
        sa.Column(
            "campaign_path_pattern",
            sa.Text(),
            nullable=False,
            comment=(
                "Regular expression matched against a link's path, so a listing's links "
                "to its own terms, login and blog are not each fetched and parsed."
            ),
        ),
        sa.Column("max_campaigns", sa.Integer(), nullable=False, server_default=sa.text("25")),
        sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("listing_url", name="uq_crawl_plans_listing_url"),
    )


def downgrade() -> None:
    op.drop_table("crawl_plans")
    op.drop_table("fetch_grants")
