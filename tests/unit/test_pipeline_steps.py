"""The step table, checked against the state machine (SPEC 5, SPEC 16).

``pipeline.STEPS`` says what runs for a campaign in each state. A state missing
from it does not fail loudly - it produces a campaign that quietly stops
moving, which is the hardest kind of bug to notice in a system whose whole job
is to move campaigns.

So the table is not trusted. Every state in the machine is accounted for here:
either something advances it, or it is a state where stopping is the correct
behaviour and the reason is named.
"""

from __future__ import annotations

import uuid

import pytest

from cros.core.control import ControlAction, spec_for
from cros.core.domain.enums import CampaignState
from cros.core.domain.state_machine import CAMPAIGN_MACHINE
from cros.infrastructure.workers.pipeline import STEPS, Walk, stops_at

pytestmark = pytest.mark.unit

#: The non-terminal states where stopping is the point, each for its own reason.
_DELIBERATE_STOPS = {
    # A human is owed a decision. The control plane offers the buttons.
    CampaignState.RECOMMENDED,
    CampaignState.MANUAL_JOIN_REQUIRED,
    CampaignState.REVIEW_REQUIRED,
    # Joined and running. Everything past here is M6's work.
    CampaignState.ACTIVE,
    # Transient. The approval and the join request are one transaction, so a
    # campaign passes through this state and never rests in it - see
    # ``test_no_campaign_can_rest_in_human_approved`` below.
    CampaignState.HUMAN_APPROVED,
}


def test_every_campaign_state_either_advances_or_stops_on_purpose() -> None:
    unaccounted = {
        state
        for state in CAMPAIGN_MACHINE.states
        if state not in STEPS
        and state not in _DELIBERATE_STOPS
        and not CAMPAIGN_MACHINE.is_terminal(state)
    }
    assert not unaccounted, (
        f"{sorted(unaccounted)} has no pipeline step and is not a declared stopping "
        "point. A campaign reaching it would simply stop, with nothing to say so."
    )


def test_no_campaign_can_rest_in_human_approved() -> None:
    """The one state with neither a step nor a human waiting on it.

    That is safe only because reaching it and leaving it are the same
    transaction: ``ControlAction.APPROVE`` declares a follow-up, and
    :meth:`ControlPlane._apply` applies both transitions before committing. If
    the follow-up were ever dropped, an approved campaign would sit in
    HUMAN_APPROVED with nothing in the system able to move it - which is why
    this asserts the follow-up exists rather than trusting the comment above.
    """
    approve = spec_for(ControlAction.APPROVE)
    assert approve.target_state == CampaignState.HUMAN_APPROVED
    assert approve.follow_up is not None
    assert approve.follow_up.target_state == CampaignState.MANUAL_JOIN_REQUIRED


def test_nothing_is_run_for_a_terminal_state() -> None:
    """A step for a terminal state is a step that can never legally do anything.

    Every transition out of a terminal state is refused, so the step would run,
    spend whatever it spends, and then fail at the commit.
    """
    for state in CAMPAIGN_MACHINE.terminal:
        assert state not in STEPS, f"{state} is terminal but has a pipeline step"


def test_stops_at_agrees_with_the_table() -> None:
    for state in CAMPAIGN_MACHINE.states:
        assert stops_at(state) is (state not in STEPS)


def test_the_walk_reads_as_a_path() -> None:
    walk = Walk(
        campaign_id=uuid.uuid4(),
        started_in=CampaignState.DISCOVERED,
        finished_in=CampaignState.RECOMMENDED,
        visited=(CampaignState.DISCOVERED, CampaignState.DEDUPED, CampaignState.RECOMMENDED),
    )
    assert walk.moved
    assert walk.summary() == "DISCOVERED -> DEDUPED -> RECOMMENDED"


def test_a_walk_that_went_nowhere_says_so_rather_than_drawing_an_arrow() -> None:
    walk = Walk(
        campaign_id=uuid.uuid4(),
        started_in=CampaignState.RECOMMENDED,
        finished_in=CampaignState.RECOMMENDED,
        visited=(CampaignState.RECOMMENDED,),
    )
    assert not walk.moved
    assert walk.summary() == "stayed in RECOMMENDED"


def test_a_failed_walk_carries_the_reason_it_stopped() -> None:
    walk = Walk(
        campaign_id=uuid.uuid4(),
        started_in=CampaignState.DEDUPED,
        finished_in=CampaignState.DEDUPED,
        visited=(CampaignState.DEDUPED,),
        error="No brief parser is configured",
    )
    assert "No brief parser is configured" in walk.summary()
