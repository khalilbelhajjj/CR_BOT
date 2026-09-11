"""Storage for clips (SPEC 24, SPEC 25).

**A clip row is born in ``MOMENT_DETECTED``.** ``CLIP_MACHINE`` begins three
states earlier - ``ASSET_INGESTED``, ``TRANSCRIBED``, ``MOMENT_DETECTED`` - and
those three describe an asset, which since M3 is its own entity with its own
machine and its own audit trail. Replaying them here would mean writing
transitions for things that happened to something else. A clip's own history
starts where a clip does: at the span it was cut from.

**Nothing rejected is ever revived.** ``QC_FAILED`` and ``HUMAN_REJECTED`` are
terminal in the machine, so "make another one" writes a *new* row with
``parent_clip_id`` pointing at the old one. That is why this module has no
``reset`` and no way to clear ``qc_report``: the failed clip is the record that
the attempt happened (SPEC 25).

**A clip is identified by what made it**, not by its bytes: the same moment, the
same template and the same renderer produce the same clip, and asking for it
twice should find the first one rather than encode it again.

Nothing here commits. The caller's ``session_scope`` owns the transaction.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from cros.core.domain.enums import ClipState, ContentType
from cros.core.errors import CrosError
from cros.infrastructure.postgres.models import Clip


class ClipStore:
    def create(
        self,
        session: Session,
        *,
        content_type: ContentType,
        campaign_id: uuid.UUID | None = None,
        asset_id: uuid.UUID | None = None,
        moment_id: uuid.UUID | None = None,
        template_id: uuid.UUID | None = None,
        parent_clip_id: uuid.UUID | None = None,
        renderer_version: str | None = None,
        assembled_from: Sequence[dict[str, str]] | None = None,
        hook_card: str | None = None,
        reason: str | None = None,
    ) -> Clip:
        """Create a clip in ``MOMENT_DETECTED``. Does not commit.

        No transition is recorded, for the same reason ``asset_store.register``
        records none: an entity has not *moved* into the state it was born in.
        The first transition is the one the render writes.

        ``renderer_version`` is recorded now rather than at the render, even
        though nothing has rendered yet: it is part of what identifies this clip
        (see :meth:`find_existing`), and a clip that only acquired its identity
        once it had been encoded could be created twice and encoded twice.
        """
        clip = Clip(
            renderer_version=renderer_version,
            campaign_id=campaign_id,
            asset_id=asset_id,
            moment_id=moment_id,
            # NULL for a trim, a list for an edit. Stored as strings because
            # that is what JSONB holds; the caller reads them back as UUIDs.
            assembled_from=list(assembled_from) if assembled_from else None,
            # Blank is stored as NULL rather than as an empty line: "nobody
            # wrote a hook" and "the hook is the empty string" are the same
            # fact, and two spellings of it would both have to be handled
            # everywhere the card is read.
            hook_card=(hook_card or "").strip() or None,
            template_id=template_id,
            parent_clip_id=parent_clip_id,
            content_type=content_type.value,
            state=ClipState.MOMENT_DETECTED.value,
            state_reason=reason or "Created from a detected moment; nothing rendered yet.",
        )
        session.add(clip)
        session.flush()
        return clip

    def get(self, session: Session, clip_id: uuid.UUID) -> Clip:
        clip = session.get(Clip, clip_id)
        if clip is None:
            raise CrosError("clip not found", entity_type="clip", entity_id=str(clip_id))
        return clip

    def find_existing(
        self,
        session: Session,
        *,
        moment_id: uuid.UUID,
        template_id: uuid.UUID,
        renderer_version: str,
    ) -> Clip | None:
        """The clip this moment already produced under this renderer, if any.

        The idempotency check for rendering. It deliberately does not consider
        ``parent_clip_id``: a regenerated variant is a different clip by
        intention, and finding it here would stop the variant from being made.
        """
        return (
            session.execute(
                select(Clip)
                .where(
                    Clip.moment_id == moment_id,
                    Clip.template_id == template_id,
                    Clip.renderer_version == renderer_version,
                    Clip.parent_clip_id.is_(None),
                )
                .order_by(Clip.created_at)
                .limit(1)
            )
            .scalars()
            .first()
        )

    def record_plan(
        self, session: Session, clip: Clip, *, plan_payload: dict[str, Any], renderer_version: str
    ) -> Clip:
        """Attach the planning result before anything is encoded.

        Written first so that a render which crashes leaves behind what it was
        trying to make. A clip stuck in ``MOMENT_DETECTED`` with a plan on it is
        readable; one with nothing on it is a row nobody can act on.
        """
        clip.render_plan = plan_payload
        clip.renderer_version = renderer_version
        return clip

    def record_rendered(
        self,
        session: Session,
        clip: Clip,
        *,
        storage_key: str,
        checksum: str,
        size_bytes: int,
        duration_s: float,
        width: int,
        height: int,
    ) -> Clip:
        """Attach the file that now exists, as measured rather than as planned."""
        clip.storage_key = storage_key
        clip.checksum_sha256 = checksum
        clip.size_bytes = size_bytes
        clip.duration_s = duration_s
        clip.width = width
        clip.height = height
        return clip

    def record_qc(self, session: Session, clip: Clip, report: dict[str, Any]) -> Clip:
        """Attach a QC report. Written once; a re-check is a new clip."""
        clip.qc_report = report
        return clip

    # --- Query surfaces -----------------------------------------------------

    def in_state(
        self, session: Session, state: ClipState, *, limit: int = 50, offset: int = 0
    ) -> list[Clip]:
        """One page of the clips in a state, oldest first.

        ``offset`` is a position in *this* ordering at *this* instant, not a
        cursor. Deciding a clip removes it from the state, so page two after
        four approvals is not the page two somebody saw before them. That is
        the correct behaviour for a queue whose whole point is to shrink - the
        alternative, a stable cursor, would keep showing gaps where decided
        clips used to be.
        """
        return list(
            session.execute(
                select(Clip)
                .where(Clip.state == state.value)
                .order_by(Clip.created_at)
                .offset(offset)
                .limit(limit)
            )
            .scalars()
            .all()
        )

    def count_in_state(self, session: Session, state: ClipState) -> int:
        """How many clips are in a state, whatever a page of them shows.

        Separate from :meth:`in_state` because the page is capped and the
        answer is not, and conflating them is what let a queue of ninety-nine
        report itself as five.
        """
        return int(
            session.execute(
                select(func.count()).select_from(Clip).where(Clip.state == state.value)
            ).scalar_one()
        )

    def for_campaign(self, session: Session, campaign_id: uuid.UUID) -> list[Clip]:
        return list(
            session.execute(
                select(Clip).where(Clip.campaign_id == campaign_id).order_by(Clip.created_at)
            )
            .scalars()
            .all()
        )

    def for_asset(self, session: Session, asset_id: uuid.UUID) -> list[Clip]:
        return list(
            session.execute(select(Clip).where(Clip.asset_id == asset_id).order_by(Clip.created_at))
            .scalars()
            .all()
        )

    def recent(self, session: Session, *, limit: int = 20) -> list[Clip]:
        return list(
            session.execute(select(Clip).order_by(Clip.created_at.desc()).limit(limit))
            .scalars()
            .all()
        )

    @staticmethod
    def render(clip: Clip) -> str:
        """One line for the CLI and the control plane."""
        size = "-" if clip.size_bytes is None else f"{clip.size_bytes:,}B"
        frame = "-" if clip.width is None else f"{clip.width}x{clip.height}"
        duration = "-" if clip.duration_s is None else f"{clip.duration_s:.1f}s"
        return f"{clip.state:22} {duration:>7} {frame:>10} {size:>12}"


clip_store = ClipStore()
