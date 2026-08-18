"""State machine tests (SPEC 35: state-machine tests).

These are exhaustive rather than illustrative. Every (from, to) pair in the
cartesian product of each machine's states is checked, so a transition that
someone adds by accident fails a test instead of shipping.

The two most important assertions in this file are ``test_rejected_clip_can_
never_reach_published`` and ``test_qc_failed_can_never_reach_published``: they
are SPEC 25 expressed as executable proof rather than as a promise in prose.
"""

from __future__ import annotations

import itertools

import pytest

from cros.core.domain.enums import CampaignState, ClipState
from cros.core.domain.state_machine import (
    ASSET_MACHINE,
    CAMPAIGN_MACHINE,
    CLIP_MACHINE,
    MACHINES,
    PAYOUT_MACHINE,
    POST_MACHINE,
    SUBMISSION_MACHINE,
    StateMachine,
    get_machine,
)
from cros.core.errors import (
    IllegalTransitionError,
    TerminalStateError,
    UnknownStateError,
)

ALL_MACHINES = [
    CAMPAIGN_MACHINE,
    CLIP_MACHINE,
    POST_MACHINE,
    ASSET_MACHINE,
    SUBMISSION_MACHINE,
    PAYOUT_MACHINE,
]

pytestmark = pytest.mark.unit


# =============================================================================
# Structural invariants - hold for every machine
# =============================================================================


@pytest.mark.parametrize("machine", ALL_MACHINES, ids=lambda m: m.entity_type)
def test_terminal_states_have_no_outgoing_transitions(machine: StateMachine) -> None:
    for state in machine.terminal:
        assert machine.allowed_from(state) == frozenset(), (
            f"{machine.entity_type}.{state} is terminal but declares transitions"
        )


@pytest.mark.parametrize("machine", ALL_MACHINES, ids=lambda m: m.entity_type)
def test_every_state_is_reachable_from_initial(machine: StateMachine) -> None:
    """Unreachable states are dead vocabulary - a typo or a forgotten wire-up."""
    assert machine.unreachable_states() == frozenset()


@pytest.mark.parametrize("machine", ALL_MACHINES, ids=lambda m: m.entity_type)
def test_initial_state_is_not_terminal(machine: StateMachine) -> None:
    assert not machine.is_terminal(machine.initial)


@pytest.mark.parametrize("machine", ALL_MACHINES, ids=lambda m: m.entity_type)
def test_no_self_transitions(machine: StateMachine) -> None:
    """A self-transition would let a retry re-run side effects on re-entry."""
    for state, targets in machine.transitions.items():
        assert state not in targets, f"{machine.entity_type}.{state} transitions to itself"


@pytest.mark.parametrize("machine", ALL_MACHINES, ids=lambda m: m.entity_type)
def test_exhaustive_transition_matrix(machine: StateMachine) -> None:
    """Every declared-illegal pair actually raises.

    The full cartesian product, not a hand-picked sample.
    """
    for from_state, to_state in itertools.product(sorted(machine.states), repeat=2):
        legal = machine.can_transition(from_state, to_state)
        if legal:
            machine.validate(from_state, to_state)  # must not raise
        else:
            with pytest.raises((IllegalTransitionError, TerminalStateError)):
                machine.validate(from_state, to_state)


# =============================================================================
# SPEC 25 - a rejected or failed clip can never be published
# =============================================================================


def test_rejected_clip_can_never_reach_published() -> None:
    """A human rejection is final.

    No retry, no replay, no race, and no future code path can walk a rejected
    clip into PUBLISHED - the state has no outgoing transitions at all.
    """
    reachable = CLIP_MACHINE.reachable_from(ClipState.HUMAN_REJECTED)
    assert ClipState.PUBLISHED not in reachable
    assert reachable == frozenset()


def test_qc_failed_can_never_reach_published() -> None:
    """SPEC 24: QC_FAILED must never become PUBLISHABLE."""
    reachable = CLIP_MACHINE.reachable_from(ClipState.QC_FAILED)
    assert ClipState.PUBLISHED not in reachable
    assert reachable == frozenset()


