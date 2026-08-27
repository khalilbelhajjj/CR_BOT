"""Footage can already have subtitles burned into it

Some source material arrives with its words already in the picture - a channel's
own shorts, an explainer cut for another platform, anything published before it
was handed over as raw footage. A template that burns captions over it produces
two sets of words on one frame, and the second is a smaller, differently-worded
copy of the first: it comes from a transcript of the same speech rather than
from the same person, so it disagrees with what is underneath it on every line
Whisper heard differently.

Nothing can read this off a container. Burned subtitles are picture, not a
track, and no probe distinguishes them from any other pixels - so this is a fact
somebody records about a file, once, and every clip cut from it afterwards
respects. ``false`` is the default because that is what most footage is, and
because a wrong default here costs a duplicate caption rather than a missing
one.

It is not a template setting. A template is used across many assets and is right
about most of them; this is a property of one file.

Revision ID: c8d3a1f60e27
Revises: a3f79c25d1b8
Create Date: 2026-08-27 23:40:00.000000+00:00

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c8d3a1f60e27"
down_revision: str | None = "a3f79c25d1b8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "assets",
        sa.Column(
            "carries_subtitles",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
            comment=(
                "True when the footage already has subtitles burned into its pixels, "
                "so a template's own captions are left off rather than doubled. Not "
                "detectable from the container; recorded by a person."
            ),
        ),
    )


def downgrade() -> None:
    op.drop_column("assets", "carries_subtitles")
