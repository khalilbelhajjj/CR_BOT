"""The control-plane vocabulary (SPEC 4, SPEC 5.3).

The point of declaring actions as data is that the declaration can be checked.
Every spec here is walked against the real state machine, so an action wired to
a transition the machine forbids fails a test rather than an operator's press.
"""

from __future__ import annotations

import pytest

from cros.core.control import (
    ACTION_SPECS,
    CLIP_ENTITY,
    POST_ENTITY,
    PROMPT_SPECS,
    ControlAction,
    ReplyKind,
    actions_for,
    prompt_for,
    spec_for,
)
from cros.core.control.prompts import _ENTITY_STATES, MAX_PLACEHOLDER, prompts_for
from cros.core.domain.enums import CampaignState, ClipState, PostState, Remedy
from cros.core.domain.state_machine import get_machine
from cros.core.errors import CrosError

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("action", list(ACTION_SPECS), ids=lambda a: a.value)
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


@pytest.mark.parametrize("action", list(ACTION_SPECS), ids=lambda a: a.value)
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


def test_re_parsing_a_brief_is_still_possible_and_is_no_longer_on_a_card() -> None:
    """The gap M5 was meant to close, and it stays closed.

    A campaign parked for an incomplete spec that can only re-enter at
    ETHICAL_REVIEW is re-judged on the same cached spec and parks again. The
    re-parse action is the only one that can produce a different spec, so its
    absence would be the difference between a holding state and a dead end -
    which is why what changed on 2026-09-25 was where it is offered, not
    whether it exists. A card holds the two decisions and nothing else; this is
    reached with ``cros.cli.review --reparse``.
    """
    reparse = spec_for(ControlAction.REPARSE)

    assert reparse.target_state == CampaignState.DEDUPED
    assert reparse.expected_state == CampaignState.REVIEW_REQUIRED
    assert reparse.off_card is True
    assert ControlAction.REPARSE not in {
        spec.action for spec in actions_for("campaign", CampaignState.REVIEW_REQUIRED)
    }


def test_review_required_offers_exactly_two_things_and_they_are_the_decision() -> None:
    """Reported on 2026-09-25 as the board's central defect: opening a parked
    campaign offered four buttons with four different verbs, none of them the
    word the operator was looking for. "je veux seulement ces deux la."

    The pair is a release and a refusal, in that order, whatever the state is
    called - and at REVIEW_REQUIRED a release is a release *back into the
    gates*, because there is no transition from here to HUMAN_APPROVED and
    SPEC 5.4 exists to make sure there never is.
    """
    offered = actions_for("campaign", CampaignState.REVIEW_REQUIRED)

    assert [spec.label for spec in offered] == ["Approve", "Reject"]
    assert [spec.action for spec in offered] == [ControlAction.RERUN_GATES, ControlAction.DISCARD]
    assert offered[-1].terminal is True


def test_the_two_buttons_read_the_same_in_every_state_a_campaign_waits_in() -> None:
    """A verb that changes between two cards is a verb the operator has to
    re-read. MANUAL_JOIN_REQUIRED is the exception and is meant to be: "did you
    join?" is a question about a fact only the operator knows, not an approval.
    """
    for state in (CampaignState.RECOMMENDED, CampaignState.REVIEW_REQUIRED):
        assert [spec.label for spec in actions_for("campaign", state)] == ["Approve", "Reject"]

    assert [spec.label for spec in actions_for("campaign", CampaignState.MANUAL_JOIN_REQUIRED)] == [
        "I joined",
        "Did not join",
    ]


def test_a_missing_channel_gets_one_approve_and_not_two() -> None:
    """RE_EVALUATE supersedes the bare release, so a remedy narrows the pair
    rather than adding to it - it was always meant to, and now that both say the
    same word a second one would read as a duplicate rather than as a choice."""
    offered = actions_for("campaign", CampaignState.REVIEW_REQUIRED, remedy=Remedy.NEW_CHANNEL)

    assert [spec.label for spec in offered] == ["Approve", "Reject"]
    assert [spec.action for spec in offered] == [ControlAction.RE_EVALUATE, ControlAction.DISCARD]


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


