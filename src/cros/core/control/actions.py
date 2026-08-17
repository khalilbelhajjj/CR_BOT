"""What a human may do, declared as data (SPEC 4, SPEC 5.3).

Every button the control plane can render is one row of :data:`ACTION_SPECS`.
A row says which entity the action applies to, which state the entity must
still be in for the action to mean anything, where it moves the entity, and
which audit event records it.

Three consequences follow from keeping this here rather than in the Telegram
adapter, and they are the reason for the module:

* **The button is not the decision.** Telegram sends back an opaque
  ``action_id``; the id points at a stored row that names one of these actions.
  Nothing an operator's phone sends can name a target state, so nothing it
  sends can invent a transition (SPEC 4).
* **The vocabulary is closed.** A unit test walks every spec and asserts the
  transition it declares is legal in the state machine for its entity type. A
  typo, or an action wired to a state the machine forbids, fails a test rather
  than an operator's approval at 2am.
* **A human can never upgrade uncertainty into approval.** There is no action
  from ``REVIEW_REQUIRED`` to anything past the gates - only back to a gate, or
  out. SPEC 5.3 is enforced by the machine, and the vocabulary offers no way to
  ask for the transition the machine would refuse.

``follow_up`` exists for the one case where a single human decision is two
transitions. Approving a campaign moves it to ``HUMAN_APPROVED`` and then
straight to ``MANUAL_JOIN_REQUIRED``: the approval is the human's, the request
to go and join is the system's answer to it, and they are separate facts in the
audit log. They are applied in one transaction, so a campaign can never be left
approved-but-unrequested by a crash between them.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from cros.core.domain.enums import CampaignState
from cros.core.domain.events import EventType
from cros.core.errors import CrosError


class ControlAction(StrEnum):
    """The closed set of things a human may ask the control plane to do.

    Values are lowercase and stable: they are written to
    ``telegram_actions.action`` and read back by an older or newer process than
    the one that wrote them.
    """

    # --- Campaign, at RECOMMENDED ---
    APPROVE = "approve"
    REJECT = "reject"

    # --- Campaign, at MANUAL_JOIN_REQUIRED ---
    JOINED = "joined"
    NOT_JOINED = "not_joined"

    # --- Campaign, at REVIEW_REQUIRED ---
    RERUN_GATES = "rerun_gates"
    REPARSE = "reparse"
    DISCARD = "discard"


@dataclass(frozen=True, slots=True)
class FollowUp:
    """A second transition applied in the same transaction as the first."""

    target_state: str
    event_type: EventType
    reason: str


@dataclass(frozen=True, slots=True)
class ActionSpec:
    """One action, fully described.

    ``expected_state`` is the load-bearing field. It is stored on the issued
    token and passed to the transition applier as ``expected_from``, so a
    button pressed after the entity has moved on is refused against the state
    it was rendered for - not against whatever the entity happens to be in when
    the press arrives.
    """

    action: ControlAction
    entity_type: str
    expected_state: str
    target_state: str
    event_type: EventType
    label: str
    #: Plain-language WHY for the audit log. The actor is recorded separately.
    reason: str
    follow_up: FollowUp | None = None
    #: True when the action ends the entity's life. The renderer puts these
    #: last, and never as the first button under a thumb.
    terminal: bool = False

    @property
    def target_states(self) -> tuple[str, ...]:
        """Every state this action moves the entity through, in order."""
        if self.follow_up is None:
            return (self.target_state,)
        return (self.target_state, self.follow_up.target_state)


_CAMPAIGN: Final[str] = "campaign"


ACTION_SPECS: Final[Mapping[ControlAction, ActionSpec]] = {
    spec.action: spec
    for spec in (
        ActionSpec(
            action=ControlAction.APPROVE,
            entity_type=_CAMPAIGN,
            expected_state=CampaignState.RECOMMENDED,
            target_state=CampaignState.HUMAN_APPROVED,
            event_type=EventType.CAMPAIGN_APPROVED,
            label="Approve",
            reason="Approved by the operator.",
            # SPEC 3.1: CROS never joins a campaign, even where an API exists.
            # Approval buys a request to a human, not an automated join.
            follow_up=FollowUp(
                target_state=CampaignState.MANUAL_JOIN_REQUIRED,
                event_type=EventType.MANUAL_JOIN_REQUESTED,
                reason="Approved; joining this campaign is a manual step (SPEC 3.1).",
            ),
        ),
        ActionSpec(
            action=ControlAction.REJECT,
            entity_type=_CAMPAIGN,
            expected_state=CampaignState.RECOMMENDED,
            target_state=CampaignState.HUMAN_REJECTED,
            event_type=EventType.CAMPAIGN_REJECTED,
            reason="Rejected by the operator.",
            label="Reject",
            terminal=True,
        ),
        ActionSpec(
            action=ControlAction.JOINED,
            entity_type=_CAMPAIGN,
            expected_state=CampaignState.MANUAL_JOIN_REQUIRED,
            target_state=CampaignState.ACTIVE,
            event_type=EventType.CAMPAIGN_ACTIVATED,
            label="I joined",
            reason="The operator confirms they joined the campaign.",
        ),
        ActionSpec(
            action=ControlAction.NOT_JOINED,
            entity_type=_CAMPAIGN,
            expected_state=CampaignState.MANUAL_JOIN_REQUIRED,
            target_state=CampaignState.ABANDONED,
            # Recorded as a rejection rather than a bare transition: the human
            # looked at the campaign a second time and decided against it, and
            # that is the same kind of fact as rejecting it at RECOMMENDED.
            event_type=EventType.CAMPAIGN_REJECTED,
            label="Did not join",
            reason="The operator did not join; the campaign is abandoned.",
            terminal=True,
        ),
        ActionSpec(
            action=ControlAction.RERUN_GATES,
            entity_type=_CAMPAIGN,
            expected_state=CampaignState.REVIEW_REQUIRED,
            target_state=CampaignState.ETHICAL_REVIEW,
            event_type=EventType.STATE_TRANSITIONED,
            label="Re-run gates",
            reason=(
                "Released from review by the operator; every gate runs again "
                "against the spec already on file."
            ),
        ),
        ActionSpec(
            action=ControlAction.REPARSE,
            entity_type=_CAMPAIGN,
            expected_state=CampaignState.REVIEW_REQUIRED,
            # Back to before the parser, not to the first gate. The parse is
            # cached on (parser_version, content_hash), so a campaign parked
            # for an incomplete spec that re-enters at ETHICAL_REVIEW is
            # re-judged on the same spec and parks again. This is the only
            # action that can produce a different spec.
            target_state=CampaignState.DEDUPED,
            event_type=EventType.STATE_TRANSITIONED,
            label="Re-parse the brief",
            reason=(
                "Sent back for re-parsing by the operator; the brief is read "
                "again before any gate runs."
            ),
        ),
        ActionSpec(
            action=ControlAction.DISCARD,
            entity_type=_CAMPAIGN,
            expected_state=CampaignState.REVIEW_REQUIRED,
            target_state=CampaignState.ABANDONED,
            event_type=EventType.CAMPAIGN_REJECTED,
            label="Discard",
            reason="Discarded by the operator without resolving the review.",
            terminal=True,
        ),
    )
}


def spec_for(action: ControlAction | str) -> ActionSpec:
    """Look up one action. Raises rather than returning ``None``.

    A stored token naming an action this build does not know about is a
    genuine error - it means the row was written by a different version - and
    the safe answer is to refuse it, not to fall through to a default.
    """
    try:
        return ACTION_SPECS[ControlAction(action)]
    except (KeyError, ValueError) as exc:
        raise CrosError(
            f"Unknown control action {action!r}",
            known=sorted(a.value for a in ControlAction),
        ) from exc


def actions_for(entity_type: str, state: str) -> tuple[ActionSpec, ...]:
    """Every action offerable for an entity sitting in ``state``.

    Ordered: the non-terminal choices first, in declaration order, and
    anything that ends the entity's life last. Declaration order is the order
    an operator should read them in, and a destructive button should never be
    the one nearest the thumb.
    """
    matching = [
        spec
        for spec in ACTION_SPECS.values()
        if spec.entity_type == entity_type and spec.expected_state == state
    ]
    return tuple(sorted(matching, key=lambda spec: spec.terminal))
