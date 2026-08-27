"""What the platform said the audience was when the counter was read

Three posts were `LIVE` in CROS and one of them was `private` on YouTube. It
had been measured on schedule since publication, sat at five views because
nobody but its owner could open it, and every one of those five was on its way
into the median that prices the next campaign.

The fact was not missing - the collector had been writing `privacy_status`
into `raw` since the first automatic sweep, and a comment in
`record_observation` says in as many words that this is how a reader finds out
later that a post with five views was private. Nothing read it back. A column
is the difference between a fact being recorded and a fact being used: the
history query has to filter on it, and filtering on one provider's JSON key
would tie the median to YouTube's spelling.

Nullable, and NULL is not `PUBLIC`. Every observation taken before this column
existed has NULL, and none of them is evidence that anybody could reach the
post - which is why the reader treats an unreported audience as unknown rather
than assuming the good case.

Revision ID: a3f79c25d1b8
Revises: e5b1d84c72af
Create Date: 2026-08-27 16:20:00.000000+00:00

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a3f79c25d1b8"
down_revision: str | None = "e5b1d84c72af"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "metrics",
        sa.Column(
            "visibility",
            sa.String(length=16),
            nullable=True,
            comment=(
                "Who the platform said could watch this post when the counter "
                "was read. NULL means the source does not report it, which is "
                "not the same as PUBLIC."
            ),
        ),
    )
    op.create_check_constraint(
        "ck_metrics_visibility_valid",
        "metrics",
        "visibility IN ('PUBLIC', 'UNLISTED', 'PRIVATE')",
    )


def downgrade() -> None:
    op.drop_constraint("ck_metrics_visibility_valid", "metrics", type_="check")
    op.drop_column("metrics", "visibility")