class TestRemedyGatedActions:
    """One state, several reasons to be in it, different words for each.

    REVIEW_REQUIRED holds campaigns parked for unrelated causes. "Re-run gates"
    is right for one parked on an unpriceable payout and wrong for one waiting
    on a channel that did not exist an hour ago, so the remedy stored on the
    row decides which of the two an operator is shown.
    """

    def test_re_evaluate_is_not_offered_without_a_remedy(self) -> None:
        """A campaign parked for an unrelated reason must not get this button.

        Offering it would promise that linking an account fixes something it
        has nothing to do with.
        """
        offered = {spec.action for spec in actions_for("campaign", CampaignState.REVIEW_REQUIRED)}
        assert ControlAction.RE_EVALUATE not in offered
        assert ControlAction.RERUN_GATES in offered

    @pytest.mark.parametrize("remedy", [Remedy.NEW_CHANNEL, Remedy.RESOLVE_UNKNOWNS])
    def test_an_actionable_remedy_replaces_the_general_button(self, remedy: Remedy) -> None:
        """One button for one decision, not two that do the same thing."""
        offered = [
            spec.action
            for spec in actions_for("campaign", CampaignState.REVIEW_REQUIRED, remedy=remedy)
        ]
        assert ControlAction.RE_EVALUATE in offered
        assert ControlAction.RERUN_GATES not in offered

    @pytest.mark.parametrize("remedy", [Remedy.ESTABLISHED_CHANNEL, Remedy.NONE])
    def test_an_unactionable_remedy_offers_no_re_evaluation(self, remedy: Remedy) -> None:
        """There is nothing to go and do, so there is no button that says there is."""
        offered = {
            spec.action
            for spec in actions_for("campaign", CampaignState.REVIEW_REQUIRED, remedy=remedy)
        }
        assert ControlAction.RE_EVALUATE not in offered
        assert ControlAction.RERUN_GATES in offered

    def test_a_remedy_only_narrows_what_is_offered(self) -> None:
        """The safety property behind gating buttons on a database column.

        Every action a remedy can select was already legal from the state, so
        a wrong ``review_remedy`` on a row costs an oddly worded card - never a
        transition nobody reviewed.
        """
        ungated = {spec.action for spec in actions_for("campaign", CampaignState.REVIEW_REQUIRED)}
        for remedy in Remedy:
            gated = {
                spec.action
                for spec in actions_for("campaign", CampaignState.REVIEW_REQUIRED, remedy=remedy)
            }
            extra = gated - ungated
            for action in extra:
                superseded = ACTION_SPECS[action].supersedes
                assert superseded is not None and superseded in ungated, (
                    f"{action.value} appears only under remedy {remedy.value} "
                    "without superseding an action that is always offered"
                )

    @pytest.mark.parametrize(
        "action",
        [a for a, s in ACTION_SPECS.items() if s.supersedes is not None],
        ids=lambda a: a.value,
    )
    def test_a_superseding_action_makes_the_identical_move(self, action: ControlAction) -> None:
        """Presentation may vary with the remedy. The transition may not.

        This is what makes remedy-gated buttons cheap: a replacement is a
        rewording of a move that was already reviewed, so the worst a bad
        remedy can do is choose the wrong sentence.
        """
        spec = ACTION_SPECS[action]
        assert spec.supersedes is not None
        replaced = ACTION_SPECS[spec.supersedes]
        assert spec.entity_type == replaced.entity_type
        assert spec.expected_state == replaced.expected_state
        assert spec.target_states == replaced.target_states
        assert spec.terminal is replaced.terminal

    def test_re_evaluation_re_enters_at_the_first_gate(self) -> None:
        """SPEC 5.4, and the trap this button was one line away from setting.

        The natural target is ELIGIBILITY_CHECK - that is the gate that
        refused. It would reach SCORING without passing the ethical, legal and
        risk gates, which is exactly the bypass the machine exists to refuse.
        Going round from ETHICAL_REVIEW costs a cached read; the brief has not
        changed, only the account inventory has.
        """
        spec = spec_for(ControlAction.RE_EVALUATE)
        assert spec.target_state == CampaignState.ETHICAL_REVIEW
        assert spec.target_state != CampaignState.ELIGIBILITY_CHECK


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
        "re_evaluate",
        "reparse",
        "discard",
        "approve_clip",
        "reject_clip_cut",
        "reject_clip_moment",
        "reject_clip_caption",
        "reject_clip_quality",
        "prepare_publication",
        "confirm_published",
        "publish_failed",
        "observe_views",
        "clear_ethical_flag",
    }


def test_a_clip_at_review_moves_one_way_and_asks_four() -> None:
    """Approving is a transition; every rejection is a question.

    The rejections used to be transitions carrying a canned sentence, and the
    operator's verdict on that was that the card blocked: pressing one ended
    the clip against a reason CROS had written, with nowhere to say where the
    problem actually was. They ask now, so a clip at review offers exactly one
    button that moves it.
    """
    offered = actions_for(CLIP_ENTITY, ClipState.VIDEO_REVIEW_REQUIRED)
    asked = prompts_for(CLIP_ENTITY, ClipState.VIDEO_REVIEW_REQUIRED)

    assert [spec.action for spec in offered] == [ControlAction.APPROVE_CLIP]
    assert offered[0].terminal is False
    assert [spec.action for spec in asked] == [
        ControlAction.REJECT_CLIP_CUT,
        ControlAction.REJECT_CLIP_MOMENT,
        ControlAction.REJECT_CLIP_CAPTION,
        ControlAction.REJECT_CLIP_QUALITY,
    ]
    assert all(spec.kind is ReplyKind.REASON for spec in asked)


