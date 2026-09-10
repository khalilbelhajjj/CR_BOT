"""Putting an edit's words on the edit's clock (SPEC 24).

The arithmetic is short enough to read and wrong in enough ways to be worth
pinning: an off-by-one in the running offset puts every caption after the first
join on the wrong shot, and the file still renders, still passes QC, and is only
wrong to somebody watching it.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from cros.core.render import MIN_CUE_S, CaptionCue, Span, retime

pytestmark = pytest.mark.unit


def _cue(start: str, end: str, text: str) -> CaptionCue:
    return CaptionCue(start_s=Decimal(start), end_s=Decimal(end), text=text)


def _span(start: str, end: str) -> Span:
    return Span(start_s=Decimal(start), end_s=Decimal(end))


def test_the_first_piece_is_rebased_to_zero() -> None:
    """A cut starting at 0:20 of its source starts at 0:00 of the clip."""
    (cue,) = retime([([_cue("22", "25", "hello")], _span("20", "30"))])

    assert (cue.start_s, cue.end_s) == (Decimal("2.000"), Decimal("5.000"))
    assert cue.text == "hello"


def test_a_later_piece_is_pushed_by_everything_before_it() -> None:
    """The failure this exists for: without the running offset every caption
    after the first join plays over the shot before it."""
    first = ([_cue("0", "4", "one")], _span("0", "10"))
    second = ([_cue("100", "104", "two")], _span("98", "108"))

    one, two = retime([first, second])

    assert (one.start_s, one.end_s) == (Decimal("0.000"), Decimal("4.000"))
    # 10s of piece one, then 2s into piece two.
    assert (two.start_s, two.end_s) == (Decimal("12.000"), Decimal("16.000"))


def test_the_offset_is_the_span_not_the_source() -> None:
    """A ten-minute file contributing four seconds pushes the next piece by
    four, and this is the arithmetic a source duration would get wrong."""
    pieces = [
        ([_cue("500", "504", "a")], _span("500", "504")),
        ([_cue("0", "3", "b")], _span("0", "3")),
    ]
    _, second = retime(pieces)

    assert second.start_s == Decimal("4.000")


def test_a_cue_running_past_the_join_is_cut_where_the_audio_is() -> None:
    """Each piece keeps its own sound, so half a sentence is genuinely what the
    viewer hears. Subtitling the other half would caption a file that does not
    contain it."""
    (cue,) = retime([([_cue("8", "14", "a long sentence")], _span("0", "10"))])

    assert cue.end_s == Decimal("10.000")


def test_a_sliver_left_by_a_join_is_dropped() -> None:
    """There is one of these at every cut. On screen for a tenth of a second
    they read as a rendering fault rather than as words."""
    (kept,) = retime(
        [
            (
                [_cue("9.9", "12", "flash"), _cue("0", "5", "kept")],
                _span("0", "10"),
            )
        ]
    )

    assert kept.text == "kept"


def test_a_cue_exactly_at_the_floor_is_kept() -> None:
    """The boundary, stated: ``MIN_CUE_S`` is the shortest cue that survives,
    not the shortest that is dropped."""
    end = Decimal("10")
    (cue,) = retime([([_cue(str(end - MIN_CUE_S), "12", "edge")], _span("0", str(end)))])

    assert cue.text == "edge"


def test_a_piece_whose_source_was_never_transcribed_contributes_nothing() -> None:
    """Normal, not an error: game capture has no speech, and a montage that
    mixes it with an interview should caption the half that has words."""
    pieces = [
        ([], _span("0", "6")),
        ([_cue("0", "3", "spoken")], _span("0", "5")),
    ]
    (cue,) = retime(pieces)

    assert cue.start_s == Decimal("6.000")


def test_nothing_in_produces_nothing_out() -> None:
    assert retime([]) == ()
