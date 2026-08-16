"""Correlation context (SPEC 33).

A single ``correlation_id`` follows a unit of work across the HTTP request, the
Celery task it enqueues, the provider calls that task makes, and every audit
event written along the way. Without it, a failure in a worker is unlinkable to
the human action that caused it.

Implemented with ``contextvars`` so it survives across function boundaries
without being threaded through every signature, and stays isolated per task.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from typing import Any

_correlation_id: ContextVar[str | None] = ContextVar("cros_correlation_id", default=None)
# Default is None rather than {}: a mutable default on a ContextVar is a single
# object shared by every context that never set one, so an in-place mutation
# anywhere would leak fields into unrelated tasks.
_context_fields: ContextVar[dict[str, Any] | None] = ContextVar("cros_context_fields", default=None)


def _current_fields() -> dict[str, Any]:
    return _context_fields.get() or {}


def new_correlation_id() -> str:
    return str(uuid.uuid4())


def get_correlation_id() -> str | None:
    return _correlation_id.get()


def set_correlation_id(value: str) -> Token[str | None]:
    return _correlation_id.set(value)


def get_context_fields() -> dict[str, Any]:
    """Return a copy of the ambient log fields."""
    return dict(_current_fields())


@contextmanager
def correlation_scope(correlation_id: str | None = None, **fields: Any) -> Iterator[str]:
    """Bind a correlation id and extra log fields for the duration of a block.

    Nested scopes inherit the outer fields and add to them; on exit the previous
    context is restored exactly, so a task cannot leak its identifiers into the
    next one that runs on the same worker thread.
    """
    cid = correlation_id or get_correlation_id() or new_correlation_id()
    merged = {**_current_fields(), **{k: v for k, v in fields.items() if v is not None}}

    cid_token = _correlation_id.set(cid)
    fields_token = _context_fields.set(merged)
    try:
        yield cid
    finally:
        _correlation_id.reset(cid_token)
        _context_fields.reset(fields_token)


def bind_context(**fields: Any) -> None:
    """Add fields to the current scope without opening a new one."""
    merged = {**_current_fields(), **{k: v for k, v in fields.items() if v is not None}}
    _context_fields.set(merged)


def clear_context() -> None:
    """Reset the ambient context. Used between Celery tasks and in tests."""
    _correlation_id.set(None)
    _context_fields.set(None)