def test_publish_requires_human_approval_on_every_path() -> None:
    """There is no route to PUBLISHED that skips HUMAN_APPROVED (SPEC 25).

    Proven by removing HUMAN_APPROVED from the graph and showing PUBLISHED
    becomes unreachable from the start.
    """
    without_approval = {
        source: frozenset(t for t in targets if t != ClipState.HUMAN_APPROVED)
        for source, targets in CLIP_MACHINE.transitions.items()
        if source != ClipState.HUMAN_APPROVED
    }
    pruned = StateMachine(
        entity_type="clip-without-approval",
        initial=CLIP_MACHINE.initial,
        transitions=without_approval,
        terminal=CLIP_MACHINE.terminal,
    )
    assert ClipState.PUBLISHED not in pruned.reachable_from(pruned.initial)


def test_clip_happy_path_is_walkable() -> None:
    path = [
        ClipState.ASSET_INGESTED,
        ClipState.TRANSCRIBED,
        ClipState.MOMENT_DETECTED,
        ClipState.CLIP_GENERATED,
        ClipState.QC_PENDING,
        ClipState.VIDEO_REVIEW_REQUIRED,
        ClipState.HUMAN_APPROVED,
        ClipState.PUBLISH_PENDING,
        ClipState.PUBLISHED,
    ]
    for current, following in itertools.pairwise(path):
        CLIP_MACHINE.validate(current, following)


# =============================================================================
# Campaign gate ordering (SPEC 5.4 / V7)
# =============================================================================


def test_scoring_is_unreachable_without_passing_every_gate() -> None:
    """The economic engine cannot be reached before ethics, legal and risk.

    Proven per gate: delete that gate's state and SCORING becomes unreachable.
    """
    gates = [
        CampaignState.ETHICAL_REVIEW,
        CampaignState.LEGAL_REVIEW,
        CampaignState.RISK_REVIEW,
        CampaignState.ELIGIBILITY_CHECK,
    ]
    for gate in gates:
        pruned_transitions = {
            source: frozenset(t for t in targets if t != gate)
            for source, targets in CAMPAIGN_MACHINE.transitions.items()
            if source != gate
        }
        pruned = StateMachine(
            entity_type=f"campaign-without-{gate}",
            initial=CAMPAIGN_MACHINE.initial,
            transitions=pruned_transitions,
            terminal=CAMPAIGN_MACHINE.terminal,
        )
        assert CampaignState.SCORING not in pruned.reachable_from(pruned.initial), (
            f"SCORING is reachable without passing {gate}"
        )


def test_ethical_gate_precedes_economic_scoring() -> None:
    """SPEC 5: an ethically rejected campaign never reaches the economic engine."""
    assert CampaignState.SCORING not in CAMPAIGN_MACHINE.reachable_from(
        CampaignState.REJECTED_ETHICAL
    )


def test_review_required_is_never_auto_approved() -> None:
    """SPEC 5.3: uncertainty may not be upgraded to approval.

    REVIEW_REQUIRED can only return to a gate for a human to resolve, or exit
    to a rejection. It cannot jump forward to SCORING, RECOMMENDED or
    HUMAN_APPROVED.
    """
    allowed = CAMPAIGN_MACHINE.allowed_from(CampaignState.REVIEW_REQUIRED)
    forbidden = {
        CampaignState.SCORING,
        CampaignState.RECOMMENDED,
        CampaignState.HUMAN_APPROVED,
        CampaignState.MANUAL_JOIN_REQUIRED,
        CampaignState.ACTIVE,
    }
    assert allowed & forbidden == set()


def test_scoring_can_park_an_unscoreable_campaign() -> None:
    """M2: "could not be scored" must not be spelled the same way as "not worth it".

    ABANDONED is terminal. Without this edge, a campaign CROS could not price -
    an unquantified payout, or a missing row in the price table - would be
    permanently killed by a gap in our own configuration.
    """
    allowed = CAMPAIGN_MACHINE.allowed_from(CampaignState.SCORING)
    assert CampaignState.REVIEW_REQUIRED in allowed
    assert CampaignState.ABANDONED in allowed
    assert not CAMPAIGN_MACHINE.is_terminal(CampaignState.REVIEW_REQUIRED)
    assert CAMPAIGN_MACHINE.is_terminal(CampaignState.ABANDONED)


