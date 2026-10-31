"""The originality gate, on the shapes TikTok struck and the edit that replaces them."""

from __future__ import annotations

from decimal import Decimal

from cros.core.policies.render_loader import load_render_policy
from cros.core.render.models import Cut
from cros.core.render.originality import assess, passages_of

TRAILER = "assets/sth/stranger_than_heaven_ado_tori.mp4"
OTHER = "assets/sth/stranger_than_heaven_german.mp4"


def _cuts(*spans: tuple[str, str, str]) -> tuple[Cut, ...]:
    return tuple(
        Cut(source_storage_key=key, start_s=Decimal(start), end_s=Decimal(end))
        for key, start, end in spans
    )


def _bounds():
    return load_render_policy().originality


def test_the_struck_clip_is_refused() -> None:
    # clip_3_tori_kelly_music_creation.mp4: trailer 26s-46s, played straight.
    report = assess(_cuts((TRAILER, "26", "46")), _bounds())

    assert not report.passed
    assert report.longest_s == Decimal("20.000")
    assert report.longest_share == Decimal("1.00")
    assert len(report.failures) == 3


def test_cutting_the_trailer_at_its_own_scene_changes_is_still_the_trailer() -> None:
    # The source's scene changes at 29.83, 34.73, 38.3, 42.53 - cut there and
    # played in order, the viewer sees the same 20 seconds.
    cuts = _cuts(
        (TRAILER, "26", "29.83"),
        (TRAILER, "29.83", "34.73"),
        (TRAILER, "34.9", "38.3"),
        (TRAILER, "38.3", "46"),
    )

    assert len(passages_of(cuts, join_gap_s=_bounds().join_gap_s)) == 1
    assert not assess(cuts, _bounds()).passed


def test_short_rearranged_passages_pass() -> None:
    cuts = _cuts(
        (TRAILER, "42.5", "46.2"),
        (TRAILER, "14.4", "18.3"),
        (OTHER, "120", "124"),
        (TRAILER, "29.8", "34.7"),
    )

    report = assess(cuts, _bounds())

    assert report.passed, report.failures
    assert len(report.passages) == 4
    assert report.payload()["passed"] is True


def test_two_passages_are_too_few_even_when_short() -> None:
    report = assess(_cuts((TRAILER, "0", "5"), (TRAILER, "30", "35")), _bounds())

    assert not report.passed
    assert any("passage(s)" in failure for failure in report.failures)
