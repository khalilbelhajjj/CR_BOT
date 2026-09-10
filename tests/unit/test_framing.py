"""Placing a crop where the picture is (SPEC 24).

Two things are being specified, and the second is the one that matters.

The first is that the crop follows: a subject on one side of a 16:9 frame is in
the middle of the 9:16 one.

The second is that it **hardly ever moves**. A crop that follows a measurement
frame by frame is worse than one that never moves at all - it is handheld
footage nobody asked for, and on a phone it reads as a fault in the video rather
than as camera work. Most of the tests below are about refusing to move.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from cros.core.domain.enums import ContentType
from cros.core.ports.salience import SalienceSample
from cros.core.render import FitMode, SourceMedia, TemplateSpec
from cros.core.render.framing import FramingRules, crop_window_ratio, plan_path
from cros.infrastructure.video.ffmpeg_renderer import _crop_placement, _path_expression

pytestmark = pytest.mark.unit

RULES = FramingRules(
    dead_zone_ratio=Decimal("0.08"),
    settle_s=Decimal("0.80"),
    move_s=Decimal("0.50"),
    min_share=Decimal("0.15"),
    min_coverage=Decimal("0.50"),
)


def samples(*pairs: tuple[str, str], share: str = "0.6") -> list[SalienceSample]:
    return [
        SalienceSample(at_s=Decimal(at), centre_x=Decimal(x), share=Decimal(share))
        for at, x in pairs
    ]


def run(x: str, *, frm: str, to: str, share: str = "0.6") -> list[SalienceSample]:
    """Samples every half second across ``[frm, to)``, all saying the same thing.

    Written as a half-open range on purpose: two runs butted together must not
    both produce a sample at the instant they meet, or the scan describes two
    subjects in two places at the same moment - which is a fixture that tests
    the sorting rather than the following.
    """
    out: list[SalienceSample] = []
    at = Decimal(frm)
    while at < Decimal(to):
        out.append(SalienceSample(at_s=at, centre_x=Decimal(x), share=Decimal(share)))
        at += Decimal("0.5")
    return out


# =============================================================================
# Following
# =============================================================================


def test_a_subject_that_crosses_the_frame_is_followed() -> None:
    scan = run("0.20", frm="0", to="4") + run("0.80", frm="4", to="10")

    path = plan_path(scan, start_s=Decimal("0"), end_s=Decimal("10"), rules=RULES)

    assert [str(point.centre_x) for point in path] == ["0.20", "0.20", "0.80"]
    assert path[0].at_s == Decimal("0")
    assert path[2].at_s - path[1].at_s == RULES.move_s, "the move takes move_s, and eases"


def test_the_move_begins_when_the_drift_began_not_when_it_was_confirmed() -> None:
    """Confirming a move takes ``settle_s``. Starting the slide at that point
    would put the crop behind the subject by exactly that long, every time."""
    scan = run("0.20", frm="0", to="4") + run("0.80", frm="4", to="10")

    path = plan_path(scan, start_s=Decimal("0"), end_s=Decimal("10"), rules=RULES)

    assert path[1].at_s == Decimal("4.000"), "the drift began at 4.0s, and so does the move"


def test_a_speaker_who_never_moves_but_stands_to_one_side_still_gets_a_path() -> None:
    """One point is a static crop, and a static crop off the centre is the whole
    win on the most common footage there is."""
    path = plan_path(
        run("0.25", frm="0", to="10"), start_s=Decimal("0"), end_s=Decimal("10"), rules=RULES
    )

    assert len(path) == 1
    assert path[0].centre_x == Decimal("0.25")


# =============================================================================
# Refusing to move
# =============================================================================


def test_a_subject_already_centred_produces_no_path_at_all() -> None:
    """Not a path saying 0.5 - no path. An expression that evaluates to the
    centre is the same picture through a slower filter, and a different
    filtergraph string for a clip identical to one rendered last week."""
    assert (
        plan_path(
            run("0.5", frm="0", to="10"), start_s=Decimal("0"), end_s=Decimal("10"), rules=RULES
        )
        == ()
    )


def test_a_gesture_does_not_reframe_anything() -> None:
    """Somebody leaning across to reach something is outside the dead zone for
    half a second. Reframing for it is the swimming crop this whole module is
    built to avoid."""
    scan = run("0.30", frm="0", to="5") + samples(("5.0", "0.75")) + run("0.30", frm="5.5", to="10")

    path = plan_path(scan, start_s=Decimal("0"), end_s=Decimal("10"), rules=RULES)

    assert len(path) == 1, f"the crop moved for a single frame: {path}"


def test_drift_inside_the_dead_zone_is_not_drift() -> None:
    """Small wander is how a person stands. The crop is already showing them."""
    scan = samples(*[(str(Decimal(t) / 2), "0.30" if t % 2 else "0.36") for t in range(20)])

    path = plan_path(scan, start_s=Decimal("0"), end_s=Decimal("10"), rules=RULES)

    assert len(path) == 1


def test_footage_the_measurement_does_not_understand_gets_no_path() -> None:
    """A busy background behind a still speaker: every frame has an answer and
    none of them means anything. ``share`` collapses, coverage fails, and the
    crop stays where every CROS crop has always been."""
    scan = run("0.20", frm="0", to="10", share="0.02")

    assert plan_path(scan, start_s=Decimal("0"), end_s=Decimal("10"), rules=RULES) == ()


def test_a_scan_of_mostly_undecided_frames_gets_no_path() -> None:
    decided = run("0.20", frm="0", to="3")
    undecided = run("0.20", frm="3", to="10", share="0.01")

    assert (
        plan_path(decided + undecided, start_s=Decimal("0"), end_s=Decimal("10"), rules=RULES) == ()
    )


def test_a_scan_with_nothing_in_it_gets_no_path() -> None:
    assert plan_path([], start_s=Decimal("0"), end_s=Decimal("10"), rules=RULES) == ()


# =============================================================================
# Whether there is a crop to place at all
# =============================================================================


def _template(**kwargs: object) -> TemplateSpec:
    defaults: dict[str, object] = {
        "content_type": ContentType.CREATIVE_CLIP,
        "width": 1080,
        "height": 1920,
    }
    defaults.update(kwargs)
    return TemplateSpec(**defaults)  # type: ignore[arg-type]


LANDSCAPE = SourceMedia(
    storage_key="k", duration_s=Decimal("60"), media_type="video/mp4", width=1920, height=1080
)


def test_a_pad_crops_nothing_so_nothing_is_scanned() -> None:
    assert crop_window_ratio(_template(fit=FitMode.PAD), LANDSCAPE) is None


def test_a_crop_of_sixteen_nine_into_nine_sixteen_keeps_a_third() -> None:
    ratio = crop_window_ratio(_template(fit=FitMode.CROP), LANDSCAPE)

    assert ratio is not None
    assert round(ratio, 3) == Decimal("0.316")


def test_a_zoomed_fill_is_scanned_and_an_unzoomed_one_is_not() -> None:
    """The case that matters most in practice: a fill at 1.8 throws away 44% of
    the width and has always thrown away the same 44%."""
    zoomed = _template(fit=FitMode.BLUR, fill_zoom=Decimal("1.8"))
    flat = _template(fit=FitMode.BLUR)

    assert round(crop_window_ratio(zoomed, LANDSCAPE) or Decimal(0), 3) == Decimal("0.556")
    assert crop_window_ratio(flat, LANDSCAPE) is None


def test_a_portrait_source_into_a_portrait_frame_loses_height_not_width() -> None:
    portrait = SourceMedia(
        storage_key="k", duration_s=Decimal("60"), media_type="video/mp4", width=1080, height=1920
    )

    assert crop_window_ratio(_template(fit=FitMode.CROP), portrait) is None


def test_unmeasured_geometry_is_not_guessed_at() -> None:
    """A scan against the wrong window ratio finds the busiest region of a size
    the crop will not have."""
    unmeasured = SourceMedia(storage_key="k", duration_s=Decimal("60"), media_type="video/mp4")

    assert crop_window_ratio(_template(fit=FitMode.CROP), unmeasured) is None


# =============================================================================
# What FFmpeg is told
# =============================================================================


def test_a_centred_crop_is_expressed_by_saying_nothing() -> None:
    assert _crop_placement(()) == ""


def test_the_expression_holds_before_the_first_point_and_after_the_last() -> None:
    """A crop does not extrapolate. Outside the path it holds the end value,
    which is what keeps a path defined over part of a cut from sliding the crop
    off the picture in the part it does not cover."""
    from cros.core.render import FramePoint

    expression = _path_expression(
        (
            FramePoint(at_s=Decimal("1"), centre_x=Decimal("0.2")),
            FramePoint(at_s=Decimal("3"), centre_x=Decimal("0.8")),
        )
    )

    assert expression.startswith("if(lt(t,1),0.2,")
    assert expression.endswith("0.8))")


def test_the_placement_clamps_the_window_inside_the_picture() -> None:
    """The planner may ask for a crop centred at 0.95. What it gets is the
    rightmost crop that exists, rather than a filter error or a black edge."""
    from cros.core.render import FramePoint

    placement = _crop_placement((FramePoint(at_s=Decimal("0"), centre_x=Decimal("0.95")),))

    assert "clip(" in placement
    assert "0,in_w-out_w" in placement
