"""The payout floor the listing page states, which the brief often does not

``campaign_market`` recorded what the field was achieving and left the number
it had to be measured against to the brief. On the campaign the whole feature
exists for, the brief did not have it: Boxer AI's 30,000-view floor was on the
listing page and nowhere in the document, so scoring had the field's best
attempt and nothing to hold it to, and said nothing.

A floor read off the page is a fact about the campaign exactly like the pool
and the approval rate beside it, and it belongs in the same snapshot for the
same reason - it can change, and the reading that judged a decision has to
stay readable afterwards.

Nullable, like every other column here: a page that does not state a floor is
not a page stating a floor of zero.

Revision ID: e5b1d84c72af
Revises: c8a2f47d91e3
Create Date: 2026-08-27 04:10:00.000000+00:00

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e5b1d84c72af"
down_revision: str | None = "c8a2f47d91e3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "campaign_market",
        sa.Column(
            "minimum_views",
            sa.BigInteger(),
            nullable=True,
            comment=(
                "The payout floor the page states. Often absent from the brief, "
                "and the number the field's best attempt is measured against."
            ),
        ),
    )
    op.create_check_constraint(
        "ck_campaign_market_minimum_views_not_negative",
        "campaign_market",
        "minimum_views IS NULL OR minimum_views >= 0",
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_campaign_market_minimum_views_not_negative", "campaign_market", type_="check"
    )
    op.drop_column("campaign_market", "minimum_views")
