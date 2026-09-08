"""Give fetch_grants and crawl_plans the timestamp defaults their model assumes

`e1c73b95d802` created both tables with ``created_at`` and ``updated_at`` as
``nullable=False`` and **no server default**, while
:func:`cros.infrastructure.postgres.base.created_at_column` declares
``server_default=func.now()``. When a model column carries a server default,
SQLAlchemy leaves it out of the INSERT and expects the database to fill it -
so every insert into either table failed with

    null value in column "created_at" violates not-null constraint

Which means the consent subsystem could never record a row: not a grant, not a
plan, nothing. It shipped on 2026-09-01 and was found on 2026-09-08, the first
time anybody ran ``cros.cli.discover --grant`` against PostgreSQL.

**Why the tests were green through all of it.** They build the schema from the
model's own metadata, which carries the default, rather than by running the
migrations. So the two disagreed and only the half that was never exercised was
wrong. Every other table in this database was created by
`086228c1a042_initial_schema`, which spells the default out
(``server_default=sa.text("now()")``); this migration puts these two tables back
on that convention rather than inventing a third one.

The indexes are the same disagreement, one severity lower. The model asks for
one on each ``created_at`` and the migration created neither, so they are added
here to stop a future ``--autogenerate`` proposing them forever.
``ix_crawl_plans_domain`` is **not** here: that one the migration did create,
because it spelled ``index=True`` on the column itself, and asking for it again
is a `DuplicateTable`.

Revision ID: b7e40d19a3c8
Revises: e1c73b95d802
Create Date: 2026-09-08 11:20:00.000000+00:00

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b7e40d19a3c8"
down_revision: str | None = "e1c73b95d802"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES: tuple[str, ...] = ("fetch_grants", "crawl_plans")
_COLUMNS: tuple[str, ...] = ("created_at", "updated_at")


def upgrade() -> None:
    for table in _TABLES:
        for column in _COLUMNS:
            op.alter_column(
                table,
                column,
                server_default=sa.text("now()"),
                existing_type=sa.DateTime(timezone=True),
                existing_nullable=False,
            )

    # Both tables are empty - nothing could ever be written to them - so there
    # are no pre-existing rows needing a backfill before the default applies.

    op.create_index(
        op.f("ix_fetch_grants_created_at"), "fetch_grants", ["created_at"], unique=False
    )
    op.create_index(
        op.f("ix_crawl_plans_created_at"), "crawl_plans", ["created_at"], unique=False
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_crawl_plans_created_at"), table_name="crawl_plans")
    op.drop_index(op.f("ix_fetch_grants_created_at"), table_name="fetch_grants")

    for table in _TABLES:
        for column in _COLUMNS:
            op.alter_column(
                table,
                column,
                server_default=None,
                existing_type=sa.DateTime(timezone=True),
                existing_nullable=False,
            )
