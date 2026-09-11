"""Finding burned-in words, and refusing to find them where there are none.

The measurement is the half of the text guard that can be wrong in an expensive
direction, so these tests are mostly about what it must *not* report. A run
that is not there costs a real clip a slide it did not need, or - when nothing
fits - a fill drawn wider than the template asked for, which is visible.

The frames are drawn rather than decoded. A fixture video would test FFmpeg's
seeking, the staging copy and the codec as well as the thing being specified,
and none of those can be inspected when it fails.
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit

cv2 = pytest.importorskip("cv2", reason="the vision extra is not installed")
numpy = pytest.importorskip("numpy", reason="the vision extra is not installed")

from cros.infrastructure.video.text_scanner import (  # noqa: E402 - after importorskip
    SCAN_HEIGHT,
    SCAN_WIDTH,
    find_runs,
)

FRAMES = 5
FONT = cv2.FONT_HERSHEY_SIMPLEX


def _blank(value: int = 30) -> object:
    return numpy.full((SCAN_HEIGHT, SCAN_WIDTH), value, dtype=numpy.uint8)


def _stack(draw: object, frames: int = FRAMES) -> object:
    """``frames`` frames, each drawn by ``draw(frame, index)``."""
    out = []
    for index in range(frames):
        frame = _blank()
        draw(frame, index)  # type: ignore[operator]
        out.append(frame)
    return numpy.array(out)


def _text(frame: object, words: str, *, at: tuple[int, int], scale: float = 1.0) -> None:
    cv2.putText(frame, words, at, FONT, scale, 240, 2, cv2.LINE_AA)


def _fraction_of(runs: tuple[object, ...]) -> list[tuple[float, float]]:
    return [(float(run.left), float(run.right)) for run in runs]  # type: ignore[attr-defined]


# =============================================================================
# What it must find
# =============================================================================


def test_a_full_width_headline_is_found_where_it_is() -> None:
    """The frame that shipped the defect: a title across most of the width."""

    def draw(frame: object, _index: int) -> None:
        _text(frame, "MAXIMUM OVERALL LOSS", at=(20, 200), scale=1.1)

    runs = find_runs(_stack(draw))

    assert len(runs) == 1
    left, right = _fraction_of(runs)[0]
    # Drawn from x=20 and about 420 wide in a 640 frame.
    assert left == pytest.approx(20 / SCAN_WIDTH, abs=0.02)
    assert right == pytest.approx(0.69, abs=0.03)


def test_a_lower_third_is_one_run_not_one_per_word() -> None:
    """Two words a space apart are one thing the crop must not cut through."""

    def draw(frame: object, _index: int) -> None:
        _text(frame, "MW4 Open Beta", at=(230, 300), scale=0.7)

    runs = find_runs(_stack(draw))

    assert len(runs) == 1


def test_text_that_moves_with_the_camera_is_still_found() -> None:
    """Static means the *text* held still, which is what a burned caption does
    while everything else in the shot moves."""

    def draw(frame: object, index: int) -> None:
        cv2.circle(frame, (60 + index * 12, 300), 30, 200, -1)
        _text(frame, "THIS WEEKEND", at=(150, 120), scale=1.0)

    assert len(find_runs(_stack(draw))) == 1


# =============================================================================
# What it must not find, which is the expensive half
# =============================================================================


def test_a_moving_face_is_not_text() -> None:
    """Dense high-frequency detail in a different place every frame. This is the
    false positive that would put a zoom cap on every talking head CROS cuts."""

    def draw(frame: object, index: int) -> None:
        cv2.circle(frame, (200 + index * 30, 180), 60, 220, -1)
        cv2.circle(frame, (180 + index * 30, 165), 8, 20, -1)
        cv2.circle(frame, (220 + index * 30, 165), 8, 20, -1)
        cv2.ellipse(frame, (200 + index * 30, 210), (25, 10 + index * 3), 0, 0, 180, 20, -1)

    assert find_runs(_stack(draw)) == ()


def test_a_scrolling_ticker_is_not_text() -> None:
    """It is leaving the shot anyway, so the crop is free to cut through it."""

    def draw(frame: object, index: int) -> None:
        _text(frame, "BREAKING NEWS TONIGHT", at=(400 - index * 60, 330), scale=0.8)

    assert find_runs(_stack(draw)) == ()


def test_the_vertical_detail_of_a_locked_off_shot_is_not_text() -> None:
    """A bookshelf is exactly as still as a caption and is not one. It is
    rejected for being taller than a line of type and narrower than a word."""
    rng = numpy.random.default_rng(7)
    shelf = _blank()
    for x in range(40, 600, 18):
        height = int(rng.integers(40, 120))
        cv2.rectangle(shelf, (x, 240 - height), (x + 14, 240), int(rng.integers(80, 230)), -1)

    assert find_runs(numpy.array([shelf.copy() for _ in range(FRAMES)])) == ()


def test_a_frame_with_nothing_in_it_reports_nothing() -> None:
    """Otsu always finds a threshold, including in noise, so the floor beneath it
    is what makes "there are no strokes here" sayable at all."""
    assert find_runs(numpy.array([_blank() for _ in range(FRAMES)])) == ()


def test_one_frame_cannot_show_that_anything_stood_still() -> None:
    def draw(frame: object, _index: int) -> None:
        _text(frame, "MAXIMUM OVERALL LOSS", at=(20, 200), scale=1.1)

    assert find_runs(_stack(draw, frames=1)) == ()
