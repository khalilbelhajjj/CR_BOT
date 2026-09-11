"""Not publishing a word with its first letters missing (SPEC 24).

The defect this whole file is about shipped, and the operator read it off the
frame: a title that said ``MAXIMUM OVERALL LOSS`` came out as ``AXIMUM OVERALL
LOS``. Nothing in the pipeline was wrong. The fill drew the source 1.35x wide
into the frame, cropped the sides off, and the crop was exactly the size that
was planned.

Three things are specified here, and the order matters because it is the order
the guard tries them in.

1. **It usually does nothing**, and that is the most important test in the
   file. Almost every position of almost every crop misses the text entirely.
2. **It slides before it widens.** Moving the crop is invisible; widening it is
   a visible trade and should never be spent on a problem a slide would fix.
3. **It widens when nothing else fits**, which is the case that actually
   shipped - a full-width headline cannot be held by any position of a crop
   that keeps three quarters of the width.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from cros.core.domain.enums import ContentType
from cros.core.policies import RenderPolicy, load_render_policy
from cros.core.render import (
    FitMode,
    PlanResult,
    Reframe,
    SourceMedia,
    Span,
    TemplateSpec,
    plan_clip,
)
from cros.core.render.textguard import TextRun, guard

pytestmark = pytest.mark.unit

NOW = datetime(2026, 9, 11, 12, 0, tzinfo=UTC)

#: Three quarters of the width, which is what a 1.35x fill keeps and is the
#: crop that published the defect.
WINDOW = Decimal("0.74")


def run(left: str, right: str) -> TextRun:
    return TextRun(left=Decimal(left), right=Decimal(right))


# =============================================================================
# Doing nothing, which is the answer for almost every clip
# =============================================================================


def test_no_text_is_no_change() -> None:
    result = guard(Decimal("0.5"), (), window_ratio=WINDOW)

    assert result.centre_x == Decimal("0.5")
    assert result.zoom_cap is None
    assert result.verdict == "no_text"


def test_a_crop_that_keeps_everything_is_left_alone() -> None:
    """``window_ratio`` at 1 is a template that crops nothing sideways. There is
    no edge for a word to fall across, so there is nothing to guard."""
    result = guard(Decimal("0.5"), (run("0.1", "0.9"),), window_ratio=Decimal("1"))

    assert result.verdict == "no_text"
    assert result.zoom_cap is None


def test_text_inside_the_crop_is_text_the_viewer_reads() -> None:
    """A run the crop *contains* is the outcome wanted, not a defect. Only an
    edge landing inside a run cuts a word in half."""
    result = guard(Decimal("0.5"), (run("0.35", "0.65"),), window_ratio=WINDOW)

    assert result.verdict == "already_clear"
    assert result.centre_x == Decimal("0.5")


def test_text_the_crop_misses_entirely_is_not_a_defect() -> None:
    """A lower third in the far corner of a wide shot is text the viewer never
    sees. That is a loss and it is not a bisected word."""
    result = guard(Decimal("0.5"), (run("0.02", "0.10"),), window_ratio=Decimal("0.5"))

    assert result.verdict == "already_clear"


# =============================================================================
# Sliding, which is the cheap fix
# =============================================================================


def test_an_edge_inside_a_run_slides_the_crop_out_of_it() -> None:
    # The crop keeps the middle half: 0.25..0.75. The run straddles the right
    # edge, so the word at 0.75 is cut.
    result = guard(Decimal("0.5"), (run("0.70", "0.80"),), window_ratio=Decimal("0.5"))

    assert result.verdict == "slid"
    assert result.zoom_cap is None
    # Far enough that the edge clears the run, and no further.
    assert result.centre_x < Decimal("0.5")
    assert Decimal("0.5") - result.centre_x < Decimal("0.12")


def test_the_slide_goes_to_the_nearest_clear_position() -> None:
    """Searched outward in both directions at once, so a crop a hair from clear
    is never answered with a position across the frame. Here the two directions
    tie - the run sits under the left edge and is narrower than the margin
    either way - and a tie resolves to the smaller centre."""
    result = guard(Decimal("0.5"), (run("0.24", "0.26"),), window_ratio=Decimal("0.5"))

    assert result.verdict == "slid"
    assert abs(result.centre_x - Decimal("0.5")) <= Decimal("0.03")


def test_a_slide_never_hangs_the_crop_off_the_picture() -> None:
    result = guard(Decimal("0.5"), (run("0.20", "0.30"),), window_ratio=Decimal("0.9"))

    half = Decimal("0.45")
    assert half <= result.centre_x <= Decimal("1") - half


# =============================================================================
# Widening, which is the fix the shipped defect needed
# =============================================================================


def test_a_full_width_headline_widens_instead_of_sliding() -> None:
    """The shipped case. A run wider than the crop cannot be dodged by any
    position, so the answer is less crop rather than a better one."""
    result = guard(Decimal("0.5"), (run("0.05", "0.95"),), window_ratio=WINDOW)

    assert result.verdict == "widened"
    assert result.zoom_cap is not None
    # 1 / (0.90 + margin): enough width to hold the line, and no more.
    assert Decimal("1.05") <= result.zoom_cap <= Decimal("1.09")


def test_the_cap_is_never_below_one() -> None:
    """A zoom under 1 would draw the source smaller than the frame, which is not
    something this codebase can express."""
    result = guard(Decimal("0.5"), (run("0.0", "1.0"),), window_ratio=WINDOW)

    assert result.zoom_cap == Decimal("1")


def test_widening_centres_on_the_widest_run() -> None:
    result = guard(
        Decimal("0.2"),
        (run("0.05", "0.95"), run("0.40", "0.46")),
        window_ratio=WINDOW,
    )

    assert result.verdict == "widened"
    assert result.centre_x == Decimal("0.5")


# =============================================================================
# And the same rule reaching an actual plan
# =============================================================================


@pytest.fixture(scope="module")
def policy() -> RenderPolicy:
    return load_render_policy()


def _plan(policy: RenderPolicy, runs: tuple[TextRun, ...], **template: object) -> PlanResult:
    spec: dict[str, object] = {
        "content_type": ContentType.CREATIVE_CLIP,
        "width": 1080,
        "height": 1920,
        "fit": FitMode.BLUR,
        "fill_zoom": Decimal("1.35"),
    }
    spec.update(template)
    return plan_clip(
        span=Span(start_s=Decimal("10.000"), end_s=Decimal("40.000")),
        source=SourceMedia(
            storage_key="assets/1/source",
            media_type="video/mp4",
            duration_s=Decimal("120.000"),
            width=1920,
            height=1080,
            has_audio=True,
        ),
        template=TemplateSpec(**spec),  # type: ignore[arg-type]
        template_name="vertical-captions",
        template_version=3,
        constraints=None,
        policy=policy,
        now=NOW,
        text_runs=runs,
    )


def _reframe(result: PlanResult) -> Reframe:
    assert result.plan is not None
    return next(op for op in result.plan.ops if isinstance(op, Reframe))


def _codes(result: PlanResult) -> set[str]:
    return {factor.code for factor in result.factors}


def test_a_clip_with_no_text_renders_exactly_what_it_always_did(policy: RenderPolicy) -> None:
    """The byte-for-byte test. A scan that found nothing must leave the plan
    identical to the one this template produced before the guard existed."""
    before = _plan(policy, ())
    assert before.plan is not None
    assert _reframe(before).zoom == Decimal("1.35")
    assert before.plan.cuts[0].crop_path == ()
    assert "fill_capped_to_keep_text" not in _codes(before)
    assert "crop_slid_off_text" not in _codes(before)


def test_the_headline_that_shipped_lowers_the_fill(policy: RenderPolicy) -> None:
    result = _plan(policy, (run("0.05", "0.95"),))

    assert result.plan is not None
    zoom = _reframe(result).zoom
    assert zoom < Decimal("1.35")
    assert "fill_capped_to_keep_text" in _codes(result)
    # And the disclosure describes the fill that will actually be rendered.
    # Quoting the template's 1.35x after capping it would put a number in the
    # record that no frame of the output has - which is the defect this
    # planner's disclosures exist to prevent.
    fill = next(f for f in result.factors if f.code == "fill_leaves_blur")
    assert f"{zoom}x" in fill.detail


def test_a_crop_template_says_it_cannot_help(policy: RenderPolicy) -> None:
    """``CROP`` keeps what the two frame shapes leave it and ignores the fill
    zoom, so there is nothing to lower. Said rather than half-fixed: the remedy
    is a different template, and that is the operator's to choose."""
    result = _plan(policy, (run("0.05", "0.95"),), fit=FitMode.CROP, fill_zoom=Decimal("1"))

    assert result.plan is not None
    assert "text_wider_than_the_crop" in _codes(result)
    assert "fill_capped_to_keep_text" not in _codes(result)


def test_a_dodgeable_run_moves_the_crop_and_keeps_the_zoom(policy: RenderPolicy) -> None:
    """A narrow run under one edge is slid out of, and the fill is untouched -
    the visible trade is not spent on a problem the invisible one solved."""
    result = _plan(policy, (run("0.86", "0.92"),))

    assert result.plan is not None
    assert _reframe(result).zoom == Decimal("1.35")
    assert "crop_slid_off_text" in _codes(result)
    path = result.plan.cuts[0].crop_path
    assert len(path) == 1
    assert path[0].centre_x != Decimal("0.5")


def test_the_slide_happens_even_when_the_template_does_not_follow_the_picture(
    policy: RenderPolicy,
) -> None:
    """``follow_picture`` turns off *following the picture*, which is a framing
    behaviour a template may not want. Keeping a word whole is not that
    behaviour, and no template has ever asked for its words cut in half."""
    result = _plan(policy, (run("0.86", "0.92"),), follow_picture=False)

    assert result.plan is not None
    assert result.plan.cuts[0].crop_path != ()
