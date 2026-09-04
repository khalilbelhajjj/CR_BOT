"""The caption that follows the voice (SPEC 24).

A short is watched with the sound off. The words are the audio track, and a
screenful of them arriving at once is a paragraph to read rather than a voice to
follow - so the word being spoken is lit, and the caption moves at the speed of
the speech. That is the whole feature, and everything below is one of the four
ways it can be wrong: on the wrong word, at the wrong time, reflowing as it
goes, or silently not happening at all.
"""

from __future__ import annotations

import re
from decimal import Decimal
from itertools import pairwise

import pytest

from cros.core.render.models import (
    BurnCaptions,
    CaptionCue,
    CaptionStyle,
    CueWord,
    Position,
    _op_from_payload,
)
from cros.infrastructure.video.ffmpeg_renderer import _ass

pytestmark = pytest.mark.unit

#: What the highlight colour looks like once libass has it: byte-reversed, and
#: preceded by the override that sets it.
LIT = r"{\c&H004DE2FF}"


def word(text: str, start: str, end: str) -> CueWord:
    return CueWord(start_s=Decimal(start), end_s=Decimal(end), text=text)


def burn(**overrides: object) -> BurnCaptions:
    settings: dict[str, object] = {
        "position": Position.BOTTOM,
        "font_size_ratio": Decimal("0.055"),
        "max_chars_per_line": 18,
        "max_lines": 2,
        "box_colour": "#101820",
        "text_colour": "#FFFFFF",
        "style": CaptionStyle.WORD,
        "highlight_colour": "#FFE24D",
    }
    settings.update(overrides)
    return BurnCaptions(**settings)  # type: ignore[arg-type]


def script(cues: tuple[CaptionCue, ...], op: BurnCaptions, offset: str = "0") -> str:
    return _ass(
        cues,
        offset_s=Decimal(offset),
        op=op,
        width=1080,
        height=1920,
        font_name="DejaVu Sans",
        margin_v=442,
    )


def events(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.startswith("Dialogue:")]


def lit_word(event: str) -> str:
    """The word carrying the highlight override in one event."""
    match = re.search(r"\{\\c&H004DE2FF\}([^{]+)\{", event)
    return match.group(1) if match else ""


def times(event: str) -> tuple[str, str]:
    _, start, end, *_ = event.split(",")
    return start, end


CUE = CaptionCue(
    start_s=Decimal("0.000"),
    end_s=Decimal("2.400"),
    text="I made twelve thousand",
    words=(
        word("I", "0.000", "0.150"),
        word("made", "0.200", "0.560"),
        word("twelve", "0.700", "1.200"),
        word("thousand", "1.300", "2.100"),
    ),
)


def test_each_word_is_lit_in_turn_and_only_one_at_a_time() -> None:
    lines = events(script((CUE,), burn()))

    assert [lit_word(line) for line in lines] == ["I", "made", "twelve", "thousand"]
    for line in lines:
        assert line.count(LIT) == 1, "two lit words is two speakers"


def test_a_state_lasts_until_the_next_word_starts_not_until_its_own_ends() -> None:
    """The pause after a word belongs to that word.

    Ending a state where the sound stops leaves the page unlit through every
    gap, and what a viewer sees is the caption blinking between words rather
    than a highlight travelling along it.
    """
    lines = events(script((CUE,), burn()))

    assert times(lines[0]) == ("0:00:00.00", "0:00:00.20"), "'I' holds until 'made' starts"
    assert times(lines[1]) == ("0:00:00.20", "0:00:00.70")
    assert times(lines[-1])[1] == "0:00:02.40", "the last word holds to the end of the cue"


def test_no_gap_is_left_between_states() -> None:
    """Every instant of the cue is covered by exactly one event. A gap is a
    frame with no caption at all, which reads as a rendering fault rather than
    as a pause."""
    lines = events(script((CUE,), burn()))

    for earlier, later in pairwise(lines):
        assert times(earlier)[1] == times(later)[0]


def test_the_page_text_never_changes_while_the_highlight_moves() -> None:
    """The property that keeps the line still.

    Only the colour override moves between states, so libass measures the same
    glyphs every time: the line does not re-wrap, re-centre or jump as the
    highlight travels. It is the reason this is emitted as one Dialogue per word
    rather than as separate lines per word.
    """
    stripped = {
        re.sub(r"\{\\c&H[0-9A-F]{8}\}", "", line.split(",,0,0,0,,")[1])
        for line in events(script((CUE,), burn()))
    }

    assert len(stripped) == 1, f"the page text changed between states: {stripped}"


def test_a_page_ends_exactly_where_the_next_pages_first_word_begins() -> None:
    """Pages break on measured word starts, never on a duration divided up.

    Two words per line, one line per page here, so the second page opens on
    'twelve'.
    """
    lines = events(script((CUE,), burn(max_chars_per_line=11, max_lines=1)))

    first_page = [line for line in lines if lit_word(line) in {"I", "made"}]
    second_page = [line for line in lines if lit_word(line) in {"twelve", "thousand"}]
    assert times(first_page[-1])[1] == "0:00:00.70" == times(second_page[0])[0]


def test_the_line_before_the_first_word_is_up_and_unlit() -> None:
    """A cue whose speech starts after its own beginning shows the page with
    nothing lit, rather than lighting the first word before it is said."""
    cue = CaptionCue(
        start_s=Decimal("0.000"),
        end_s=Decimal("2.000"),
        text="hello there",
        words=(word("hello", "0.600", "1.000"), word("there", "1.100", "1.800")),
    )

    lines = events(script((cue,), burn()))

    assert lit_word(lines[0]) == "", "nothing is lit before anything is said"
    assert times(lines[0]) == ("0:00:00.00", "0:00:00.60")
    assert lit_word(lines[1]) == "hello"


