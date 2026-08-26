"""The sweep command, and the process it runs in.

One test here matters more than the rest and it is not about arguments: a
sweep walks the campaign pipeline **inline**, in whatever process called it,
so a command that runs one has to wire the providers first. The worker gets
them from ``worker_process_init``; this command is a different process and got
nothing, so a real tick moved a campaign one step and then stopped on "No brief
parser is configured" - after recording a sweep attempt against the campaign's
three-per-day budget.

That is the family the nine unregistered tasks and the empty source registry
belong to: code that is correct, in a process that never set it up. It is not
visible to a test that stubs ``sweep``, so the test below asserts on the *order
of the two calls* rather than on the outcome of either.
"""

from __future__ import annotations

from typing import Any

import pytest

from cros.cli import sweep as cli
from cros.core.config import Settings

pytestmark = pytest.mark.unit


class Calls:
    """Records what the command did, in the order it did it."""

    def __init__(self, *, enabled: bool = True) -> None:
        self.order: list[str] = []
        self._enabled = enabled

    def wire(self, _settings: Settings | None = None) -> bool:
        self.order.append("wire")
        return True

    def sweep(self, **_kwargs: Any) -> dict[str, Any]:
        self.order.append("sweep")
        return {
            "enabled": self._enabled,
            "totals": {"swept": 1, "moved": 1, "failed": 0, "skipped": 0},
            "kinds": {"campaign": {"swept": 1, "moved": 1, "failed": 0, "skipped": 0}},
        }

    def plan(self, **_kwargs: Any) -> dict[str, tuple[Any, ...]]:
        self.order.append("plan")
        return {"campaign": ()}


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> Calls:
    recorded = Calls()
    monkeypatch.setattr(cli, "configure_providers_from_settings", recorded.wire)
    monkeypatch.setattr(cli, "sweep", recorded.sweep)
    monkeypatch.setattr(cli, "plan", recorded.plan)
    monkeypatch.setattr(cli, "get_settings", Settings)
    return recorded


def test_a_real_tick_wires_the_providers_before_it_sweeps(calls: Calls) -> None:
    """The defect this file exists for.

    Without the wiring the tick still *runs*: it advances everything that needs
    no model and stops at the first gate that does, having already spent an
    attempt from the campaign's budget. Three runs of a command that could
    never have worked would have exhausted it.
    """
    assert cli.main(["--once"]) == 0

    assert calls.order == ["wire", "sweep"]


def test_a_preview_wires_nothing(calls: Calls) -> None:
    """``--dry-run`` decides and touches nothing, so it needs no provider - and
    on a machine with no model key it must keep working."""
    assert cli.main(["--dry-run"]) == 0

    assert calls.order == ["plan"]


def test_a_disabled_sweeper_says_so_rather_than_printing_zeroes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    recorded = Calls(enabled=False)
    monkeypatch.setattr(cli, "configure_providers_from_settings", recorded.wire)
    monkeypatch.setattr(cli, "sweep", recorded.sweep)
    monkeypatch.setattr(cli, "get_settings", Settings)

    assert cli.main(["--once"]) == 0

    assert "CROS_SWEEPER_ENABLED" in capsys.readouterr().out
