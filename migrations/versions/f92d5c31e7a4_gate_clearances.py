"""A clearance is not only about the ethical gate

``ethical_clearances`` was born an hour before this migration and outgrew its
name immediately. The first real brief driven through the whole pipeline parked
three times, and only the first was ethical:

1. the deterministic layer matched a word the brief was *forbidding*;
2. the model deferred, because the brief does not describe what the source
   material claims;
3. the risk gate raised HIGH on eight clauses the parser could not represent -
   the same eight the operator had just read in order to release the campaign
   the first time.

The third is the one that makes the rename worth a migration rather than a
comment. "An unread clause is an unmet obligation" is right, and once a human
has read them the premise is gone - for that brief, under that policy. Without
a way to say so, **no real brief can ever be scored**: every one of them has
clauses a schema cannot hold, so every one of them raises HIGH for ever.

So the row stays exactly as it was - a finding, a reason, an author, scoped to
the brief's hash and the policy version - and only its name changes, because
what it records is "a human looked at this finding and released it" and not
"a human disagreed with the ethical gate".

Findings from different gates are namespaced in ``categories.cleared``:
``crypto_assets`` is a policy category, ``model_judgement`` is the model's own
deferral, and ``risk:unparsed_clauses`` is a risk factor. A bare id is a policy
category, which keeps every row written before this migration meaning exactly
what it meant when it was written.

Revision ID: f92d5c31e7a4
Revises: e7b4c1d09a35
Create Date: 2026-08-25 19:45:00.000000+00:00

"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "f92d5c31e7a4"
down_revision: str | None = "e7b4c1d09a35"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.rename_table("ethical_clearances", "gate_clearances")
    op.execute(
        "ALTER INDEX ix_ethical_clearances_campaign_id RENAME TO ix_gate_clearances_campaign_id"
    )
    op.execute("ALTER INDEX ix_ethical_clearances_lookup RENAME TO ix_gate_clearances_lookup")
    op.execute(
        "ALTER INDEX ix_ethical_clearances_created_at RENAME TO ix_gate_clearances_created_at"
    )
    op.execute(
        "ALTER TABLE gate_clearances RENAME CONSTRAINT pk_ethical_clearances TO pk_gate_clearances"
    )
    op.execute(
        "ALTER TABLE gate_clearances RENAME CONSTRAINT "
        "fk_ethical_clearances_campaign_id_campaigns TO fk_gate_clearances_campaign_id_campaigns"
    )


def downgrade() -> None:
    op.execute(
        "ALTER TABLE gate_clearances RENAME CONSTRAINT "
        "fk_gate_clearances_campaign_id_campaigns TO fk_ethical_clearances_campaign_id_campaigns"
    )
    op.execute(
        "ALTER TABLE gate_clearances RENAME CONSTRAINT pk_gate_clearances TO pk_ethical_clearances"
    )
    op.execute(
        "ALTER INDEX ix_gate_clearances_created_at RENAME TO ix_ethical_clearances_created_at"
    )
    op.execute("ALTER INDEX ix_gate_clearances_lookup RENAME TO ix_ethical_clearances_lookup")
    op.execute(
        "ALTER INDEX ix_gate_clearances_campaign_id RENAME TO ix_ethical_clearances_campaign_id"
    )
    op.rename_table("gate_clearances", "ethical_clearances")