def test_every_clip_rejection_records_a_distinct_category() -> None:
    """The whole point of having four of them.

    Four buttons filing one category would be one button wearing four hats.
    The category is only half the record now - the operator's own sentence is
    stored with it - but it is the half that makes a hundred rejections
    readable, so it still has to differ per button.
    """
    reasons = [spec.reason for spec in prompts_for(CLIP_ENTITY, ClipState.VIDEO_REVIEW_REQUIRED)]

    assert len(reasons) == 4
    assert len(set(reasons)) == 4
    assert all(reason.strip() for reason in reasons)


def test_every_clip_rejection_asks_where_the_problem_is() -> None:
    """A category restated is not an answer.

    "The captions are wrong" is what the button already said. What the next
    edit can act on is where - so each question asks for a place or a time,
    and each placeholder shows one. This is the whole reason the four moved
    tables, and it is cheap enough to pin.
    """
    for spec in prompts_for(CLIP_ENTITY, ClipState.VIDEO_REVIEW_REQUIRED):
        assert "Reply with" in spec.question
        assert spec.placeholder.startswith("e.g. ")
        assert len(spec.placeholder) <= MAX_PLACEHOLDER


def test_no_clip_action_leads_anywhere_but_a_decision() -> None:
    """SPEC 25 stated over the vocabulary.

    Approving a campaign carries a follow-up, because a joined campaign needs a
    human to go and join it. Approving a clip carries none: a follow-up to
    PUBLISH_PENDING would park clips in a state with no publisher behind it,
    and M6 does not exist yet.
    """
    for spec in actions_for(CLIP_ENTITY, ClipState.VIDEO_REVIEW_REQUIRED):
        assert spec.follow_up is None
        assert spec.target_state in (
            ClipState.HUMAN_APPROVED,
            ClipState.HUMAN_REJECTED,
        )


# =============================================================================
# The two tables partition the enum
# =============================================================================


def test_every_action_is_either_a_transition_or_a_question() -> None:
    """One enum, two tables, and nothing may fall between them.

    ``ControlAction`` is "what a button may name" and its values are persisted.
    An action in neither table is a token that can be minted and never honoured;
    an action in both is a button that would make a move *and* ask a question,
    and which of those happened would depend on lookup order.
    """
    transitions = set(ACTION_SPECS)
    questions = set(PROMPT_SPECS)

    assert transitions & questions == set()
    assert transitions | questions == set(ControlAction)


@pytest.mark.parametrize("action", list(PROMPT_SPECS), ids=lambda a: a.value)
def test_every_prompt_expects_a_state_its_entity_can_be_in(action: ControlAction) -> None:
    """A prompt has no transition to validate, so this is what there is to check.

    ``expected_state`` is written onto the token and compared with the entity
    when the answer lands. A prompt declaring a state its entity type can never
    hold would be a question nobody could ever answer, and the failure would be
    silent - a card that renders, a button that presses, and a reply that is
    always too late.
    """
    spec = PROMPT_SPECS[action]
    states = _ENTITY_STATES[spec.entity_type]
    assert spec.expected_state in {state.value for state in states}


def test_a_prepared_post_is_asked_the_two_things_a_button_cannot_carry() -> None:
    """The whole reason this mechanism exists.

    A post waiting to go up has exactly two honest outcomes - it went up, at a
    URL, or it did not, for a reason - and neither is expressible as a keyboard.
    The confirmation comes first for the reason "Approve" precedes "Reject":
    the common answer belongs under the thumb.
    """
    offered = prompts_for(POST_ENTITY, PostState.PENDING)

    assert [spec.action for spec in offered] == [
        ControlAction.CONFIRM_PUBLISHED,
        ControlAction.PUBLISH_FAILED,
    ]
    assert {spec.kind for spec in offered} == {ReplyKind.URL, ReplyKind.REASON}


def test_a_live_post_is_asked_only_for_a_number() -> None:
    offered = prompts_for(POST_ENTITY, PostState.LIVE)

    assert [spec.action for spec in offered] == [ControlAction.OBSERVE_VIEWS]
    assert offered[0].kind is ReplyKind.COUNT


def test_preparing_a_publication_is_never_offered_by_state_alone() -> None:
    """It needs a channel, and a state does not name one.

    ``actions_for`` is what a generic presenter calls; a button it returned for
    this action would carry no account and fail at the moment it was pressed.
    The card that knows which channels exist issues it directly instead.
    """
    offered = actions_for(CLIP_ENTITY, ClipState.HUMAN_APPROVED)

    assert offered == ()
    assert spec_for(ControlAction.PREPARE_PUBLICATION).requires_payload == ("account_id",)


def test_an_action_this_build_does_not_know_asks_no_question() -> None:
    """``prompt_for`` answers ``None`` rather than raising.

    Every pressed button is looked up there first, including tokens written by
    a different build. Refusing belongs to ``spec_for``, which runs next and
    says so properly; a raise here would turn "this is an ordinary transition"
    and "this row is from another version" into the same error.
    """
    assert prompt_for("approve") is None
    assert prompt_for("something_a_later_build_invented") is None
