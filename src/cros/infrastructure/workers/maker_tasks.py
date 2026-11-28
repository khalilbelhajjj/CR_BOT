"""Carry a maker's videos on when his PC comes back.

While a maker's PC is off, his media tasks stop where they are with a sentence
naming his PC (``remote.routing``): an asset keeps its state, a clip keeps its
state. Nothing retries them by itself, so when the PC says hello again after
being gone, the agent API queues :func:`resume_maker` once, and it queues the
next step of each of his campaigns' assets and clips - exactly the step a
press on the Montage page would have queued.

Only his. Another maker's work, and the operator's own, are not touched.
"""

from __future__ import annotations

import uuid
from typing import Any, Final

from sqlalchemy import select

from cros.core.logging import get_logger
from cros.infrastructure.postgres.models import Asset, Campaign, Clip
from cros.infrastructure.postgres.session import session_scope
from cros.infrastructure.workers.celery_app import celery_app
from cros.infrastructure.workers.guards import critical_task

logger = get_logger(__name__)

#: Asset states the walk takes on from; DOWNLOADING is a crash to look at, not
#: a step to retry (``pipeline.advance_asset``).
_ASSET_RESUMES: Final = frozenset({"STORED", "TRANSCRIBED", "INDEXED"})
#: Clip states, and the task that takes each one on.
_CLIP_RESUMES: Final = {
    "MOMENT_DETECTED": "cros.critical.generate_clip",
    "CLIP_GENERATED": "cros.critical.qc_clip",
}


def _send(name: str, **kwargs: Any) -> None:
    """Hand one task to the worker, by name. Replaced in tests."""
    celery_app.send_task(name, **kwargs)


def resume_maker(user_id: uuid.UUID) -> dict[str, Any]:
    """Queue the next step of everything this maker's PC was making."""
    with session_scope() as session:
        campaigns = select(Campaign.id).where(Campaign.maker_id == user_id)
        found = list(session.scalars(select(Clip).where(Clip.campaign_id.in_(campaigns))))
        clips = [(_CLIP_RESUMES[c.state], c.id) for c in found if c.state in _CLIP_RESUMES]
        # An INDEXED asset with a clip is already cut: the cut step would only
        # answer "already cut" (``pipeline.ASSET_STEPS``), so it is left alone.
        cut = {c.asset_id for c in found}
        assets = [
            asset.id
            for asset in session.scalars(select(Asset).where(Asset.campaign_id.in_(campaigns)))
            if asset.state in _ASSET_RESUMES and not (asset.state == "INDEXED" and asset.id in cut)
        ]
    for asset_id in assets:
        _send("cros.critical.advance_asset", args=[str(asset_id)])
    for name, clip_id in clips:
        _send(name, args=[str(clip_id)])
    logger.info("maker.resumed", user_id=str(user_id), assets=len(assets), clips=len(clips))
    return {"user_id": str(user_id), "assets": len(assets), "clips": len(clips)}


@celery_app.task(name="cros.critical.resume_maker")
@critical_task("resume_maker")
def resume_maker_task(user_id: str) -> dict[str, Any]:
    return resume_maker(uuid.UUID(user_id))


__all__ = ["resume_maker", "resume_maker_task"]
