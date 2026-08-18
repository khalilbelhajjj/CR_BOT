"""M7 - submissions and payouts get the two columns every transition writes

``submissions`` and ``payouts`` have carried a ``state`` since the initial
schema and nothing has ever moved one, because M7 did not exist. Now that
something does, they go through ``TransitionService`` like every other entity -
and that writes three things, not one: the state, the reason it changed, and
when. Two of the three had nowhere to land.

**Why the reason matters more here than anywhere else in the system.** Every
other state machine describes something CROS did to its own work; these two
describe what a counterparty said about work already done. "REJECTED" with no
sentence beside it is the shape of a dispute nobody can argue three months
later, and the state alone cannot say whether the campaign rejected a clip for
its content, its length, or because it had already paid for it.

``state_changed_at`` on both, ``state_reason`` on ``payouts`` only -
``submissions`` already had one.

Nullable, with no backfill and no default. Both tables are empty on every
machine this project has ever run on, so there is nothing to fill in; and a
default timestamp would claim a transition happened at a moment nobody
observed, which is precisely the kind of number this system refuses to invent.

Revision ID: a7c31e0b94f2
Revises: f41a6d38b2c9
Create Date: 2026-08-18 23:10:00.000000+00:00

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a7c31e0b94f2"
down_revision: str | None = "f41a6d38b2c9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "submissions",
        sa.Column("state_changed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column("payouts", sa.Column("state_reason", sa.Text(), nullable=True))
    op.add_column(
        "payouts",
        sa.Column("state_changed_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("payouts", "state_changed_at")
    op.drop_column("payouts", "state_reason")
    op.drop_column("submissions", "state_changed_at")
