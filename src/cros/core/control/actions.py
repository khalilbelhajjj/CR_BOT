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

**Not every button makes a move.** Two decisions need a value a keyboard cannot
carry - the URL a post went live at, and a view count - and those are declared
in :mod:`cros.core.control.prompts` instead: same :class:`ControlAction` enum,
because the enum is "what a button may name" and the value is persisted, but a
different table, because a question is not a transition. ``ACTION_SPECS`` and
``PROMPT_SPECS`` partition the enum, and a test asserts they do.

``requires_remedy`` and ``supersedes`` exist for the other case: two buttons
that make the same move and mean different things to the person pressing them.
``REVIEW_REQUIRED`` is one state holding campaigns parked for unrelated reasons,
and "Re-run gates" is the right words for a campaign parked on an unpriceable
payout and the wrong ones for a campaign waiting on a channel that did not exist
an hour ago. So ``RE_EVALUATE`` is offered only when the campaign's stored
remedy says it applies, and it *supersedes* ``RERUN_GATES`` when it appears -
one button, not two, for one decision.

The safety property that makes this cheap: a superseding action must declare the
same entity, the same expected state and the same target as the action it
replaces. A unit test asserts it. Presentation may therefore vary with the
remedy; the transition never can, so a wrong remedy on a row is a card with
clumsy wording rather than a campaign moved somewhere it should not go.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from cros.core.domain.enums import CampaignState, ClipState, Remedy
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
    RE_EVALUATE = "re_evaluate"
    REPARSE = "reparse"
    DISCARD = "discard"
    #: Asks rather than moves; its spec lives in ``prompts``. The one thing an
    #: operator could not say from REVIEW_REQUIRED was "I looked, this pattern
    #: matched a word the brief forbids, it is fine".
    CLEAR_ETHICAL_FLAG = "clear_ethical_flag"

    # --- Clip, at VIDEO_REVIEW_REQUIRED ---
    APPROVE_CLIP = "approve_clip"
    REJECT_CLIP_CUT = "reject_clip_cut"
    REJECT_CLIP_MOMENT = "reject_clip_moment"
    REJECT_CLIP_CAPTION = "reject_clip_caption"
    REJECT_CLIP_QUALITY = "reject_clip_quality"

    # --- Clip, at HUMAN_APPROVED. Needs an account, so it is never offered by
    # state alone; see ``requires_payload``.
    PREPARE_PUBLICATION = "prepare_publication"

    # --- Post. These ask a question rather than making a move, and their
    # specs live in ``cros.core.control.prompts`` - one enum for everything a
    # button may name, two tables for the two things a button may do.
    CONFIRM_PUBLISHED = "confirm_published"
    PUBLISH_FAILED = "publish_failed"
    OBSERVE_VIEWS = "observe_views"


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
    #: Offer this action only to an entity whose stored remedy is one of these.
    #: Empty means "always offer", which is what every action written before
    #: remedies existed wants and gets by default.
    requires_remedy: tuple[Remedy, ...] = ()
    #: A more general action this one stands in for when both would be offered.
    #: The replaced action is dropped, so the operator sees one button.
    supersedes: ControlAction | None = None
    #: Payload keys without which this action means nothing - the account to
    #: publish as being the only one today. An action that declares any is
    #: **not** offered by :func:`actions_for`: it cannot be described from a
    #: state alone, so the card that knows the missing fact issues it directly
    #: and :meth:`ActionStore.issue` refuses to mint it without them.
    requires_payload: tuple[str, ...] = ()
    #: Legal from the state, deliberately not put on a card.
    #:
    #: The card is where a campaign is *decided*, and the operator asked on
    #: 2026-09-25 for it to hold the decision and nothing else: "je veux
    #: seulement ces deux la pas d'autre chose". An action that is neither
    #: approving nor refusing the campaign - re-parsing its brief, say - is
    #: still a legal transition and still worth having; it is simply not one of
    #: the two things the card is for, and it is reached from the CLI.
    #:
    #: Distinct from ``requires_payload``, which cannot be offered from a state
    #: at all. This one could be, and is not.
    off_card: bool = False

    @property
    def target_states(self) -> tuple[str, ...]:
        """Every state this action moves the entity through, in order."""
        if self.follow_up is None:
            return (self.target_state,)
        return (self.target_state, self.follow_up.target_state)

    def applies_to(self, remedy: Remedy | None) -> bool:
        """Whether this action is worth putting in front of a human now."""
        if not self.requires_remedy:
            return True
        return remedy is not None and remedy in self.requires_remedy


