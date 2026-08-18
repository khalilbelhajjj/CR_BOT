"""M5 - what a parked campaign is waiting for, on the campaign

``campaigns.state_reason`` has always carried *why* a campaign is where it is,
in prose. Prose is right for a human and useless for a query: the control plane
has to decide, before it renders a card, whether this particular parked campaign
is one the RE-EVALUATE button means anything for. Grepping a sentence for the
word "channel" is not a design.

``review_remedy`` is that same conclusion as one value from a closed set
(``cros.core.domain.enums.Remedy``), CHECK-constrained against it. Nullable, and
NULL is the common case: most campaigns are not waiting on anything nameable,
and a CHECK only fails on FALSE so ``NULL`` passes ``IN (...)`` untouched.

It is written by ``TransitionService.transition`` alongside ``state`` and
``state_reason``, defaulting to NULL - so every transition that does not set one
clears it. That is deliberate and it is the whole reason the column can be
trusted: a remedy is a property of why an entity is in a state, so it dies with
that state rather than lingering to put a stale button on an unrelated card.

No backfill. Every campaign already on file was parked under the old code, which
computed no remedy, and inventing one for it now would be guessing about a
decision that was taken without it.

Revision ID: d29b4a7e1c05
Revises: b83c2f5e91d7
Create Date: 2026-08-18 09:00:00.000000+00:00

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from cros.core.domain.enums import Remedy

revision: str = "d29b4a7e1c05"
down_revision: str | None = "b83c2f5e91d7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: Derived from the enum rather than typed out, so the database's notion of a
#: valid remedy cannot drift from the domain's. The same rule ``enum_check``
#: follows for every other state column in the schema.
_VALID = ", ".join(f"'{member.value}'" for member in Remedy)


def upgrade() -> None:
    op.add_column("campaigns", sa.Column("review_remedy", sa.String(length=32), nullable=True))
    op.create_check_constraint(
        "review_remedy_valid",
        "campaigns",
        sa.text(f"review_remedy IN ({_VALID})"),
    )


def downgrade() -> None:
    op.drop_constraint("review_remedy_valid", "campaigns", type_="check")
    op.drop_column("campaigns", "review_remedy")
