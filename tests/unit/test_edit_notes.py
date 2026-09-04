"""What the review card says the edit did (SPEC 4, SPEC 24).

**The defect this closes has happened four times in this project**: something
decided, written to the row, and never shown to the person deciding on it. An
operator approving a montage on a phone could see its size and its shape and
nothing about how it was made - not that silence had been cut out of the middle
of a sentence, not that the crop had moved, not that the captions were timed to
the voice. All three are visible in the video and were visible nowhere else.

The other half of these tests is that a card must never fail to send. Every
input here is a JSONB column written by a version of the code that no longer
exists, so the function reads whatever it is given and answers with what it
could understand.
"""

from __future__ import annotations

from typing import Any

import pytest

from cros.control.views import edit_notes_of

pytestmark = pytest.mark.unit


def plan(**overrides: Any) -> dict[str, Any]:
    document: dict[str, Any] = {
        "refused": False,
        "factors": [],
        "plan": {
            "ops": [{"kind": "reframe"}],
            "cuts": [{"source_storage_key": "a", "start_s": "0", "end_s": "8"}],
        },
    }
    document["plan"].update(overrides.pop("plan", {}))
    document.update(overrides)
    return document


def test_a_montage_says_how_many_pieces_and_from_how_many_files() -> None:
    notes = edit_notes_of(
        plan(
            plan={
                "ops": [{"kind": "assemble"}, {"kind": "reframe"}],
                "cuts": [
                    {"source_storage_key": "a", "start_s": "0", "end_s": "5"},
                    {"source_storage_key": "b", "start_s": "0", "end_s": "5"},
                    {"source_storage_key": "b", "start_s": "9", "end_s": "14"},
                ],
            }
        )
    )

    assert notes[0] == "Cut from 3 pieces across 2 sources; every join is audible."


def test_a_single_cut_says_nothing_about_pieces() -> None:
    """A trim is not an edit, and a card claiming "cut from 1 piece" would be
    describing work that was not done."""
    assert edit_notes_of(plan()) == ()


def test_the_silence_removed_is_reported_in_seconds_and_says_where() -> None:
    """Seconds rather than a count of edits, because seconds are what a viewer
    experiences. Where it came from matters too: dead air at a join is expected,
    and a cut inside a sentence is the thing to listen for."""
    notes = edit_notes_of(
        plan(),
        [
            {"trimmed_s": "2.4", "spans": [{"start_s": "0"}, {"start_s": "8"}]},
            {"trimmed_s": "1.1", "spans": [{"start_s": "3"}]},
        ],
    )

    assert "3.5s of silence removed, 1 of them mid-sentence." in notes


def test_silence_too_small_to_notice_is_not_reported() -> None:
    assert edit_notes_of(plan(), [{"trimmed_s": "0.02", "spans": [{}]}]) == ()


def test_word_timed_captions_are_named_and_still_ones_are_not() -> None:
    """The card says what to check. A caption that follows the voice is right or
    obviously wrong within a second of watching; a still one is not the same
    thing to look at."""
    moving = edit_notes_of(
        plan(plan={"ops": [{"kind": "burn_captions", "style": "WORD"}], "cuts": []})
    )
    still = edit_notes_of(
        plan(plan={"ops": [{"kind": "burn_captions", "style": "STATIC"}], "cuts": []})
    )

    assert "Captions follow the spoken word." in moving
    assert still == ()


def test_a_caption_op_from_before_the_moving_style_reads_as_still() -> None:
    assert edit_notes_of(plan(plan={"ops": [{"kind": "burn_captions"}], "cuts": []})) == ()


