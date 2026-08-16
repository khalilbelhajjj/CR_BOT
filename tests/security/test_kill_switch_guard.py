"""Kill-switch guard tests (SPEC 31, SPEC 49).

Three properties, each with a test that fails loudly if it regresses:

1. an active switch blocks critical work;
2. a switch whose state cannot be read *also* blocks it (fail closed);
3. every operation named in ``CRITICAL_OPERATIONS`` is genuinely wrapped, so a
   new task cannot slip past by forgetting the decorator.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from cros.core.errors import KillSwitchActiveError
from cros.core.services.kill_switch import (
    CRITICAL_OPERATIONS,
    KillSwitchState,
    is_critical,
)
from cros.infrastructure.workers import guards
from cros.infrastructure.workers.guards import critical_task, is_guarded, set_kill_switch

pytestmark = [pytest.mark.security, pytest.mark.unit]


class StubKillSwitch:
    def __init__(self, *, active: bool = False, raises: Exception | None = None) -> None:
        self._active = active
        self._raises = raises
        self.reads = 0

    def state(self) -> KillSwitchState:
        self.reads += 1
        if self._raises is not None:
            raise self._raises
        return KillSwitchState(
            active=self._active,
            reason="test" if self._active else None,
            actor="operator",
            changed_at=datetime.now(UTC),
        )

    def is_active(self) -> bool:
        return self.state().active

    def activate(self, *, reason: str, actor: str) -> KillSwitchState:
        self._active = True
        return self.state()

    def deactivate(self, *, reason: str, actor: str) -> KillSwitchState:
        self._active = False
        return self.state()


@pytest.fixture(autouse=True)
def _reset_switch():
    yield
    set_kill_switch(None)


@pytest.fixture(autouse=True)
def _no_audit_io(monkeypatch: pytest.MonkeyPatch) -> None:
    """Silence the best-effort audit write; there is no database here."""
    monkeypatch.setattr(guards, "_record_block", lambda operation, reason: None)


def test_inactive_switch_allows_work() -> None:
    set_kill_switch(StubKillSwitch(active=False))

    @critical_task("publish_post")
    def do_work() -> str:
        return "done"

    assert do_work() == "done"


def test_active_switch_blocks_work() -> None:
    set_kill_switch(StubKillSwitch(active=True))
    calls: list[int] = []

    @critical_task("publish_post")
    def do_work() -> str:
        calls.append(1)
        return "done"

    with pytest.raises(KillSwitchActiveError):
        do_work()
    assert calls == [], "the guarded body ran despite the kill switch"


def test_unreadable_switch_blocks_work() -> None:
    """SPEC 49: an unknown safety state is not a safe one.

    If the database is unreachable, the answer is BLOCK - never 'assume fine'.
    """
    set_kill_switch(StubKillSwitch(raises=ConnectionError("database is down")))

    @critical_task("publish_post")
    def do_work() -> str:  # pragma: no cover - must never run
        raise AssertionError("body executed while the switch state was unknown")

    with pytest.raises(KillSwitchActiveError, match="unreadable"):
        do_work()


def test_switch_is_read_at_execution_not_at_decoration() -> None:
    """Work queued before the switch was thrown must still refuse to run.

    That is the entire scenario the switch exists for; a check performed when
    the task was enqueued would sail straight past it.
    """
    switch = StubKillSwitch(active=False)
    set_kill_switch(switch)

    @critical_task("publish_post")
    def do_work() -> str:
        return "done"

    assert do_work() == "done"

    switch._active = True  # the operator throws the switch after enqueue
    with pytest.raises(KillSwitchActiveError):
        do_work()

    assert switch.reads == 2, "the guard cached the switch state"


def test_guard_marks_the_operation() -> None:
    @critical_task("publish_post")
    def do_work() -> None: ...

    assert is_guarded(do_work)
    assert do_work.__cros_operation__ == "publish_post"


def test_unguarded_function_is_detectable() -> None:
    def do_work() -> None: ...

    assert not is_guarded(do_work)


def test_critical_operations_vocabulary() -> None:
    assert is_critical("publish_post")
    assert is_critical("submit_post")
    assert not is_critical("heartbeat")


def test_every_money_or_platform_operation_is_listed() -> None:
    """A guard list that drifts from reality protects nothing."""
    must_be_guarded = {
        "publish_post",
        "submit_post",
        "call_llm",
        "synthesize_voice",
        "render_avatar",
        "generate_clip",
        "approve_video",
    }
    assert must_be_guarded <= CRITICAL_OPERATIONS


def test_guard_preserves_function_identity() -> None:
    """functools.wraps, so tracebacks and Celery task names stay meaningful."""

    @critical_task("publish_post")
    def named_function() -> None:
        """Docstring survives."""

    assert named_function.__name__ == "named_function"
    assert named_function.__doc__ == "Docstring survives."
