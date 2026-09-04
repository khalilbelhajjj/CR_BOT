"""A clip carries the line burned over its opening seconds

Every clipping brief asks for a hook in the first seconds, and until now the
only part of that CROS did was the *footage*: the editor opens on a HOOK piece
and refuses an edit that opens on a greeting. What a viewer scrolling with the
sound off actually reads was missing entirely.

The words belong to the clip and to nothing else, which is why they need a
column rather than a template field or a plan field. A template is used across
many clips and a fixed hook would be the same promise on every one of them -
the one thing a hook may not be. The plan is written at render time, and the
words are chosen minutes earlier, by the model that chose the cuts and is the
only thing in the system that has read the footage.

NULL is a clip nobody wrote a hook for: everything cut before today, and every
clip planned from a detected moment rather than an edit. Those keep rendering
exactly as they did, and a template that asks for a card says on the plan that
it went without one.

Revision ID: d4f8b1a63c50
Revises: c8d3a1f60e27
Create Date: 2026-09-01 12:00:00.000000+00:00

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d4f8b1a63c50"
down_revision: str | None = "c8d3a1f60e27"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "clips",
        sa.Column(
            "hook_card",
            sa.Text(),
            nullable=True,
            comment=(
                "The line burned over the clip's opening seconds, written by whoever "
                "chose the cuts. NULL is a clip with no hook line, which renders "
                "without a card even under a template that asks for one."
            ),
        ),
    )


def downgrade() -> None:
    op.drop_column("clips", "hook_card")
