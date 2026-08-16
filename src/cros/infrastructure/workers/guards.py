"""Execution guards for critical tasks (SPEC 31, SPEC 49, SPEC 50).

``@critical_task`` wraps any operation that spends money, touches an external
platform, or moves an entity toward publication. It enforces two things:

**The kill switch is checked at execution time.** Not at enqueue time. Work
queued five minutes before the switch was thrown must still refuse to run when
a worker picks it up - that is the entire scenario the switch exists for. A
check performed when the message was produced would sail straight past it.

**A refusal is audited.** Blocked work leaves a ``CRITICAL_TASK_BLOCKED`` event
so that "nothing happened" is distinguishable from "nothing was recorded".

The guard fails closed. If the switch state cannot be read - database down,
connection refused - the operation is blocked, not permitted. An unknown safety
state is not a safe one (SPEC 49).
"""

from __future__ import annotations

import functools
from collections.abc import Callable
from typing import Any, ParamSpec, TypeVar

from cros.core.domain.enums import ActorKind
from cros.core.domain.events import Actor, EntityType, EventType
from cros.core.errors import CrosError, KillSwitchActiveError
from cros.core.logging import get_logger
from cros.core.services.kill_switch import KillSwitch
from cros.infrastructure.postgres.audit import audit_log
from cros.infrastructure.postgres.kill_switch import PostgresKillSwitch
from cros.infrastructure.postgres.session import session_scope

logger = get_logger(__name__)

P = ParamSpec("P")
R = TypeVar("R")

#: Overridable for tests.
_kill_switch: KillSwitch | None = None


def set_kill_switch(switch: KillSwitch | None) -> None:
    global _kill_switch
    _kill_switch = switch


def get_kill_switch() -> KillSwitch:
    global _kill_switch
    if _kill_switch is None:
        _kill_switch = PostgresKillSwitch()
    return _kill_switch


def ensure_operations_allowed(operation: str) -> None:
    """Raise :class:`KillSwitchActiveError` if critical work is blocked.

    Any failure to determine the switch state is itself a block.
    """
    switch = get_kill_switch()
    try:
        state = switch.state()
    except Exception as exc:
        logger.error(
            "kill_switch.read_failed",
            operation=operation,
            error=str(exc),
            action="blocking",
        )
        raise KillSwitchActiveError(
            reason=f"Kill switch state unreadable ({type(exc).__name__}); failing closed"
        ) from exc

    if state.active:
        _record_block(operation, state.reason)
        raise KillSwitchActiveError(reason=state.reason)


def _record_block(operation: str, reason: str | None) -> None:
    """Best-effort audit of a refusal.

    Wrapped: if the database is what is broken, the block must still stand.
    Losing the audit line is bad; letting the operation proceed is worse.
    """
    try:
        with session_scope() as session:
            audit_log.record(
                session,
                event_type=EventType.CRITICAL_TASK_BLOCKED,
                entity_type=EntityType.SYSTEM,
                entity_id=None,
                actor=Actor(ActorKind.SYSTEM, "guards"),
                reason=f"Kill switch active; refused operation {operation}",
                input_={"operation": operation},
                decision={"blocked": True, "kill_switch_reason": reason},
            )
    except Exception as exc:
        logger.error("audit.block_record_failed", operation=operation, error=str(exc))


def critical_task(operation: str) -> Callable[[Callable[P, R]], Callable[P, R]]:
    """Decorate a function as critical work gated by the kill switch.

    Applied *inside* the Celery task body rather than around ``@app.task`` so
    that the guard runs on the worker at execution time, and so the same
    function can be called synchronously in tests without Celery.
    """

    def decorator(func: Callable[P, R]) -> Callable[P, R]:
        @functools.wraps(func)
        def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            ensure_operations_allowed(operation)
            logger.info("critical_task.start", operation=operation)
            try:
                result = func(*args, **kwargs)
            except CrosError as exc:
                logger.warning(
                    "critical_task.refused", operation=operation, code=exc.code, error=str(exc)
                )
                raise
            except Exception as exc:
                logger.error(
                    "critical_task.failed",
                    operation=operation,
                    error=str(exc),
                    error_type=type(exc).__name__,
                )
                raise
            logger.info("critical_task.done", operation=operation)
            return result

        wrapper.__cros_operation__ = operation  # type: ignore[attr-defined]
        return wrapper

    return decorator


def is_guarded(func: Any) -> bool:
    """True when ``func`` carries the critical-task guard.

    Used by a security test to assert that every operation listed in
    ``CRITICAL_OPERATIONS`` is actually wrapped, so a new task cannot slip past
    the switch by simply forgetting the decorator.
    """
    return hasattr(func, "__cros_operation__")
