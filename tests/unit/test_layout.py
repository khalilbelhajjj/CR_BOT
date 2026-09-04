"""Reading the composition of a frame that already has one (SPEC 24).

The thresholds in :mod:`cros.core.render.layout` were chosen against
measurements of the operator's own recording rather than guessed, so the tests
that matter here are the ones that reproduce those measurements - the two
layouts that recording actually contains, and the numbers each one produced.

Everything else is a way of saying no. A detector that stacks the two halves of
a newspaper article produces two unreadable columns, and it does it silently:
the clip renders and QC passes. So declining has to be the easy path, and most
of what follows checks that it is.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from cros.core.render.layout import MotionProfile, TileBand, detect_tiles

pytestmark = pytest.mark.unit

W, H = 32, 18


def profile(
    *, band: tuple[int, int], tiles: bool, seam: int = 17, right: int = 40
) -> MotionProfile:
    """A frame that moves inside ``band`` and is still outside it.

    ``tiles`` puts a quiet column at ``seam`` - the gap between two video tiles -
    and ``right`` is how hard the right-hand tile moves, which is what makes the
    balance test mean something.
    """
    cells = [[0] * W for _ in range(H)]
    for y in range(*band):
        for x in range(W):
            if tiles and x == seam:
                cells[y][x] = 1
            else:
                cells[y][x] = 40 if x < seam else right
    rows = tuple(sum(row) for row in cells)
    return MotionProfile(rows=rows, cells=tuple(tuple(row) for row in cells))


# =============================================================================
# The two layouts the recording actually contains
# =============================================================================


def test_two_people_side_by_side_are_found() -> None:
    """The case the whole mode exists for. Measured on the real file: a band
    running 0.22 to 0.72 of the height with the seam at 0.53."""
    band = detect_tiles(profile(band=(4, 13), tiles=True))

    assert band is not None
    assert band.top == Decimal(4) / Decimal(H)
    assert band.bottom == Decimal(13) / Decimal(H)
    assert band.seam == Decimal(17) / Decimal(W)


def test_a_full_frame_graphic_is_refused() -> None:
    """A screenshotted article with no seam in it. Measured on the real file:
    the gutter test scored 0.60 where a two-shot scores 0.96 and 0.99."""
    assert detect_tiles(profile(band=(4, 13), tiles=False)) is None


def test_b_roll_animating_the_whole_frame_is_refused() -> None:
    """Falling money over the entire picture. The band comes out at 1.00 of the
    height, which is not a band - it is the frame."""
    assert detect_tiles(profile(band=(0, H), tiles=True)) is None


def test_a_small_inset_video_is_refused() -> None:
    """An article that is still except for a video in one corner. Measured at
    0.11 of the height, and a band that small is not two people."""
    assert detect_tiles(profile(band=(11, 13), tiles=True)) is None


# =============================================================================
# The other ways of saying no
# =============================================================================


def test_a_seam_away_from_the_middle_is_not_a_seam() -> None:
    """Two tiles meet near the centre. A quiet column at a third of the way
    across is a dark edge in one picture, and cropping either side of it gives
    two thirds of a shot and one third of nothing."""
    assert detect_tiles(profile(band=(4, 13), tiles=True, seam=11)) is None


def test_one_side_doing_all_the_moving_is_refused() -> None:
    """An article with a video in one corner: there is a seam, the band is the
    right size, and all the motion is on one side of it."""
    assert detect_tiles(profile(band=(4, 13), tiles=True, right=1)) is None


def test_one_speaker_talking_while_the_other_listens_is_still_two_people() -> None:
    """The balance bar is deliberately low. Two people in conversation take
    turns, and a nine-second window routinely catches only one of them talking -
    0.43 was measured on such a passage and it is a two-shot."""
    assert detect_tiles(profile(band=(4, 13), tiles=True, right=14)) is not None


@pytest.mark.parametrize(
    "empty",
    [
        MotionProfile(rows=(), cells=()),
        MotionProfile(rows=(0,) * H, cells=tuple((0,) * W for _ in range(H))),
    ],
)
def test_a_frame_that_does_not_move_yields_nothing(empty: MotionProfile) -> None:
    """A still, a slide, a frozen call. There is nothing to stack and nothing to
    measure, and ``None`` is what the caller reframes normally."""
    assert detect_tiles(empty) is None


# =============================================================================
# The band itself
# =============================================================================


def test_a_band_is_fractions_so_a_re_export_still_lands_on_it() -> None:
    """The same recording arrives at 1920x982 today and at 1280x654 when
    somebody re-exports it. A band in pixels would quietly become a band across
    the wrong part of the picture."""
    band = TileBand(top=Decimal("0.25"), bottom=Decimal("0.75"), seam=Decimal("0.5"))

    assert band.height == Decimal("0.5")
    assert TileBand.from_payload(band.payload()) == band


@pytest.mark.parametrize(
    ("top", "bottom", "seam"),
    [("0.5", "0.5", "0.5"), ("0.8", "0.2", "0.5"), ("0", "1", "0"), ("0", "1", "1")],
)
def test_an_impossible_band_is_refused_where_it_is_written(
    top: str, bottom: str, seam: str
) -> None:
    with pytest.raises(ValueError, match=r"band|seam"):
        TileBand(top=Decimal(top), bottom=Decimal(bottom), seam=Decimal(seam))
