"""Taking the dead air off a cut (SPEC 23, SPEC 24).

Every test here is about one asymmetry: this module may move a cut's boundaries
*inward* and never outward. A tightener that could widen a span would be
choosing material the editor did not choose, which is the one thing the whole
index-based design of ``cros.core.content.editor`` exists to prevent.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from itertools import pairwise

import pytest

from cros.core.content.pacing import Pacing, cut_pauses, tighten

pytestmark = pytest.mark.unit

PACING = Pacing(
    lead_in_s=Decimal("0.12"),
    tail_out_s=Decimal("0.22"),
    min_trim_s=Decimal("0.08"),
    max_trim_s=Decimal("2.0"),
    min_pause_s=Decimal("0.60"),
    keep_pause_s=Decimal("0.18"),
    min_span_s=Decimal("0.90"),
)


@dataclass(frozen=True)
class Word:
    start_s: Decimal
    end_s: Decimal


def words(*pairs: tuple[str, str]) -> list[Word]:
    return [Word(start_s=Decimal(start), end_s=Decimal(end)) for start, end in pairs]


def test_the_silence_at_both_ends_comes_off() -> None:
    """The case this module exists for: a segment boundary sits in the pause.

    Whisper closes a segment when it is sure the sentence has ended, which is
    after the speaker has stopped. The span is right and it hesitates at both
    ends.
    """
    result = tighten(
        start_s=Decimal("10.000"),
        end_s=Decimal("15.000"),
        words=words(("10.600", "11.000"), ("11.100", "13.900")),
        pacing=PACING,
    )

    assert result.start_s == Decimal("10.480"), "0.12s before the first word"
    assert result.end_s == Decimal("14.120"), "0.22s after the last"
    assert result.from_head_s == Decimal("0.480")
    assert result.from_tail_s == Decimal("0.880")
    assert result.removed_s == Decimal("1.360")


def test_a_cut_that_already_starts_on_its_first_word_is_left_alone() -> None:
    result = tighten(
        start_s=Decimal("4.000"),
        end_s=Decimal("8.000"),
        words=words(("4.000", "5.000"), ("5.100", "8.000")),
        pacing=PACING,
    )

    assert (result.start_s, result.end_s) == (Decimal("4.000"), Decimal("8.000"))
    assert result.removed_s == Decimal("0")


def test_the_pads_never_push_a_boundary_outside_the_chosen_span() -> None:
    """A word timed slightly outside its segment must not widen the cut.

    The aligner is a second model and is occasionally a few frames out. Trusting
    it here would put material in the clip that the editor never chose - and,
    at the front of a montage, material from before the hook.
    """
    result = tighten(
        start_s=Decimal("20.000"),
        end_s=Decimal("24.000"),
        words=words(("19.900", "21.000"), ("21.100", "24.150")),
        pacing=PACING,
    )

    assert result.start_s == Decimal("20.000")
    assert result.end_s == Decimal("24.000")
    assert result.removed_s == Decimal("0")


def test_a_transcript_without_word_timings_changes_nothing() -> None:
    """The fallback, and it is a real case rather than a defensive one.

    Every transcript stored before word timings existed has none, and the answer
    is the span exactly as the segment boundaries gave it - never an estimate
    from the duration and a word count, which would move a real cut by a guessed
    amount.
    """
    result = tighten(
        start_s=Decimal("1.000"), end_s=Decimal("9.000"), words=[], pacing=PACING
    )

    assert (result.start_s, result.end_s) == (Decimal("1.000"), Decimal("9.000"))
    assert result.removed_s == Decimal("0")


def test_a_span_of_pure_silence_keeps_its_boundaries() -> None:
    """Words exist, but none of them is in this span - music, applause, a pause
    between speakers. Moving the boundaries to words the span does not contain
    would produce a cut of something else entirely."""
    result = tighten(
        start_s=Decimal("30.000"),
        end_s=Decimal("34.000"),
        words=words(("10.000", "12.000"), ("50.000", "52.000")),
        pacing=PACING,
    )

    assert (result.start_s, result.end_s) == (Decimal("30.000"), Decimal("34.000"))


def test_a_trim_too_small_to_hear_is_not_made() -> None:
    """Under ``min_trim_s`` the boundary stays put.

    The reason is the record rather than the sound. Both are inaudible; only one
    of them produces a clip reporting that it removed two hundredths of a second
    of dead air.
    """
    result = tighten(
        start_s=Decimal("5.000"),
        end_s=Decimal("9.000"),
        # 0.14 in, which the 0.12 lead-in leaves 0.02 of - below the floor.
        words=words(("5.140", "8.700")),
        pacing=PACING,
    )

    assert result.start_s == Decimal("5.000"), "the head trim was below the floor"
    assert result.from_head_s == Decimal("0")
    assert result.end_s == Decimal("8.920"), "the tail trim was not"
    assert result.from_tail_s == Decimal("0.080")


def test_one_mistimed_word_cannot_collapse_a_cut() -> None:
    """The failure this cap exists for, and it was found here rather than in a
    render.

    A single word timed near the end of a four-second cut asks for 3.87s off the
    front. That is not a decoder's boundary padding - it is a wrong timing - and
    acting on it left a 0.13s piece, which the floor in ``parse_decision`` would
    then refuse. One bad word costing the whole edit.
    """
    result = tighten(
        start_s=Decimal("0.000"),
        end_s=Decimal("4.000"),
        words=words(("3.990", "3.995")),
        pacing=PACING,
    )

    assert (result.start_s, result.end_s) == (Decimal("0.000"), Decimal("4.000"))
    assert result.removed_s == Decimal("0"), "left alone, not clamped to the cap"


# =============================================================================
# The pauses inside a cut
# =============================================================================
#
# The only thing in the pipeline that makes a clip shorter than the speech in it
# is long. A talking head pauses - to think, to breathe, to let a point land -
# and each of those seconds is one in which a viewer has nothing holding them.


def test_a_long_pause_becomes_a_beat_and_the_cut_becomes_two_spans() -> None:
    spans = cut_pauses(
        start_s=Decimal("0.000"),
        end_s=Decimal("10.000"),
        # 1.5s of nothing between "here" and "and".
        words=words(("0.000", "3.000"), ("4.500", "10.000")),
        pacing=PACING,
    )

    assert spans == (
        (Decimal("0.000"), Decimal("3.090")),
        (Decimal("4.410"), Decimal("10.000")),
    ), "half the kept beat either side of the gap"
    left = sum(end - start for start, end in spans)
    assert Decimal("10.000") - left == Decimal("1.320"), "1.5s of pause less the 0.18s beat"


def test_the_beat_is_not_zero() -> None:
    """Two sentences butted directly together sound like one with a word
    missing, and then the join is what a viewer notices instead of the pace.

    **The beat is measured in the finished clip, not in the source.** The gap
    between the two spans is the material that was removed; what a viewer hears
    is the tail of the first span plus the head of the second, and that is what
    has to add up to ``keep_pause_s``.
    """
    spans = cut_pauses(
        start_s=Decimal("0.000"),
        end_s=Decimal("10.000"),
        words=words(("0.000", "3.000"), ("4.500", "10.000")),
        pacing=PACING,
    )

    after_the_last_word = spans[0][1] - Decimal("3.000")
    before_the_next_one = Decimal("4.500") - spans[1][0]
    assert after_the_last_word + before_the_next_one == PACING.keep_pause_s
    assert after_the_last_word > 0 and before_the_next_one > 0, "a beat on both sides of the join"


def test_the_rhythm_of_a_sentence_is_not_a_pause() -> None:
    """Half a second between two words is how somebody talks. Taking it out
    does not tighten the speech, it clips it."""
    spans = cut_pauses(
        start_s=Decimal("0.000"),
        end_s=Decimal("8.000"),
        words=words(("0.000", "3.000"), ("3.400", "8.000")),
        pacing=PACING,
    )

    assert spans == ((Decimal("0.000"), Decimal("8.000")),), "one span, unchanged"


def test_a_split_that_would_leave_a_fragment_is_not_made() -> None:
    """Cutting either side of three words is a stutter rather than a cut - and
    each span is its own decode at render time, so the ones that are made should
    be worth making."""
    spans = cut_pauses(
        start_s=Decimal("0.000"),
        end_s=Decimal("8.000"),
        # A real pause, but it leaves only 0.4s at the end.
        words=words(("0.000", "6.000"), ("7.600", "8.000")),
        pacing=PACING,
    )

    assert len(spans) == 1


def test_several_pauses_come_out_and_the_words_stay_in_order() -> None:
    spans = cut_pauses(
        start_s=Decimal("0.000"),
        end_s=Decimal("20.000"),
        words=words(
            ("0.000", "4.000"),
            ("6.000", "10.000"),
            ("13.000", "20.000"),
        ),
        pacing=PACING,
    )

    assert len(spans) == 3
    for earlier, later in pairwise(spans):
        assert earlier[1] < later[0], "the spans do not overlap and stay in order"


def test_a_cut_with_no_word_timings_is_not_split() -> None:
    assert cut_pauses(
        start_s=Decimal("0.000"), end_s=Decimal("9.000"), words=[], pacing=PACING
    ) == ((Decimal("0.000"), Decimal("9.000")),)
