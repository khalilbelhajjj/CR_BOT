"""``--reparse`` on a campaign a stall already left at DEDUPED.

The backlog pass is a loop around this command, and for three sessions it could
not retry its own casualties. ``reparse_brief`` takes the edge
``REVIEW_REQUIRED -> DEDUPED``; a walk that stopped inside the parse had already
arrived at DEDUPED, so the command refused it - and the pass's list is
``REVIEW_REQUIRED``, so the campaign was out of every future run of the pass as
well, waiting on a sweeper that considers four rows a tick.

What the command does there now is resume, and these two tests are about which
of the two things it does: the transition is not taken a second time (there is
no such edge and the reason would be a second record of one decision), and the
walk is. Asserted on the calls rather than on an outcome, for the reason
``test_cli_sweep`` gives: what matters is that the parse is not re-entered by a
route that re-transitions, and no return value shows that.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from cros.cli import review as cli
from cros.core.domain.enums import CampaignState

pytestmark = pytest.mark.unit

REASON = "Spec parsed before the per-100k division."


class Calls:
    """What the command did, in order, and with a state to answer from."""

    def __init__(self, state: CampaignState) -> None:
        self.order: list[str] = []
        self._state = state

    def wire(self, *_args: Any, **_kwargs: Any) -> bool:
        self.order.append("wire")
        return True

    def current_state(self, _campaign_id: uuid.UUID) -> str:
        return self._state.value

    def reparse_brief(self, campaign_id: uuid.UUID, **_kwargs: Any) -> dict[str, Any]:
        self.order.append("reparse_brief")
        return {"campaign_id": str(campaign_id), "state": CampaignState.DEDUPED.value}

    def advance(self, _campaign_id: uuid.UUID) -> int:
        self.order.append("advance")
        return 0


def _calls(monkeypatch: pytest.MonkeyPatch, state: CampaignState) -> Calls:
    recorded = Calls(state)
    monkeypatch.setattr(cli, "configure_providers_from_settings", recorded.wire)
    monkeypatch.setattr(cli, "reparse_brief", recorded.reparse_brief)
    monkeypatch.setattr(cli.pipeline, "current_state", recorded.current_state)
    monkeypatch.setattr(cli, "_advance", recorded.advance)
    return recorded


def test_a_campaign_a_stall_left_at_deduped_is_walked_and_not_re_transitioned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _calls(monkeypatch, CampaignState.DEDUPED)

    assert cli._reparse(uuid.uuid4(), reason=REASON) == 0

    assert "reparse_brief" not in calls.order
    assert calls.order == ["wire", "advance"]


def test_a_parked_campaign_is_still_sent_back_before_the_parser_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _calls(monkeypatch, CampaignState.REVIEW_REQUIRED)

    assert cli._reparse(uuid.uuid4(), reason=REASON) == 0

    assert calls.order == ["wire", "reparse_brief", "advance"]
