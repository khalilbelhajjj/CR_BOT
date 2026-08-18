"""M1 - the types rights actually cleared, on the spec they were cleared against

The LegalGate has always computed exactly which production types the
advertiser's rights cover, and that conclusion has always died in the
``LEGAL_REVIEWED`` event payload. The audit log is evidence, not a query
surface, so every later stage has been reading the wrong list: ``score_campaign``
priced over the types the *brief* permits and ``pipeline._brief_types`` fed the
risk gate the same superset. It erred safe - assessing more types can only raise
a risk level - but a type the brief allows and rights do not cover could still
win ``best_of`` and be recommended.

``cleared_content_types`` is that conclusion, stored where it can be read.

**Why on ``campaign_rules`` and not on ``campaigns``.** A clearance is a
statement about one parsed spec: it was computed from that spec's
``rights_grant`` and that spec's permitted types. Re-parsing a brief writes a
new row, and the new row is correctly born with NULL - the gate has not run
against *this* interpretation yet. On ``campaigns`` the value would silently
outlive the reading it was derived from.

**NULL and ``[]`` are different claims.** NULL means the gate has not run on
this spec, and readers fall back to the brief's own list, which is what they did
before this column existed. ``[]`` means the gate ran and cleared nothing, which
must never be read as "no restriction": scoring parks rather than pricing every
type. An APPROVE verdict cannot produce ``[]`` - the overall verdict is the
strictest of the per-type findings, so all-approved implies at least one cleared
type - but the empty list is written faithfully for a REJECT, and a reader that
confused it with NULL would price work the rights forbid.

No backfill. The clearances of campaigns already on file exist only in their
event payloads, and reconstructing them would mean re-deciding a legal question
from a record written for humans to read. Those rows keep NULL and keep the old,
safe behaviour.

Revision ID: f41a6d38b2c9
Revises: d29b4a7e1c05
Create Date: 2026-08-18 11:00:00.000000+00:00

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "f41a6d38b2c9"
down_revision: str | None = "d29b4a7e1c05"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "campaign_rules",
        sa.Column("cleared_content_types", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("campaign_rules", "cleared_content_types")
