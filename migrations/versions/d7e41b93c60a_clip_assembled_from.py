"""A clip can be edited from several moments

``clips.moment_id`` names one moment, which was the whole vocabulary a clip
had: one span, one file, one continuous slice. That is the shape a campaign
brief calls "simply re-uploading raw footage", and the briefs that pay for
editing prohibit it in those words - "clean cuts, rearranged shots, and
constant scene changes".

``assembled_from`` is the ordered list of moments an edited clip is built from,
first to last as they play. NULL means the clip is an ordinary trim and
``moment_id`` says everything; a list means the clip is an edit and
``moment_id`` is its first piece.

**``moment_id`` is deliberately kept, not superseded.** It is what
``find_existing`` de-duplicates on, what the QC report and the audit trail
already reference, and what every clip written before today carries. An edited
clip keeps it pointing at its first piece so all of that goes on meaning
something, and the list beside it says the rest.

JSONB rather than an association table: the order is part of the meaning, the
list is short, and nothing will ever query "which clips used this moment" in a
way a table would make faster. It is what the rest of this schema stores
ordered lists in.

Revision ID: d7e41b93c60a
Revises: b3f7c02d5a91
Create Date: 2026-08-26 16:10:00.000000+00:00

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "d7e41b93c60a"
down_revision: str | None = "b3f7c02d5a91"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "clips",
        sa.Column(
            "assembled_from",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
            comment=(
                "Ordered moment ids an edited clip is cut from, first to last. "
                "NULL means an ordinary single-span trim described by moment_id."
            ),
        ),
    )


def downgrade() -> None:
    op.drop_column("clips", "assembled_from")
