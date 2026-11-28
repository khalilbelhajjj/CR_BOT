"""Which PC a task's media work runs on.

A campaign can name **who makes its videos** (``campaigns.maker_id``). The heavy
work of such a campaign - transcription, the sound, face and text scans,
probing and rendering - runs on that maker's PC, through the program he runs
there (``cros.agent``). Nothing in the steps changes: each one calls its ports
as always, and the routed adapters (:mod:`.adapters`) send the call to the
PC that this module bound for the task.

Two moments:

- **at send time**, :func:`route_task` puts a maker's task on the
  :data:`REMOTE_QUEUE`, which a worker of its own consumes, so a twenty-minute
  render waiting on a laptop never holds one of the two slots everything else
  runs in;
- **at run time**, the worker's ``task_prerun`` hook asks
  :func:`binding_for_task` and binds the answer for the task's duration:
  nothing (run here), the PC's id (run there), or :class:`Offline` - the
  maker's PC is not there, and every port call refuses at once with a sentence
  naming it. The step keeps its state and carries on when the PC is back.

The binding is decided by the campaign, not by the queue a task happened to
arrive on, so a maker's task that reached the ordinary worker still goes to
his PC.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Final

from sqlalchemy.orm import Session

from cros.core.logging import get_logger
from cros.infrastructure.postgres import agents
from cros.infrastructure.postgres.models import Asset, Campaign, Clip, User
from cros.infrastructure.postgres.session import session_scope

logger = get_logger(__name__)

REMOTE_QUEUE: Final = "cros.remote"

#: The tasks whose work calls the media ports, and what their first argument
#: names. A task absent from here never runs on a maker's PC: the gates, the
#: parse and the judge stay on the operator's machine by design.
MEDIA_TASKS: Final[dict[str, str]] = {
    "cros.critical.advance_asset": "asset",
    "cros.critical.retry_asset": "asset",
    "cros.critical.transcribe_asset": "asset",
    "cros.critical.detect_moments": "asset",
    "cros.critical.generate_clip": "clip",
    "cros.critical.qc_clip": "clip",
    "cros.critical.edit_campaign": "campaign",
    "cros.critical.edit_batch": "campaign",
    "cros.critical.produce_campaign": "campaign",
}
_ARGUMENT: Final = {"asset": "asset_id", "clip": "clip_id", "campaign": "campaign_id"}


@dataclass(frozen=True, slots=True)
class Offline:
    """The maker's PC should do this work and is not there."""

    reason: str


Binding = uuid.UUID | Offline | None

#: What the running task is bound to. ``None`` - the default - is "here".
bound_agent: ContextVar[Binding] = ContextVar("cros_bound_agent", default=None)


@contextmanager
def bound(binding: Binding) -> Iterator[None]:
    token = bound_agent.set(binding)
    try:
        yield
    finally:
        bound_agent.reset(token)


def _entity(
    name: str, args: Sequence[Any], kwargs: Mapping[str, Any]
) -> tuple[str, uuid.UUID] | None:
    kind = MEDIA_TASKS.get(name)
    if kind is None:
        return None
    raw = args[0] if args else kwargs.get(_ARGUMENT[kind])
    try:
        return kind, uuid.UUID(str(raw))
    except (TypeError, ValueError):
        return None


def _maker(session: Session, kind: str, entity_id: uuid.UUID) -> uuid.UUID | None:
    campaign_id: uuid.UUID | None
    if kind == "campaign":
        campaign_id = entity_id
    elif kind == "asset":
        asset = session.get(Asset, entity_id)
        campaign_id = asset.campaign_id if asset is not None else None
    else:
        clip = session.get(Clip, entity_id)
        campaign_id = None if clip is None else clip.campaign_id
        if campaign_id is None and clip is not None and clip.asset_id is not None:
            asset = session.get(Asset, clip.asset_id)
            campaign_id = asset.campaign_id if asset is not None else None
    if campaign_id is None:
        return None
    campaign = session.get(Campaign, campaign_id)
    return campaign.maker_id if campaign is not None else None


def maker_for_task(name: str, args: Sequence[Any], kwargs: Mapping[str, Any]) -> uuid.UUID | None:
    """Who makes the videos of the campaign this task works on, if anybody."""
    entity = _entity(name, args, kwargs)
    if entity is None:
        return None
    with session_scope() as session:
        return _maker(session, *entity)


def offline_sentence(owner: str) -> str:
    return (
        f"{owner}'s PC is offline. This video waits and carries on by itself "
        "when CROS-Agent reconnects."
    )


def binding_for_task(name: str, args: Sequence[Any], kwargs: Mapping[str, Any]) -> Binding:
    """Where this task's media work runs: here, on a PC, or nowhere yet."""
    entity = _entity(name, args, kwargs)
    if entity is None:
        return None
    with session_scope() as session:
        maker = _maker(session, *entity)
        if maker is None:
            return None
        agent = agents.online_for(session, maker)
        if agent is not None:
            return agent.id
        person = session.get(User, maker)
        return Offline(offline_sentence(person.display_name if person is not None else "The maker"))


def route_task(name: str, args: Sequence[Any], kwargs: Mapping[str, Any]) -> dict[str, str] | None:
    """Celery's router: a maker's media task goes to the remote queue.

    A lookup that fails sends the task where it would have gone anyway; the
    binding at run time is what decides where its work happens, and it asks
    again.
    """
    if name not in MEDIA_TASKS:
        return None
    try:
        maker = maker_for_task(name, args or (), kwargs or {})
    except Exception as exc:  # routing must never stop a send
        logger.warning("remote.route_lookup_failed", task=name, error=str(exc))
        return None
    return {"queue": REMOTE_QUEUE} if maker is not None else None