def test_a_crop_that_moves_says_how_often_and_one_that_holds_says_that() -> None:
    """Counted in moves, not keyframes. "4 points" is a number about the file
    format; "moves twice" is a number about the picture."""
    moved = edit_notes_of(
        plan(
            plan={
                "ops": [{"kind": "reframe"}],
                "cuts": [
                    {
                        "source_storage_key": "a",
                        "start_s": "0",
                        "end_s": "9",
                        "crop_path": [
                            {"at_s": "0", "centre_x": "0.2"},
                            {"at_s": "3", "centre_x": "0.2"},
                            {"at_s": "3.5", "centre_x": "0.7"},
                        ],
                    }
                ],
            }
        )
    )
    held = edit_notes_of(
        plan(
            plan={
                "ops": [{"kind": "reframe"}],
                "cuts": [
                    {
                        "source_storage_key": "a",
                        "start_s": "0",
                        "end_s": "9",
                        "crop_path": [{"at_s": "0", "centre_x": "0.25"}],
                    }
                ],
            }
        )
    )

    assert "The crop is placed where the picture is, and moves once." in moved
    assert "The crop is placed where the picture is, and holds there." in held


def test_a_centred_crop_says_nothing_at_all() -> None:
    """Which is right: a centred crop is what every clip has always had, and a
    card announcing it would be announcing the absence of a feature."""
    assert edit_notes_of(plan()) == ()


# =============================================================================
# What is shown, and what is deliberately not
# =============================================================================


def test_an_adjustment_the_operator_can_act_on_is_shown() -> None:
    notes = edit_notes_of(
        plan(
            factors=[
                {
                    "code": "caption_page_narrowed_for_word_style",
                    "label": "Caption pages cut to 18 characters over 2 lines",
                    "impact": "ADJUSTMENT",
                    "detail": "...",
                }
            ]
        )
    )

    assert notes == ("Caption pages cut to 18 characters over 2 lines",)


def test_a_disclosure_is_not_shown() -> None:
    """A disclosure is CROS saying what it did; an adjustment is CROS saying the
    clip is not the one the template asked for. Only the second names an action,
    and a card that lists both is a log."""
    notes = edit_notes_of(
        plan(
            factors=[
                {
                    "code": "source_carries_subtitles",
                    "label": "The footage has subtitles of its own",
                    "impact": "DISCLOSURE",
                    "detail": "...",
                }
            ]
        )
    )

    assert notes == ()


def test_a_fact_the_notes_already_state_is_not_repeated_by_a_factor() -> None:
    """The two are not duplicates in the strict sense - the factor counts what
    the plan did to the spans, the note counts what the decision took out of the
    footage - which is exactly why printing both is bad: it asks the reader to
    reconcile two numbers about one thing."""
    notes = edit_notes_of(
        plan(
            factors=[
                {
                    "code": "pauses_removed_inside_pieces",
                    "label": "3 silences cut out of the middle of a piece",
                    "impact": "ADJUSTMENT",
                    "detail": "...",
                }
            ]
        ),
        [{"trimmed_s": "3.5", "spans": [{"start_s": "0"}, {"start_s": "8"}]}],
    )

    assert notes == ("3.5s of silence removed, 1 of them mid-sentence.",)


# =============================================================================
# A card must never fail to send
# =============================================================================


@pytest.mark.parametrize(
    "document",
    [
        None,
        "not a document",
        {},
        {"plan": None},
        {"plan": "refused"},
        {"plan": {}},
        {"plan": {"ops": "wrong", "cuts": "wrong"}},
        {"plan": {"ops": [None, 7], "cuts": [None, "x"]}},
        {"plan": {"ops": [], "cuts": []}, "factors": "wrong"},
        {"plan": {"ops": [], "cuts": []}, "factors": [None, {"impact": "ADJUSTMENT"}]},
    ],
)
def test_an_unreadable_plan_produces_no_notes_rather_than_an_error(document: Any) -> None:
    """These are JSONB columns written by versions of this code that no longer
    exist. A card that cannot describe the edit is still worth sending; one that
    raises while formatting is a decision nobody gets to make."""
    assert edit_notes_of(document) == ()


@pytest.mark.parametrize(
    "assembled",
    [None, "wrong", [], [None], [{"trimmed_s": "not a number"}], [{"spans": "wrong"}]],
)
def test_an_unreadable_piece_list_produces_no_silence_note(assembled: Any) -> None:
    assert edit_notes_of(plan(), assembled) == ()