def test_parking_at_scoring_does_not_reopen_the_gates() -> None:
    """The park edge must not become a way back into SCORING that skips a gate.

    SCORING -> REVIEW_REQUIRED is safe only because every way out of
    REVIEW_REQUIRED re-enters at or before the *first* gate. Asserted as an
    exact set, so that widening REVIEW_REQUIRED's targets later fails this test
    rather than silently opening the bypass that the comment in
    state_machine.py warns about.

    M5 added DEDUPED, which is earlier than ETHICAL_REVIEW rather than later: a
    campaign re-entering there is re-parsed and then walks all four gates in
    order. The test below proves that directly.
    """
    assert CAMPAIGN_MACHINE.allowed_from(CampaignState.REVIEW_REQUIRED) == frozenset(
        {
            CampaignState.DEDUPED,
            CampaignState.ETHICAL_REVIEW,
            CampaignState.HUMAN_REJECTED,
            CampaignState.ABANDONED,
            CampaignState.KILLED,
        }
    )


def test_re_entry_from_review_never_skips_the_ethical_gate() -> None:
    """Every re-entry point out of REVIEW_REQUIRED still passes ethics first.

    ``test_scoring_is_unreachable_without_passing_every_gate`` proves this over
    the whole machine. This states it about the two edges M5 relies on, because
    they are the ones a future action would be tempted to widen: the fix for
    "the operator corrected the brief" must not become "the operator can put a
    campaign wherever they like".
    """
    for entry in (CampaignState.DEDUPED, CampaignState.ETHICAL_REVIEW):
        pruned = StateMachine(
            entity_type=f"campaign-from-{entry}",
            initial=entry,
            transitions={
                source: frozenset(t for t in targets if t != CampaignState.ETHICAL_REVIEW)
                for source, targets in CAMPAIGN_MACHINE.transitions.items()
                if source != CampaignState.ETHICAL_REVIEW
            },
            terminal=CAMPAIGN_MACHINE.terminal,
        )
        assert CampaignState.SCORING not in pruned.reachable_from(entry), (
            f"re-entering at {entry} reaches SCORING without the ethical gate"
        )


def test_active_requires_manual_join(clock: object) -> None:
    """SPEC 3.1: joining a campaign is manual, so ACTIVE has exactly one entry."""
    entries = {
        source
        for source, targets in CAMPAIGN_MACHINE.transitions.items()
        if CampaignState.ACTIVE in targets
    }
    assert entries == {CampaignState.MANUAL_JOIN_REQUIRED}


def test_human_approval_is_the_only_route_to_manual_join() -> None:
    entries = {
        source
        for source, targets in CAMPAIGN_MACHINE.transitions.items()
        if CampaignState.MANUAL_JOIN_REQUIRED in targets
    }
    assert entries == {CampaignState.HUMAN_APPROVED}


# =============================================================================
# Kill switch reachability (SPEC 31)
# =============================================================================


@pytest.mark.parametrize("machine", [CAMPAIGN_MACHINE, CLIP_MACHINE], ids=["campaign", "clip"])
def test_kill_reachable_from_every_non_terminal_state(machine: StateMachine) -> None:
    """The kill switch must be able to stop anything in flight."""
    for state in machine.states - machine.terminal:
        assert "KILLED" in machine.allowed_from(state), (
            f"{machine.entity_type}.{state} cannot be killed"
        )


# =============================================================================
# Error behaviour
# =============================================================================


def test_unknown_state_raises() -> None:
    with pytest.raises(UnknownStateError):
        CAMPAIGN_MACHINE.validate("NOT_A_STATE", CampaignState.PARSED)


def test_terminal_error_preferred_over_illegal_transition() -> None:
    """The two mean different things to an operator, so they are different types."""
    with pytest.raises(TerminalStateError):
        CAMPAIGN_MACHINE.validate(CampaignState.COMPLETED, CampaignState.ACTIVE)


def test_illegal_transition_carries_context() -> None:
    with pytest.raises(IllegalTransitionError) as exc_info:
        CAMPAIGN_MACHINE.validate(CampaignState.DISCOVERED, CampaignState.ACTIVE)
    error = exc_info.value
    assert error.from_state == CampaignState.DISCOVERED
    assert error.to_state == CampaignState.ACTIVE
    assert error.entity_type == "campaign"
    assert error.code == "ILLEGAL_TRANSITION"


def test_get_machine_registry() -> None:
    for entity_type, machine in MACHINES.items():
        assert get_machine(entity_type) is machine
    with pytest.raises(UnknownStateError):
        get_machine("nonexistent")
