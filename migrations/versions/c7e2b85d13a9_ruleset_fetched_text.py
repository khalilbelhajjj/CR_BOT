"""Keep the document a campaign named, as text, once something has fetched it

``RulesetState`` has walked ``REFERENCED -> FETCHED -> PARSED`` since the table
was created and only ``PARSED`` is in ``COVERING_STATES``. That split was written
down before anything could fetch; these columns are what make the middle state
mean something instead of being a gap.

**Having the bytes is not having read them**, and the two halves cost different
amounts. A fetch is one HTTP request. Turning the text into a ``RulesSpec`` is a
model call - about three minutes on the local ollama, measured 2026-10-04 - so
over 194 mandated documents that is ten hours against a few minutes. Keeping them
apart lets the cheap half answer the question that reshapes the expensive one:
how many of those documents are readable at all without an account.

``fetch_sha256`` so a re-fetch that changed nothing reads as such rather than as
new evidence, the same reason ``campaigns`` carries a ``content_hash``.

Nullable, all three, and NULL means *nobody has fetched it*. An empty string
would be a document that was fetched and found empty, which is a different and
much louder fact.

Revision ID: c7e2b85d13a9
Revises: a1d7f36b8e04
Create Date: 2026-10-04 21:30:00.000000+00:00

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c7e2b85d13a9"
down_revision: str | None = "a1d7f36b8e04"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("campaign_external_rulesets", sa.Column("fetched_text", sa.Text(), nullable=True))
    op.add_column(
        "campaign_external_rulesets",
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "campaign_external_rulesets",
        sa.Column("fetch_sha256", sa.String(length=64), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("campaign_external_rulesets", "fetch_sha256")
    op.drop_column("campaign_external_rulesets", "fetched_at")
    op.drop_column("campaign_external_rulesets", "fetched_text")
