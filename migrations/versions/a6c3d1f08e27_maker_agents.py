"""A friend's PC makes the videos: the maker role, a campaign's maker, agents

The operator wants a friend to make videos on the friend's own PC
(2026-11-27). Three things the database did not have: a role for that friend,
a way to say which campaign that friend makes, and the rows a connected PC and
the work handed to it live in. See ``models.Agent`` and ``models.AgentCall``.

Revision ID: a6c3d1f08e27
Revises: e4b19c27d8a6
Create Date: 2026-11-27 20:00:00.000000+00:00

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "a6c3d1f08e27"
down_revision: str | None = "e4b19c27d8a6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint(op.f("ck_users_role"), "users", type_="check")
    op.create_check_constraint(
        op.f("ck_users_role"), "users", "role IN ('admin', 'member', 'maker')"
    )

    op.add_column(
        "campaigns",
        sa.Column(
            "maker_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey(
                "users.id", ondelete="SET NULL", name=op.f("fk_campaigns_maker_id_users")
            ),
            nullable=True,
        ),
    )

    op.create_table(
        "agents",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("name", sa.String(length=80), nullable=False),
        sa.Column("key_sha256", sa.String(length=64), nullable=False),
        sa.Column(
            "capabilities",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("key_sha256", name=op.f("uq_agents_key_sha256")),
    )

    op.create_table(
        "agent_calls",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "agent_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("agents.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("request", postgresql.JSONB(), nullable=False),
        sa.Column("state", sa.String(length=16), nullable=False),
        sa.Column("result", postgresql.JSONB(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("lease_s", sa.Integer(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "state IN ('queued', 'claimed', 'done', 'failed')", name=op.f("ck_agent_calls_state")
        ),
    )
    op.create_index(
        "ix_agent_calls_agent_state_created", "agent_calls", ["agent_id", "state", "created_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_agent_calls_agent_state_created", table_name="agent_calls")
    op.drop_table("agent_calls")
    op.drop_table("agents")
    op.drop_column("campaigns", "maker_id")
    op.drop_constraint(op.f("ck_users_role"), "users", type_="check")
    op.create_check_constraint(op.f("ck_users_role"), "users", "role IN ('admin', 'member')")
