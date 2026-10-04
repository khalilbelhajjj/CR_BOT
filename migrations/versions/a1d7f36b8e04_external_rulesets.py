"""Record how far we have got with each ruleset a campaign invokes

The scoring layer shipped without this on purpose: ``external_rules.detector``
re-derives every row below from the brief on every read, for free, which is what
let the whole 0-100 score be measured over 185 campaigns before costing
anything. What the detector cannot re-derive is anything *acquired* - that a
fetcher opened the Google Doc, failed on it, or read constraints out of it.
``REFERENCED`` survives a restart because the brief does; ``PARSED`` is work
somebody paid for and does not.

So the detector stays authoritative about *which* rulesets exist and this table
is authoritative about *how far each one has got*, and the board merges the two
on read. Nothing here is ever recomputed from a brief and nothing the detector
says is ever read off a row.

Mutable per ``(campaign_id, source_id)``, unlike ``campaign_scores``. That table
is append-only because re-scoring must not erase the score a past decision was
taken under; this is one document walking REFERENCED -> FETCHED -> PARSED, and
an append-only version would make "has this been read" a query over history
rather than a fact. The history that matters is in ``events``, where every fetch
writes anyway.

``spec_delta`` is nullable and must never be ``{}``: "we read it and it said
nothing" and "nobody has read it" are different facts, and only the first can
raise RULE COVERAGE from 0. Same rule as every nullable number on
``campaign_scores``.

**No backfill.** The table starts empty and that is correct rather than
incomplete: an empty overlay means nothing has been read yet, which is the
truth, and the detector supplies every REFERENCED row on read regardless. A
backfill writing REFERENCED rows for all 185 campaigns would store a derivation
and gain nothing. ``scripts/sync_external_rulesets.py`` exists for when that is
wanted anyway.

Revision ID: a1d7f36b8e04
Revises: b7e40d19a3c8
Create Date: 2026-10-04 09:00:00.000000+00:00

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "a1d7f36b8e04"
down_revision: str | None = "b7e40d19a3c8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "campaign_external_rulesets",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("campaign_id", sa.UUID(), nullable=False),
        sa.Column("source_id", sa.String(length=32), nullable=False),
        sa.Column("label", sa.Text(), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("state", sa.String(length=16), nullable=False),
        sa.Column("mandatory", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("detected_by", sa.String(length=64), nullable=False),
        sa.Column("url", sa.Text(), nullable=True),
        sa.Column("host", sa.String(length=253), nullable=True),
        sa.Column("spec_delta", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("state_changed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "kind IN ('DOC', 'FOLDER', 'CHAT', 'UNKNOWN')",
            name=op.f("ck_campaign_external_rulesets_kind_valid"),
        ),
        sa.CheckConstraint(
            "state IN ('REFERENCED', 'FETCHED', 'PARSED', 'UNREACHABLE', 'UNSUPPORTED')",
            name=op.f("ck_campaign_external_rulesets_state_valid"),
        ),
        sa.ForeignKeyConstraint(
            ["campaign_id"],
            ["campaigns.id"],
            name=op.f("fk_campaign_external_rulesets_campaign_id_campaigns"),
            # CASCADE like campaign_scores and ethical_reviews: a ruleset row is
            # a statement about a campaign and has no meaning without it.
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_campaign_external_rulesets")),
        # One row per document per campaign. Two would mean two answers to "has
        # it been read", and the code would take whichever the query ordered
        # first - which is how the merge on read would start lying.
        sa.UniqueConstraint(
            "campaign_id",
            "source_id",
            name="uq_campaign_external_rulesets_campaign_id_source_id",
        ),
    )
    # "Every ruleset of these sixty campaigns" - how the board reads a page: one
    # query for the whole overlay, not one per card.
    op.create_index(
        "ix_campaign_external_rulesets_campaign_id",
        "campaign_external_rulesets",
        ["campaign_id"],
        unique=False,
    )
    # "What is still unread" - the external-document reader's own work queue,
    # and the one list that says how much of the backlog is waiting on a fetch
    # rather than on a person.
    op.create_index(
        "ix_campaign_external_rulesets_state_kind",
        "campaign_external_rulesets",
        ["state", "kind"],
        unique=False,
    )
    op.create_index(
        op.f("ix_campaign_external_rulesets_created_at"),
        "campaign_external_rulesets",
        ["created_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        op.f("ix_campaign_external_rulesets_created_at"),
        table_name="campaign_external_rulesets",
    )
    op.drop_index(
        "ix_campaign_external_rulesets_state_kind", table_name="campaign_external_rulesets"
    )
    op.drop_index(
        "ix_campaign_external_rulesets_campaign_id", table_name="campaign_external_rulesets"
    )
    op.drop_table("campaign_external_rulesets")
