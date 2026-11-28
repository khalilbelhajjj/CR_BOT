"""A friend's PC: its key, whether it is there, and taking it away.

The key is the PC's whole credential, so it is handled like a password: shown
once when it is made, kept only as its SHA-256, compared by looking the hash
up. A PC is *online* when it said hello in the last :data:`ONLINE_WITHIN_S`
seconds - the agent says hello every 30, so three missed hellos is gone.

Nothing here commits. The caller's ``session_scope`` owns the transaction.
"""

from __future__ import annotations

import hashlib
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.orm import Session

from cros.core.errors import CrosError
from cros.infrastructure.postgres.models import Agent, AgentCall, User

ONLINE_WITHIN_S: Final = 90
REVOKED_ERROR: Final = "PC key revoked"


def _hash(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _now(now: datetime | None) -> datetime:
    return now or datetime.now(UTC)


def create(session: Session, *, user_id: uuid.UUID, name: str) -> tuple[Agent, str]:
    """A new PC for this person, and its key - the only time the key exists in clear."""
    cleaned = " ".join(name.split())[:80] or "My PC"
    key = secrets.token_urlsafe(32)
    agent = Agent(user_id=user_id, name=cleaned, key_sha256=_hash(key), capabilities={})
    session.add(agent)
    session.flush()
    return agent, key


def by_key(session: Session, key: str) -> Agent | None:
    """The PC this key opens, or None - for an unknown key and a revoked one alike."""
    if not key:
        return None
    return session.execute(
        select(Agent).where(Agent.key_sha256 == _hash(key), Agent.revoked_at.is_(None))
    ).scalar_one_or_none()


def revoke(session: Session, agent_id: uuid.UUID, *, by_user_id: uuid.UUID, is_admin: bool) -> None:
    """Take a PC's key away, and fail every call it was holding or would have taken.

    Its owner or an admin. The calls fail now rather than at their lease, so a
    worker waiting on a revoked PC hears so within a poll, not in half an hour.
    """
    agent = session.get(Agent, agent_id)
    if agent is None:
        raise CrosError("No such PC.", agent_id=str(agent_id))
    if agent.user_id != by_user_id and not is_admin:
        raise CrosError("Only the PC's owner or an admin can revoke it.", agent_id=str(agent_id))
    moment = datetime.now(UTC)
    if agent.revoked_at is None:
        agent.revoked_at = moment
    # Through the objects, not a bulk UPDATE: a bulk one wrote the row but left
    # a call already in this session saying ``error=None`` - its synchronisation
    # skips an attribute the object never loaded (probed 2026-11-28). A PC holds
    # a handful of calls at most, so the loop costs nothing.
    held = session.scalars(
        select(AgentCall)
        .where(AgentCall.agent_id == agent_id, AgentCall.state.in_(("queued", "claimed")))
        .with_for_update()
    ).all()
    for call in held:
        call.state = "failed"
        call.error = REVOKED_ERROR
        call.finished_at = moment


def touch(
    session: Session, agent: Agent, *, capabilities: dict[str, Any], now: datetime | None = None
) -> bool:
    """Record a hello. True when the PC had been gone, which is when its work resumes."""
    moment = _now(now)
    came_back = agent.last_seen_at is None or moment - agent.last_seen_at > timedelta(
        seconds=ONLINE_WITHIN_S
    )
    agent.last_seen_at = moment
    agent.capabilities = dict(capabilities)
    return came_back


def is_online(agent: Agent, *, now: datetime | None = None) -> bool:
    if agent.revoked_at is not None or agent.last_seen_at is None:
        return False
    return _now(now) - agent.last_seen_at <= timedelta(seconds=ONLINE_WITHIN_S)


def online_for(
    session: Session, user_id: uuid.UUID, *, now: datetime | None = None
) -> Agent | None:
    """This person's PC that is there now - the most recently seen, if several."""
    since = _now(now) - timedelta(seconds=ONLINE_WITHIN_S)
    return session.execute(
        select(Agent)
        .where(
            Agent.user_id == user_id,
            Agent.revoked_at.is_(None),
            Agent.last_seen_at.is_not(None),
            Agent.last_seen_at >= since,
        )
        .order_by(Agent.last_seen_at.desc())
        .limit(1)
    ).scalar_one_or_none()


def listing(session: Session, *, user_id: uuid.UUID | None = None) -> list[tuple[Agent, str]]:
    """Every PC with its owner's name, newest first; one person's when ``user_id`` is given."""
    query = select(Agent, User.display_name).join(User, User.id == Agent.user_id)
    if user_id is not None:
        query = query.where(Agent.user_id == user_id)
    rows = session.execute(query.order_by(Agent.created_at.desc())).all()
    return [(agent, str(owner)) for agent, owner in rows]
