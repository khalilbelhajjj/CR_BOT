"""The calls a worker hands to a maker's PC, and the wait for their answers.

A worker that needs a port call made on a maker's PC writes it here as a
``queued`` row (:func:`enqueue`) and blocks in :func:`wait`. The PC takes the
oldest queued row (:func:`claim_next`, ``FOR UPDATE SKIP LOCKED`` so two polls
never take the same one), does the work with the same local adapters a worker
would, and answers it (:func:`finish`).

**Three ways a call fails because of the PC rather than the media**, and all
three end the wait with :class:`~cros.core.errors.AgentOfflineError`, which is
a ``ProviderUnavailableError``: the asset or clip keeps its state and carries on
when the PC is back.

- nobody took the call within ``claim_timeout_s``;
- the PC took it and did not answer within the call's lease;
- the PC's key was revoked while it held the call (``agents.revoke``).

An answer carrying an error is the other case - the PC ran the work and the
work failed - and ends the wait with a ``ProviderError`` carrying the PC's
sentence, exactly as the same failure would have run here.

:func:`wait` opens its own short sessions: it runs inside a Celery task that
must not hold a transaction open across a twenty-minute render.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.orm import Session

from cros.core.errors import (
    AgentOfflineError,
    CrosError,
    ProviderError,
    ProviderUnavailableError,
)
from cros.infrastructure.postgres.agents import REVOKED_ERROR
from cros.infrastructure.postgres.models import AgentCall
from cros.infrastructure.postgres.session import session_scope

UNCLAIMED_ERROR: Final = "The PC did not take this call in time."
LEASE_ERROR: Final = "The PC took this call and did not answer within its lease."
#: The failures that are about the PC, not the media - they end a wait offline.
OFFLINE_ERRORS: Final = frozenset({REVOKED_ERROR, UNCLAIMED_ERROR, LEASE_ERROR})
#: Marks an answer the PC gave because it lacks a tool (FFmpeg, a model), not
#: because the media is bad: the wait ends unavailable and the media keeps its state.
UNAVAILABLE_PREFIX: Final = "[unavailable] "


def enqueue(
    session: Session, *, agent_id: uuid.UUID, kind: str, request: dict[str, Any], lease_s: int
) -> uuid.UUID:
    # created_at set here, not by the server default: that one is the
    # transaction's time, and two calls queued in one transaction would tie.
    call = AgentCall(
        agent_id=agent_id,
        kind=kind,
        request=request,
        lease_s=lease_s,
        state="queued",
        created_at=datetime.now(UTC),
    )
    session.add(call)
    session.flush()
    return call.id


def claim_next(
    session: Session, agent_id: uuid.UUID, *, now: datetime | None = None
) -> AgentCall | None:
    """The oldest queued call for this PC, now claimed - or None when there is none."""
    call = session.scalars(
        select(AgentCall)
        .where(AgentCall.agent_id == agent_id, AgentCall.state == "queued")
        .order_by(AgentCall.created_at, AgentCall.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    ).first()
    if call is None:
        return None
    call.state = "claimed"
    call.claimed_at = now or datetime.now(UTC)
    session.flush()
    return call


def finish(
    session: Session,
    call_id: uuid.UUID,
    *,
    agent_id: uuid.UUID,
    result: dict[str, Any] | None,
    error: str | None,
    unavailable: bool = False,
) -> None:
    """Record the PC's answer to a call it holds.

    Refused for a call this PC does not hold, and for one no longer open - a
    call failed by its lease or by a revoke has already ended someone's wait,
    and a late answer must not make it look done.
    """
    call = session.get(AgentCall, call_id, with_for_update=True)
    if call is None or call.agent_id != agent_id:
        raise CrosError("This PC does not hold that call.", call_id=str(call_id))
    if call.state != "claimed":
        raise CrosError("That call is no longer open.", call_id=str(call_id), state=call.state)
    if error is None and result is None:
        raise CrosError("An answer needs a result or an error.", call_id=str(call_id))
    call.state = "failed" if error is not None else "done"
    call.result = result if error is None else None
    call.error = f"{UNAVAILABLE_PREFIX}{error}" if error is not None and unavailable else error
    call.finished_at = datetime.now(UTC)
    session.flush()


def _fail_if(call_id: uuid.UUID, *, state: str, error: str) -> bool:
    """Fail a call still in ``state``. False when it moved on meanwhile."""
    with session_scope() as session:
        call = session.get(AgentCall, call_id, with_for_update=True)
        if call is None or call.state != state:
            return False
        call.state = "failed"
        call.error = error
        call.finished_at = datetime.now(UTC)
        return True


def wait(
    call_id: uuid.UUID,
    *,
    poll_s: float = 0.5,
    claim_timeout_s: float = 60,
    now: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Block until the PC answers this call, and return its result."""
    started = now()
    while True:
        with session_scope() as session:
            call = session.get(AgentCall, call_id)
            if call is None:
                raise AgentOfflineError("The call is gone.", call_id=str(call_id))
            state, error, result = call.state, call.error, call.result
            claimed_at, lease_s = call.claimed_at, call.lease_s

        if state == "done":
            return dict(result or {})
        if state == "failed":
            if error in OFFLINE_ERRORS:
                raise AgentOfflineError(str(error), call_id=str(call_id))
            if error is not None and error.startswith(UNAVAILABLE_PREFIX):
                raise ProviderUnavailableError(error[len(UNAVAILABLE_PREFIX) :])
            raise ProviderError(str(error or "The PC answered with an error."))
        if state == "queued" and now() - started > claim_timeout_s:
            if _fail_if(call_id, state="queued", error=UNCLAIMED_ERROR):
                raise AgentOfflineError(UNCLAIMED_ERROR, call_id=str(call_id))
            continue
        if (
            state == "claimed"
            and claimed_at is not None
            and datetime.now(UTC) - claimed_at > timedelta(seconds=lease_s)
        ):
            if _fail_if(call_id, state="claimed", error=LEASE_ERROR):
                raise AgentOfflineError(LEASE_ERROR, call_id=str(call_id))
            continue
        sleep(poll_s)
