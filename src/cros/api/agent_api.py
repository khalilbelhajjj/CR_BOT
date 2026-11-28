"""The routes a maker's PC calls: say hello, take work, answer it, move media.

The program on the PC (``cros.agent``) proves itself on every request with its
PC key, ``Authorization: Bearer <key>``. These paths are outside the cookie
gate on purpose (``auth``): a cookie is a person's credential, the key is the
machine's. An unknown key and a revoked one are both a plain 401.

**A PC key is not a key to the bucket.** A PC reads only the media a call it
holds names - the source a transcription is of, the image a render overlays -
and writes only one object: the output of a render it holds. Everything else
is 403, so a key copied off a friend's PC opens nothing but that PC's own
work in flight.

The long poll holds ``/agent/next`` up to :data:`HOLD_S` seconds, short of
what a quick tunnel or a proxy will keep an idle request open for.
"""

from __future__ import annotations

import hashlib
import tempfile
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from functools import lru_cache
from typing import Annotated, Any, BinaryIO, Final, cast

from fastapi import APIRouter, Header, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from cros.agent.wire import RENDER
from cros.core.errors import CrosError
from cros.core.logging import get_logger
from cros.core.ports.storage import StorageProvider
from cros.infrastructure.postgres import agent_calls, agents
from cros.infrastructure.postgres.models import AgentCall, User
from cros.infrastructure.postgres.session import session_scope

logger = get_logger(__name__)

router = APIRouter(prefix="/agent", tags=["agent"])

#: How long ``/agent/next`` waits for work before answering "nothing".
HOLD_S: float = 25.0
#: How often it looks while it waits.
POLL_S: float = 0.5
#: A rendered clip is tens of megabytes; this is a ceiling against a runaway
#: upload filling the disk, not a size any real clip comes near.
MAX_UPLOAD_BYTES: Final = 2 * 1024**3
_CHUNK: Final = 1024 * 1024
#: The request fields that name an object in storage. A call's request is
#: searched for them to decide what its PC may read.
_KEY_FIELDS: Final = frozenset({"storage_key", "source_storage_key", "output_key"})


def _send(name: str, **kwargs: Any) -> None:
    """Hand one task to the worker, by name. Replaced in tests."""
    from cros.infrastructure.workers.celery_app import celery_app

    celery_app.send_task(name, **kwargs)


@lru_cache(maxsize=1)
def _storage() -> StorageProvider:
    from cros.core.config import get_settings
    from cros.infrastructure.storage.s3_storage import S3Storage

    return S3Storage(get_settings())


@dataclass(frozen=True, slots=True)
class Caller:
    agent_id: uuid.UUID
    user_id: uuid.UUID
    name: str


def _bearer(authorization: str | None) -> str:
    scheme, _, key = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not key.strip():
        raise HTTPException(status_code=401, detail="This needs a PC key.")
    return key.strip()


def _caller(authorization: str | None) -> Caller:
    key = _bearer(authorization)
    with session_scope() as session:
        agent = agents.by_key(session, key)
        if agent is None:
            raise HTTPException(status_code=401, detail="This PC key is unknown or revoked.")
        return Caller(agent_id=agent.id, user_id=agent.user_id, name=agent.name)


Authorization = Annotated[str | None, Header()]


# =============================================================================
# Hello and work
# =============================================================================


class Hello(BaseModel):
    capabilities: dict[str, Any] = Field(default_factory=dict)


@router.post("/hello")
def hello(body: Hello, authorization: Authorization = None) -> dict[str, Any]:
    """The PC is here. Said every 30 s; the answer is who the server thinks it is."""
    key = _bearer(authorization)
    with session_scope() as session:
        agent = agents.by_key(session, key)
        if agent is None:
            raise HTTPException(status_code=401, detail="This PC key is unknown or revoked.")
        came_back = agents.touch(session, agent, capabilities=body.capabilities)
        owner = session.get(User, agent.user_id)
        owner_name = owner.display_name if owner is not None else ""
        agent_id, name, owner_id = agent.id, agent.name, agent.user_id
    if came_back:
        # The PC had been gone: whatever its owner's videos stopped on while it
        # was away carries on now, by itself (``maker_tasks.resume_maker``).
        logger.info("agent.came_back", agent_id=str(agent_id), owner=owner_name)
        try:
            _send("cros.critical.resume_maker", args=[str(owner_id)])
        except Exception as exc:  # broker down: the hello still counts
            logger.warning("agent.resume_not_queued", agent_id=str(agent_id), error=str(exc))
    return {"agent": name, "owner": owner_name, "came_back": came_back}


@router.post("/next")
def next_call(authorization: Authorization = None) -> Response:
    """The PC's next call, or 204 after :data:`HOLD_S` seconds of nothing."""
    caller = _caller(authorization)
    deadline = time.monotonic() + HOLD_S
    while True:
        with session_scope() as session:
            call = agent_calls.claim_next(session, caller.agent_id)
            handed = (
                None
                if call is None
                else {"id": str(call.id), "kind": call.kind, "request": call.request}
            )
        if handed is not None:
            return JSONResponse(handed)
        if time.monotonic() >= deadline:
            return Response(status_code=204)
        time.sleep(POLL_S)


