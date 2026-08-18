"""M4 - what a clip was made from, on the clip

``clips`` could say where a clip came from (asset, moment, template) and what it
weighed, and could not say *how it was made*. Three columns close that.

``render_plan`` is the whole planning result: the executed plan, the policy
version it was planned under, and every adjustment and disclosure that shaped it
- "the tail was trimmed to the brief's 45s", "the crop discards 68% of the
width". Those are decisions, and putting them only in the audit event would
repeat the mistake M1 made with ``cleared_types``: a conclusion that exists,
that the system needs, and that nothing can query.

``renderer_version`` is the other half of reproducibility. A plan means whatever
the renderer that executed it does with its operations, so a clip rendered under
``ffmpeg-1.0`` and one under ``ffmpeg-2.0`` are not comparable even from an
identical plan. Kept beside the plan rather than inside it so "every clip this
renderer produced" is an index scan.

``size_bytes`` is measured, not planned - it comes back from probing the file -
and it is the column M6 needs before an upload and M7 needs when a platform's
size limit changes.

All three are nullable. A clip row exists from ``MOMENT_DETECTED``, before
anything is rendered, and NULL there means "not rendered yet" rather than "a
clip of no bytes made by no renderer".

Revision ID: b83c2f5e91d7
Revises: 7c4e1b9a52d3
Create Date: 2026-08-17 16:30:00.000000+00:00

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "b83c2f5e91d7"
down_revision: str | None = "7c4e1b9a52d3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "clips",
        sa.Column("render_plan", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.add_column("clips", sa.Column("renderer_version", sa.String(length=32), nullable=True))
    op.add_column("clips", sa.Column("size_bytes", sa.BigInteger(), nullable=True))


def downgrade() -> None:
    op.drop_column("clips", "size_bytes")
    op.drop_column("clips", "renderer_version")
    op.drop_column("clips", "render_plan")