#: The entity kinds the vocabulary covers. Public because the control plane
#: branches on them - a press is applied differently for each - and a string
#: literal repeated in two modules is a typo waiting to route a clip button
#: through the campaign path.
CAMPAIGN_ENTITY: Final[str] = "campaign"
CLIP_ENTITY: Final[str] = "clip"
POST_ENTITY: Final[str] = "post"

#: **The four clip rejections are questions, not transitions, and they live in**
#: :mod:`cros.core.control.prompts`.
#:
#: They were ordinary actions here until an operator said what the card
#: actually costs them: pressing "Bad cut" ends the clip against a sentence
#: CROS wrote, and there is nowhere to say *where* the cut was bad. The reason
#: is the only record of what was wrong with a clip whose next attempt is a
#: different clip, and a category is not a reason - "the cut is wrong" does not
#: tell the next edit where to start.
#:
#: The category was never the problem; being *only* the category was. So each
#: button now asks, the operator's own sentence is recorded under the category
#: it was filed as, and nothing about the transition changed: same enum member,
#: same terminal ``HUMAN_REJECTED``, same refusal of an empty reason.
#:
#: Left here as a signpost because this is the table a reader looks in first,
#: and an absence with no explanation reads as an omission.


ACTION_SPECS: Final[Mapping[ControlAction, ActionSpec]] = {
    spec.action: spec
    for spec in (
        ActionSpec(
            action=ControlAction.APPROVE,
            entity_type=CAMPAIGN_ENTITY,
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
            entity_type=CAMPAIGN_ENTITY,
            expected_state=CampaignState.RECOMMENDED,
            target_state=CampaignState.HUMAN_REJECTED,
            event_type=EventType.CAMPAIGN_REJECTED,
            reason="Rejected by the operator.",
            label="Reject",
            terminal=True,
        ),
        ActionSpec(
            action=ControlAction.JOINED,
            entity_type=CAMPAIGN_ENTITY,
            expected_state=CampaignState.MANUAL_JOIN_REQUIRED,
            target_state=CampaignState.ACTIVE,
            event_type=EventType.CAMPAIGN_ACTIVATED,
            label="I joined",
            reason="The operator confirms they joined the campaign.",
        ),
        ActionSpec(
            action=ControlAction.NOT_JOINED,
            entity_type=CAMPAIGN_ENTITY,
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
            entity_type=CAMPAIGN_ENTITY,
            expected_state=CampaignState.REVIEW_REQUIRED,
            target_state=CampaignState.ETHICAL_REVIEW,
            event_type=EventType.STATE_TRANSITIONED,
            # "Approve", not "Re-run gates", and the word is doing real work.
            # A card offers the operator two things - take this campaign on, or
            # drop it - and from REVIEW_REQUIRED "take it on" *means* releasing
            # it back into the gates: there is no transition from here to
            # HUMAN_APPROVED and there must not be one (SPEC 5.4). So the
            # button says what the operator is deciding and the machine still
            # re-runs every gate, which can park the campaign again.
            label="Approve",
            reason=(
                "Released from review by the operator; every gate runs again "
                "against the spec already on file."
            ),
        ),
        ActionSpec(
            action=ControlAction.RE_EVALUATE,
            entity_type=CAMPAIGN_ENTITY,
            expected_state=CampaignState.REVIEW_REQUIRED,
            # ETHICAL_REVIEW, not ELIGIBILITY_CHECK, and this is not a
            # convenience. Re-entering at the eligibility gate would reach
            # SCORING without passing the ethical, legal and risk gates, which
            # is exactly the SPEC 5.4 bypass the state machine is built to
            # refuse - it would refuse this one too. The cost of going round
            # again is a database read: the ethical review is cached on
            # (content_hash, policy_version) and the brief has not changed.
            # What changed is the account inventory, and eligibility is
            # re-checked against it on the way past.
            target_state=CampaignState.ETHICAL_REVIEW,
            event_type=EventType.STATE_TRANSITIONED,
            # The same word as the bare release above, for the same reason: it
            # supersedes it, so only ever one of the two is on a card, and the
            # operator is deciding the same thing either way. Which of them
            # actually ran is in the audit trail, where the distinction matters.
            label="Approve",
            reason=(
                "The operator reports the missing channel is now linked; every "
                "gate runs again and eligibility is re-checked against the "
                "accounts currently on file."
            ),
            # Offered only to the campaigns it is an answer for. A campaign
            # parked on an unpriceable payout gets "Re-run gates" instead, and
            # a RE-EVALUATE button there would promise that linking an account
            # fixes something it does not.
            requires_remedy=(Remedy.NEW_CHANNEL, Remedy.RESOLVE_UNKNOWNS),
            supersedes=ControlAction.RERUN_GATES,
        ),
        ActionSpec(
            action=ControlAction.REPARSE,
            entity_type=CAMPAIGN_ENTITY,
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
            # Not a decision about the campaign, so not on the card - the
            # operator asked for the card to hold Approve and Reject and
            # nothing else. Still the only action that can produce a different
            # spec, and still needed: every brief parsed before 2026-09-25
            # carries no `rate_basis_views`, and one quoting a per-100k rate may
            # carry a figure a hundred times too high. Reached with
            # `cros.cli.review --reparse`.
            off_card=True,
        ),
        ActionSpec(
            action=ControlAction.DISCARD,
            entity_type=CAMPAIGN_ENTITY,
            expected_state=CampaignState.REVIEW_REQUIRED,
            target_state=CampaignState.ABANDONED,
            event_type=EventType.CAMPAIGN_REJECTED,
            # "Reject", matching the word the same decision carries at
            # RECOMMENDED. What it does is unchanged and is still terminal; what
            # changed is that an operator reading two cards in two states is no
            # longer asked to work out that "Discard" and "Reject" are the same
            # answer to the same question.
            label="Reject",
            reason="Discarded by the operator without resolving the review.",
            terminal=True,
        ),
        ActionSpec(
            action=ControlAction.APPROVE_CLIP,
            entity_type=CLIP_ENTITY,
            expected_state=ClipState.VIDEO_REVIEW_REQUIRED,
            target_state=ClipState.HUMAN_APPROVED,
            event_type=EventType.VIDEO_APPROVED,
            label="Approve",
            reason="Approved by the operator after watching it.",
            # No follow-up, and the reason changed with M6 without changing the
            # answer. It used to be that PUBLISH_PENDING had nothing behind it;
            # now it has an assisted publisher, and the step still cannot be
            # automatic - preparing a publication needs the account to post as,
            # which is a choice this card was never asked to make.
        ),
        ActionSpec(
            action=ControlAction.PREPARE_PUBLICATION,
            entity_type=CLIP_ENTITY,
            expected_state=ClipState.HUMAN_APPROVED,
            target_state=ClipState.PUBLISH_PENDING,
            event_type=EventType.PUBLISH_REQUESTED,
            # A placeholder. Every button actually rendered for this action
            # says which channel it would post as, because that is the entire
            # decision being made - see ``requires_payload`` below and
            # ``ActionStore.issue``'s ``label`` override.
            label="Prepare for publication",
            reason="Prepared for manual publication by the operator.",
            # The account is not derivable from the clip: allocation does not
            # exist (Known gaps, account allocation), so the operator picks,
            # and a card that could not name the channel would be asking them
            # to publish as whichever one CROS happened to find first.
            requires_payload=("account_id",),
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
            # The actions with *transitions*, not every member of the enum.
            # A prompt action is a perfectly good ControlAction with no
            # ActionSpec, and listing it here would send the reader looking
            # for a row that is deliberately in another table.
            known=sorted(a.value for a in ACTION_SPECS),
        ) from exc


def actions_for(
    entity_type: str, state: str, *, remedy: Remedy | None = None
) -> tuple[ActionSpec, ...]:
    """Every action offerable for an entity sitting in ``state``.

    Ordered: the non-terminal choices first, in declaration order, and
    anything that ends the entity's life last. Declaration order is the order
    an operator should read them in, and a destructive button should never be
    the one nearest the thumb.

    ``remedy`` is the campaign's stored ``review_remedy``, and it only ever
    *narrows* what is offered: an action that declares no ``requires_remedy``
    is offered whatever is passed, so a caller that does not know the remedy
    gets the same vocabulary this function has always returned. Passing one
    can add a more specific button and drop the general button it replaces; it
    can never add a transition that was not already legal from ``state``.
    """
    matching = [
        spec
        for spec in ACTION_SPECS.values()
        if spec.entity_type == entity_type
        and spec.expected_state == state
        and spec.applies_to(remedy)
        # An action needing a payload is offered by the card that holds the
        # missing fact, never by state alone. Returning it here would hand a
        # generic presenter a button it cannot fill in.
        and not spec.requires_payload
        # And one that is legal but is not a decision about the campaign is not
        # what a card is for. See ``ActionSpec.off_card``.
        and not spec.off_card
    ]
    superseded = {spec.supersedes for spec in matching if spec.supersedes is not None}
    offered = [spec for spec in matching if spec.action not in superseded]
    return tuple(sorted(offered, key=lambda spec: spec.terminal))
