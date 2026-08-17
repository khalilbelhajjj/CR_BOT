"""Storage for source media (SPEC 23).

Two things here are worth more than the CRUD around them.

**A checksum is the identity of an asset.** ``assets.checksum_sha256`` carries a
unique constraint, so the same video ingested from two links is one row, stored
once and transcribed once. The digest is computed while the bytes are
downloaded, before anything is written to object storage, so the duplicate is
caught before it costs a put - and, more to the point, before it costs a second
transcription.

**A registered asset is not a stored one.** The row exists from the moment the
operator names a source, in ``REGISTERED``, so a download that fails leaves
something an operator can see and re-drive rather than nothing at all. Only the
step that actually stored bytes writes ``storage_key``.

Nothing in this module commits. The caller's ``session_scope`` owns the
transaction, so an asset row and the transition that justifies it either both
land or neither does.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from cros.core.domain.enums import AssetState
from cros.core.errors import CrosError
from cros.infrastructure.postgres.models import Asset


class AssetStore:
    """Writer and reader over ``assets``."""

    def register(
        self,
        session: Session,
        *,
        media_type: str,
        source_url: str | None = None,
        campaign_id: uuid.UUID | None = None,
        extra: dict[str, Any] | None = None,
    ) -> Asset:
        """Create an asset in ``REGISTERED``. Does not commit.

        No transition is recorded: ``REGISTERED`` is the machine's initial
        state, and an entity has not *moved* into the state it was born in.
        The ``ASSET_INGESTED`` event is written by the step that stores bytes,
        which is the first thing that actually happened to the media.
        """
        if not source_url and not extra:
            # Neither a link nor a note about where this came from. The row
            # would be unattributable the moment anyone asked.
            raise CrosError(
                "An asset needs a source: either a URL or a note in extra saying "
                "where the file came from",
                media_type=media_type,
            )
        asset = Asset(
            campaign_id=campaign_id,
            source_url=source_url,
            media_type=media_type,
            state=AssetState.REGISTERED.value,
            state_reason="Registered by the operator; nothing downloaded yet.",
            extra=extra or {},
        )
        session.add(asset)
        session.flush()
        return asset

    def get(self, session: Session, asset_id: uuid.UUID) -> Asset:
        asset = session.get(Asset, asset_id)
        if asset is None:
            raise CrosError("asset not found", entity_type="asset", entity_id=str(asset_id))
        return asset

    def find_by_checksum(self, session: Session, checksum: str) -> Asset | None:
        """The asset holding these exact bytes, if CROS already has them.

        Consulted before storing rather than after, so the same source video
        arriving from two links costs one put and one transcription.
        """
        return session.execute(
            select(Asset).where(Asset.checksum_sha256 == checksum)
        ).scalar_one_or_none()

    def record_stored(
        self,
        session: Session,
        asset: Asset,
        *,
        storage_key: str,
        checksum: str,
        size_bytes: int,
        media_type: str | None = None,
        duration_s: float | None = None,
    ) -> Asset:
        """Attach the stored bytes to the row. Does not transition it.

        ``duration_s`` stays ``None`` until something measures it. M3 learns it
        from the transcript; M4 owns FFmpeg and will probe the container. An
        unmeasured duration is not zero.
        """
        asset.storage_key = storage_key
        asset.checksum_sha256 = checksum
        asset.size_bytes = size_bytes
        if media_type:
            asset.media_type = media_type
        if duration_s is not None:
            asset.duration_s = duration_s
        return asset

    def record_duration(self, session: Session, asset: Asset, duration_s: float) -> Asset:
        """Record a duration learned downstream, without overwriting a measured one.

        The transcript's duration is the end of the last thing anyone said,
        which is at or before the end of the file. Once FFmpeg has probed the
        container in M4 that figure is better, so it is not replaced here.
        """
        if asset.duration_s is None:
            asset.duration_s = duration_s
        return asset

    def in_state(self, session: Session, state: AssetState, *, limit: int = 50) -> list[Asset]:
        return list(
            session.execute(
                select(Asset)
                .where(Asset.state == state.value)
                .order_by(Asset.created_at)
                .limit(limit)
            )
            .scalars()
            .all()
        )

    def for_campaign(self, session: Session, campaign_id: uuid.UUID) -> list[Asset]:
        return list(
            session.execute(
                select(Asset).where(Asset.campaign_id == campaign_id).order_by(Asset.created_at)
            )
            .scalars()
            .all()
        )

    def recent(self, session: Session, *, limit: int = 20) -> list[Asset]:
        return list(
            session.execute(select(Asset).order_by(Asset.created_at.desc()).limit(limit))
            .scalars()
            .all()
        )


asset_store = AssetStore()