def test_a_word_too_brief_to_read_keeps_its_place_and_loses_its_highlight() -> None:
    """Whisper times an "a" at three hundredths of a second. A highlight that
    short is not read - it is the whole caption twitching - so it is never lit.

    **Which word loses the highlight is the part worth checking.** "a" is the
    word with the short state, so "a" is the one skipped and "lot" takes the
    slot early. The first attempt at this dropped the boundary that arrived too
    soon instead, which left "a" lit while "lot" was being spoken - the same
    defect the rule was written to prevent, one word along.
    """
    cue = CaptionCue(
        start_s=Decimal("0.000"),
        end_s=Decimal("1.500"),
        text="worth a lot",
        words=(
            word("worth", "0.000", "0.300"),
            word("a", "0.320", "0.350"),
            word("lot", "0.360", "1.200"),
        ),
    )

    lines = events(script((cue,), burn()))

    assert [lit_word(line) for line in lines] == ["worth", "lot"]
    assert times(lines[1])[0] == "0:00:00.32", "'lot' takes the slot at the earlier time"
    assert "a" in lines[0].split(",,0,0,0,,")[1], "the word is still on screen"


def test_a_cue_with_no_word_timings_falls_back_to_the_still_caption() -> None:
    """The whole page at once, which is what every transcript decoded before
    word timings existed still gets. Silently producing nothing, or producing an
    estimated highlight, would both be worse."""
    cue = CaptionCue(start_s=Decimal("0"), end_s=Decimal("2"), text="no timings here")

    lines = events(script((cue,), burn()))

    assert len(lines) == 1
    assert LIT not in lines[0]


def test_the_still_style_ignores_word_timings_it_was_given() -> None:
    """A template asking for the still caption gets it even where the words are
    available. The style is the template's decision, not the transcript's."""
    lines = events(script((CUE,), burn(style=CaptionStyle.STATIC)))

    assert all(LIT not in line for line in lines)


def test_a_trims_offset_moves_the_words_with_the_cue() -> None:
    """A trim's cues arrive on the source's clock. If the cue were rebased and
    its words were not, every highlight would sit minutes from its line."""
    cue = CaptionCue(
        start_s=Decimal("30.000"),
        end_s=Decimal("31.500"),
        text="right here",
        words=(word("right", "30.000", "30.400"), word("here", "30.600", "31.200")),
    )

    lines = events(script((cue,), burn(), offset="30"))

    assert times(lines[0]) == ("0:00:00.00", "0:00:00.60")
    assert lit_word(lines[0]) == "right"


def test_the_style_and_its_colour_survive_a_plan_written_and_read_back() -> None:
    """A plan is what a clip is audited against months later, when the template
    has been edited. "This clip's captions moved" has to be answerable from the
    plan alone."""
    op = burn()

    assert _op_from_payload(op.payload()) == op


def test_a_plan_written_before_the_moving_style_existed_reads_as_the_still_one() -> None:
    payload = {
        key: value
        for key, value in burn().payload().items()
        if key not in {"style", "highlight_colour"}
    }

    assert _op_from_payload(payload).style is CaptionStyle.STATIC


# =============================================================================
# The words on a montage's clock
# =============================================================================
#
# A highlight is only better than a still caption while it is on the right word,
# and a montage is where that goes wrong: four pieces from two files, each with
# its own idea of what time it is.


def test_words_are_re_timed_onto_the_finished_clip_with_their_cue() -> None:
    from cros.core.render import Span, retime

    cue = CaptionCue(
        start_s=Decimal("10.000"),
        end_s=Decimal("14.000"),
        text="one two three four",
        words=(
            word("one", "10.000", "10.900"),
            word("two", "11.000", "11.900"),
            word("three", "12.000", "12.900"),
            word("four", "13.000", "13.900"),
        ),
    )

    # Two pieces: 11-14 of this source, then 3 seconds of something else. The
    # second piece's offset is what the first piece's words have to survive.
    retimed = retime(
        [
            ((cue,), Span(start_s=Decimal("11.000"), end_s=Decimal("14.000"))),
            ((), Span(start_s=Decimal("0.000"), end_s=Decimal("3.000"))),
        ]
    )

    assert retimed[0].start_s == Decimal("0.000")
    assert [(str(w.start_s), w.text) for w in retimed[0].words] == [
        ("0.000", "two"),
        ("1.000", "three"),
        ("2.000", "four"),
    ], "'one' is outside the piece; the rest move with it"


def test_a_word_split_by_a_join_belongs_to_the_side_that_holds_most_of_it() -> None:
    """A cue is clipped at a join and a word is not.

    Half a line is still readable, so clipping the cue to the audio is right. A
    word clipped to the join would light for the fifty milliseconds of it that
    survived and then hand over, which reads as the caption stuttering at every
    cut - and there are as many of those as there are joins.
    """
    from cros.core.render import Span, retime

    cue = CaptionCue(
        start_s=Decimal("0.000"),
        end_s=Decimal("4.000"),
        text="mostly kept mostly lost",
        # The join is at 2.0. "kept" is 1.6-2.4, middle 2.0... just outside.
        # "lost" is 1.0-1.8, middle 1.4, inside.
        words=(word("lost", "1.000", "1.800"), word("kept", "1.900", "2.400")),
    )

    retimed = retime([((cue,), Span(start_s=Decimal("0.000"), end_s=Decimal("2.000")))])

    assert [w.text for w in retimed[0].words] == ["lost"], "the word past the join is not clipped"
