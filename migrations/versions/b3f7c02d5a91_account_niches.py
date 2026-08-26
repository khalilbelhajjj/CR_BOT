"""A channel posts in more than one niche

``accounts.niche`` held one string, and the eligibility gate matched it against
the list of niches a brief accepts. That model was wrong about the thing it was
describing. A clipper's channel is routinely gaming *and* crypto *and* finance -
the operator's own words for theirs were "polyvalente, plusieurs niches" - and
one column cannot say that. It could only say the wrong thing confidently or say
nothing at all, and it said nothing: the account sat at ``niche_unknown`` and
every brief that named a niche refused it.

``niches`` is JSONB, like every other list in this schema, and the check becomes
an intersection: a channel qualifies if *any* niche it declares is one the brief
accepts. That is the honest reading. A brief asking for finance content does not
mind that the same page also posts gaming, and a channel that has never posted
finance should not qualify because its single column happened to say so.

**NULL and ``[]`` are different claims**, the distinction this schema has made
since ``cleared_content_types``. NULL means nobody has established what this
channel posts, which is what a newly linked account looks like and is why the
gate says "not established" rather than "does not match". ``[]`` means the
operator was asked and answered "none of them" - an answer, and a refusal.

The existing single value is carried across rather than dropped: an account that
said "fitness" now says ``["fitness"]``, which is the same claim.

Revision ID: b3f7c02d5a91
Revises: f92d5c31e7a4
Create Date: 2026-08-26 14:05:00.000000+00:00

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "b3f7c02d5a91"
down_revision: str | None = "f92d5c31e7a4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "accounts",
        sa.Column(
            "niches",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
            comment=(
                "Every niche this channel posts in. NULL means nobody has "
                "established what it posts; [] means the operator answered 'none'. "
                "A brief matches if any one of these is on its list."
            ),
        ),
    )
    # Carry the single value across. ``niche`` is dropped below, so this is the
    # only chance: an account that said "fitness" must go on saying it.
    op.execute(
        """
        UPDATE accounts
           SET niches = jsonb_build_array(niche)
         WHERE niche IS NOT NULL AND niche <> ''
        """
    )
    op.drop_column("accounts", "niche")


def downgrade() -> None:
    op.add_column("accounts", sa.Column("niche", sa.String(length=128), nullable=True))
    # Lossy by nature, and the only sane choice: the column being restored can
    # hold one value, so the first declared niche is the one that survives.
    op.execute(
        """
        UPDATE accounts
           SET niche = niches->>0
         WHERE niches IS NOT NULL AND jsonb_array_length(niches) > 0
        """
    )
    op.drop_column("accounts", "niches")
