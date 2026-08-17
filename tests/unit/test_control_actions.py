"""The control-plane vocabulary (SPEC 4, SPEC 5.3).

The point of declaring actions as data is that the declaration can be checked.
Every spec here is walked against the real state machine, so an action wired to
a transition the machine forbids fails a test rather than an operator's press.
"""

from __future__ import annotations

import pytest

from cros.core.control import ACTION_SPECS, ControlAction, actions_for, spec_for
from cros.core.domain.enums import CampaignState
from cros.core.domain.state_machine import get_machine
from cros.core.errors import CrosError

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("action", list(ControlAction), ids=lambda a: a.value)
def test_every_action_declares_a_legal_transition(action: ControlAction) -> None:
    """The vocabulary may not contain a move the machine would refuse.

    Checked including the follow-up, because an approval that could not reach
    MANUAL_JOIN_REQUIRED would leave a campaign approved and stuck.
    """
    spec = ACTION_SPECS[action]
    machine = get_machine(spec.entity_type)

    machine.validate(spec.expected_state, spec.target_state)
    if spec.follow_up is not None:
        machine.validate(spec.target_state, spec.follow_up.target_state)


@pytest.mark.parametrize("action", list(ControlAction), ids=lambda a: a.value)
def test_terminal_flag_matches_the_machine(action: ControlAction) -> None:
    """``terminal`` is a claim about the machine, not a rendering hint.

    The renderer puts terminal actions last. If the flag and the machine ever
    disagree, the button that ends a campaign's life moves under the thumb.
    """
    spec = ACTION_SPECS[action]
    machine = get_machine(spec.entity_type)
    final_state = spec.target_states[-1]
    assert spec.terminal is machine.is_terminal(final_state)


def test_no_action_upgrades_uncertainty_into_approval() -> None:
    """SPEC 5.3, stated over the vocabulary rather than over the machine.

    The machine already forbids REVIEW_REQUIRED -> anything past the gates.
    This asserts the control plane does not even offer to ask.
    """
    forbidden = {
        CampaignState.SCORING,
        CampaignState.RECOMMENDED,
        CampaignState.HUMAN_APPROVED,
        CampaignState.MANUAL_JOIN_REQUIRED,
        CampaignState.ACTIVE,
    }
    for spec in actions_for("campaign", CampaignState.REVIEW_REQUIRED):
        assert not set(spec.target_states) & forbidden


def test_approving_a_campaign_never_joins_it() -> None:
    """SPEC 3.1: approval ends at MANUAL_JOIN_REQUIRED, never at ACTIVE.

    ACTIVE is reachable only by the operator pressing "I joined" afterwards -
    a second, separate human act.
    """
    approve = spec_for(ControlAction.APPROVE)
    assert approve.target_states == (
        CampaignState.HUMAN_APPROVED,
        CampaignState.MANUAL_JOIN_REQUIRED,
    )
    assert CampaignState.ACTIVE not in approve.target_states


def test_recommended_offers_exactly_approve_and_reject() -> None:
    offered = actions_for("campaign", CampaignState.RECOMMENDED)
    assert [spec.action for spec in offered] == [ControlAction.APPROVE, ControlAction.REJECT]


def test_review_required_offers_a_way_to_re_parse() -> None:
    """The gap M5 was meant to close.

    A campaign parked for an incomplete spec that can only re-enter at
    ETHICAL_REVIEW is re-judged on the same cached spec and parks again. The
    re-parse action is the only one that can produce a different spec, so its
    absence would be the difference between a holding state and a dead end.
    """
    offered = actions_for("campaign", CampaignState.REVIEW_REQUIRED)
    reparse = next(spec for spec in offered if spec.action is ControlAction.REPARSE)
    assert reparse.target_state == CampaignState.DEDUPED


def test_destructive_actions_are_offered_last() -> None:
    for state in (CampaignState.RECOMMENDED, CampaignState.MANUAL_JOIN_REQUIRED):
        flags = [spec.terminal for spec in actions_for("campaign", state)]
        assert flags == sorted(flags), f"a terminal action is not last for {state}"


def test_a_state_with_no_actions_offers_nothing() -> None:
    """Not an error. Most states are the system's to leave, not a human's."""
    assert actions_for("campaign", CampaignState.SCORING) == ()
    assert actions_for("clip", CampaignState.RECOMMENDED) == ()


def test_an_unknown_action_is_refused_not_defaulted() -> None:
    """A token naming an action this build does not know was written by another
    version. Refusing is the only safe answer; falling through to a default
    would let an old row choose a transition nobody reviewed."""
    with pytest.raises(CrosError):
        spec_for("promote_to_active")


def test_action_values_are_stable_strings() -> None:
    """These are persisted in ``telegram_actions.action`` and read back by a
    process that may be a different build. Renaming one is a data migration,
    which this test makes visible."""
    assert {a.value for a in ControlAction} == {
        "approve",
        "reject",
        "joined",
        "not_joined",
        "rerun_gates",
        "reparse",
        "discard",
    }