class Answer(BaseModel):
    result: dict[str, Any] | None = None
    error: str | None = Field(default=None, max_length=4000)
    #: The PC lacks the tool for this call (no FFmpeg, no model): the media is
    #: not at fault and keeps its state.
    unavailable: bool = False

    @model_validator(mode="after")
    def _one_of_them(self) -> Answer:
        if (self.result is None) == (self.error is None):
            raise ValueError("an answer is a result or an error, exactly one")
        return self


@router.post("/calls/{call_id}")
def answer(call_id: uuid.UUID, body: Answer, authorization: Authorization = None) -> dict[str, Any]:
    caller = _caller(authorization)
    try:
        with session_scope() as session:
            agent_calls.finish(
                session,
                call_id,
                agent_id=caller.agent_id,
                result=body.result,
                error=body.error,
                unavailable=body.unavailable,
            )
    except CrosError as error:
        raise HTTPException(status_code=409, detail=error.message) from error
    return {"ok": True}


# =============================================================================
# Media
# =============================================================================


def _keys_named(value: Any) -> Iterator[str]:
    """Every storage key a request names, at any depth."""
    if isinstance(value, dict):
        for field, inner in value.items():
            if field in _KEY_FIELDS and isinstance(inner, str):
                yield inner
            else:
                yield from _keys_named(inner)
    elif isinstance(value, list):
        for inner in value:
            yield from _keys_named(inner)


def _held(caller: Caller) -> list[AgentCall]:
    with session_scope() as session:
        return list(
            session.scalars(
                select(AgentCall).where(
                    AgentCall.agent_id == caller.agent_id, AgentCall.state == "claimed"
                )
            )
        )


def _may_read(caller: Caller, key: str) -> bool:
    return any(key in set(_keys_named(call.request)) for call in _held(caller))


def _render_writing(caller: Caller, key: str) -> AgentCall | None:
    """The claimed render of this PC whose output is ``key``, if there is one."""
    for call in _held(caller):
        request = call.request.get("request") if isinstance(call.request, dict) else None
        if call.kind == RENDER and isinstance(request, dict) and request.get("output_key") == key:
            return call
    return None


@router.get("/stat")
def stat(
    key: Annotated[str, Query(min_length=1)], authorization: Authorization = None
) -> dict[str, Any]:
    caller = _caller(authorization)
    if not _may_read(caller, key):
        raise HTTPException(status_code=403, detail="No call this PC holds names that file.")
    try:
        stored = _storage().stat(key)
    except CrosError as error:
        raise HTTPException(status_code=404, detail=error.message) from error
    return {"size_bytes": stored.size_bytes, "checksum_sha256": stored.checksum_sha256}


@router.get("/media")
def media(
    key: Annotated[str, Query(min_length=1)], authorization: Authorization = None
) -> StreamingResponse:
    caller = _caller(authorization)
    if not _may_read(caller, key):
        raise HTTPException(status_code=403, detail="No call this PC holds names that file.")
    storage = _storage()
    try:
        stored = storage.stat(key)
        body = storage.get(key)
    except CrosError as error:
        raise HTTPException(status_code=404, detail=error.message) from error

    def chunks() -> Iterator[bytes]:
        try:
            while block := body.read(_CHUNK):
                yield block
        finally:
            body.close()

    return StreamingResponse(
        chunks(),
        media_type=stored.content_type or "application/octet-stream",
        headers={"Content-Length": str(stored.size_bytes)},
    )


@router.put("/media")
async def upload(
    request: Request,
    key: Annotated[str, Query(min_length=1)],
    authorization: Authorization = None,
) -> dict[str, Any]:
    """The finished clip of a render this PC holds - and nothing else, ever."""
    caller = await run_in_threadpool(_caller, authorization)
    render = await run_in_threadpool(_render_writing, caller, key)
    if render is None:
        raise HTTPException(status_code=403, detail="This PC holds no render writing that file.")
    metadata = dict(render.request["request"].get("metadata") or {})
    content_type = request.headers.get("content-type") or "video/mp4"

    spooled = tempfile.SpooledTemporaryFile(max_size=64 * 1024 * 1024)  # noqa: SIM115
    try:
        received = 0
        digest = hashlib.sha256()
        async for block in request.stream():
            received += len(block)
            if received > MAX_UPLOAD_BYTES:
                raise HTTPException(status_code=413, detail="That file is larger than any clip.")
            digest.update(block)
            spooled.write(block)
        spooled.seek(0)
        # The checksum the local renderer stamps on a clip, computed here from
        # the bytes that arrived rather than taken from the PC.
        metadata["checksum_sha256"] = digest.hexdigest()
        stored = await run_in_threadpool(
            lambda: _storage().put(
                key,
                cast(BinaryIO, spooled),
                content_type=content_type,
                metadata={str(k): str(v) for k, v in metadata.items()},
            )
        )
    finally:
        spooled.close()
    logger.info("agent.uploaded", agent_id=str(caller.agent_id), key=key, size=stored.size_bytes)
    return {
        "key": stored.key,
        "size_bytes": stored.size_bytes,
        "checksum_sha256": stored.checksum_sha256,
    }
