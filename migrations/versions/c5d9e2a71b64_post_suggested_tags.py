"""Posts remember the tags that were proposed for them

The brief's own tags are deliberately *not* stored: ``_package`` re-reads them
from the campaign's current rules on every look, so a package built after a
re-parse carries the disclosure the campaign requires now rather than the one it
required in August. That is correct and it stays.

A *suggestion* is the opposite kind of fact. It describes what the clip says,
the clip does not change, and recomputing it means another model call every time
somebody opens the same package - paying repeatedly for an answer that cannot
have moved. So it is computed once, at preparation, and read back afterwards.

**NULL and ``[]`` are different claims**, the distinction ``cleared_content_types``
had to make for the same reason. NULL means nothing ever proposed tags for this
post - no model was configured, or the post predates this column. ``[]`` means a
model looked and found nothing usable, which is an answer. Anything that treats
them alike will eventually re-bill for a clip whose transcript was eleven words.

JSONB rather than a text array: it is what the rest of this schema stores lists
in, and the query that will one day ask "which tags were on the posts that got
views" is easier against JSONB than against a text[] nobody indexed.

Revision ID: c5d9e2a71b64
Revises: a7c31e0b94f2
Create Date: 2026-08-25 14:20:00.000000+00:00

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "c5d9e2a71b64"
down_revision: str | None = "a7c31e0b94f2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "posts",
        sa.Column(
            "suggested_tags",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
            comment=(
                "Tags proposed from the clip's own transcript, filtered against the "
                "brief. NULL means nothing ever proposed; [] means a model looked "
                "and found nothing usable."
            ),
        ),
    )


def downgrade() -> None:
    op.drop_column("posts", "suggested_tags")
