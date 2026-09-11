"""Every kind of footage, through the one standard template (SPEC 24).

**This file exists because fixing one scenario kept breaking another.** The
composition rules were each added against a clip that was wrong at the time, and
nothing held them all at once - so the moving crop was defaulted on and ruined
produced footage, the caption sat where a stacked frame puts a face, and an
already-vertical source was blown up and cropped by a fill that had nothing to
fill.

So the scenarios are a table, they are checked together, and the template they
run through is the one in `templates/vertical.json` rather than settings written
here. A change that improves one row and breaks another fails this file.

What is asserted is the **plan**, not the pixels: which composition each kind of
footage gets, and whether the clip carries our words or the footage's. Pixels
need FFmpeg and a real file; the decision does not, and the decision is what
kept regressing.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from cros.cli.clips import _without_comments
from cros.core.policies import RenderPolicy, load_render_policy
from cros.core.render import (
    AssemblyPiece,
    FitMode,
    SourceMedia,
    Span,
    TemplateSpec,
    plan_assembly,
)
from cros.core.render.layout import TileBand

pytestmark = pytest.mark.unit

NOW = datetime(2026, 9, 5, 12, 0, tzinfo=UTC)
#: A two-shot as the detector reports one: the live band and the seam between
#: the tiles. The numbers are the ones measured on the operator's own recording.
TWO_SHOT = TileBand(top=Decimal("0.22"), bottom=Decimal("0.72"), seam=Decimal("0.53"))


@pytest.fixture(scope="module")
def standard() -> TemplateSpec:
    """The template in the repository, not one written for the test.

    The point of a standard is that it is the same document everywhere, so a
    test that rebuilt it from its own settings would be testing a copy and
    passing while the real one drifted.
    """
    document = json.loads(
        (Path(__file__).parents[2] / "templates" / "vertical.json").read_text(encoding="utf-8")
    )
    return TemplateSpec(**_without_comments(document))


@pytest.fixture(scope="module")
def policy() -> RenderPolicy:
    return load_render_policy()


def source(width: int, height: int, *, subtitled: bool = False) -> SourceMedia:
    return SourceMedia(
        storage_key="assets/a/source.mp4",
        duration_s=Decimal("120"),
        media_type="video/mp4",
        width=width,
        height=height,
        has_audio=True,
        carries_subtitles=subtitled,
    )


def plan(
    template: TemplateSpec,
    policy: RenderPolicy,
    media: SourceMedia,
    *,
    bands: tuple[TileBand | None, ...] = (None, None),
):
    piece = AssemblyPiece(
        source=media,
        spans=(
            Span(start_s=Decimal("0"), end_s=Decimal("6")),
            Span(start_s=Decimal("10"), end_s=Decimal("16")),
        ),
        tile_bands=bands,
    )
    result = plan_assembly(
        pieces=[piece, piece],
        template=template,
        template_name="vertical",
        template_version=1,
        constraints=None,
        policy=policy,
        now=NOW,
    )
    assert result.plan is not None, result.explain()
    return result


def reframe(result):
    from cros.core.render import Reframe

    return next(op for op in result.plan.ops if isinstance(op, Reframe))


# =============================================================================
# The composition each kind of footage gets
# =============================================================================


def test_two_people_side_by_side_are_stacked(standard, policy) -> None:
    """The format the whole mode exists for: two faces, full frame, no bars."""
    result = plan(standard, policy, source(1920, 982), bands=(TWO_SHOT, TWO_SHOT))

    assert reframe(result).fit is FitMode.STACK
    assert all(cut.tiles == TWO_SHOT for cut in result.plan.cuts)


def test_a_cut_that_is_not_a_two_shot_falls_back_inside_a_stacked_clip(standard, policy) -> None:
    """One recording cuts between a video call and a full-frame graphic several
    times a minute, so a clip legitimately holds both. Stacking the halves of a
    graphic gives two unreadable columns - silently, because it renders and QC
    passes - so the band is per cut and the renderer fills the ones without."""
    result = plan(standard, policy, source(1920, 982), bands=(TWO_SHOT, None))

    assert reframe(result).fit is FitMode.STACK
    assert [cut.tiles is None for cut in result.plan.cuts] == [False, True, False, True]


def test_footage_with_nothing_to_stack_is_filled_and_says_so(standard, policy) -> None:
    """A single camera, a screen share, a full-frame article. The fill keeps all
    of it, which is right for anything carrying information."""
    result = plan(standard, policy, source(1920, 1080))

    assert reframe(result).fit is FitMode.BLUR
    assert "no_two_shot_to_stack" in {factor.code for factor in result.factors}


def test_a_source_already_this_tall_is_left_alone(standard, policy) -> None:
    """**The one that was silently wrong.** An already-vertical source went
    through the fill, which draws it wider than the frame and takes the sides
    off - it came out blown up with the top of a head missing, and nothing in
    the plan said so. There is nothing to compose: it fits."""
    result = plan(standard, policy, source(1080, 1920))

    assert reframe(result).fit is FitMode.CROP
    assert "source_already_upright" in {factor.code for factor in result.factors}


def test_a_source_taller_than_the_output_is_also_left_alone(standard, policy) -> None:
    """A phone screenshot recording at 9:20. Taller than the frame, so it loses
    top and bottom rather than sides - which is what everybody does with one,
    and is still not a composition problem."""
    result = plan(standard, policy, source(1080, 2400))

    assert reframe(result).fit is FitMode.CROP


def test_a_square_source_is_filled_rather_than_cropped(standard, policy) -> None:
    """**The test is proportion against the output, and a square is wider than
    9:16, not taller.** Written the other way round first, which is the mistake
    worth leaving a test against: "upright" reads like a name for the shape and
    is really a comparison, so 1:1 is on the wide side of it and cropping would
    take the sides off a picture nothing had to lose."""
    result = plan(standard, policy, source(1080, 1080))

    assert reframe(result).fit is FitMode.BLUR


def test_geometry_nobody_measured_is_not_assumed_to_fit(standard, policy) -> None:
    """An unprobed file treated as upright would be scaled to fill a frame it
    does not fit, and the difference would be black bars nobody planned."""
    unmeasured = SourceMedia(
        storage_key="assets/a/source.mp4",
        duration_s=Decimal("120"),
        media_type="video/mp4",
    )

    assert reframe(plan(standard, policy, unmeasured)).fit is FitMode.BLUR


# =============================================================================
# Whose words end up on the clip
# =============================================================================


def test_footage_that_already_carries_its_words_does_not_get_ours(standard, policy) -> None:
    """Two sets of words on one frame, and the second disagrees with the first -
    it comes from a transcript of the same speech rather than from the same
    person. Recorded on the asset by a human, because burned subtitles are
    pixels and no probe can see them."""
    result = plan(standard, policy, source(1920, 982, subtitled=True))

    assert not result.plan.has("burn_captions")
    assert "source_carries_subtitles" in {factor.code for factor in result.factors}


def test_a_montage_mixing_subtitled_and_clean_footage_keeps_captions(standard, policy) -> None:
    """Or the clean half plays silent. The cue builder leaves the subtitled
    pieces out, so the words appear exactly where they are missing."""
    clean = AssemblyPiece.whole(source(1920, 982), Span(start_s=Decimal("0"), end_s=Decimal("8")))
    subtitled = AssemblyPiece.whole(
        source(1920, 982, subtitled=True), Span(start_s=Decimal("20"), end_s=Decimal("28"))
    )
    result = plan_assembly(
        pieces=[subtitled, clean],
        template=standard,
        template_name="vertical",
        template_version=1,
        constraints=None,
        policy=policy,
        now=NOW,
    )

    assert result.plan is not None
    assert result.plan.has("burn_captions")


def test_the_words_are_drawn_on_the_seam_of_a_stacked_frame(standard, policy) -> None:
    """The bottom of one picture is a chest; the bottom of two stacked is the
    lower speaker's face."""
    from cros.core.render import BurnCaptions, Position

    result = plan(standard, policy, source(1920, 982), bands=(TWO_SHOT, TWO_SHOT))
    captions = next(op for op in result.plan.ops if isinstance(op, BurnCaptions))

    assert captions.position is Position.CENTER
    assert "captions_moved_to_the_seam" in {factor.code for factor in result.factors}


def test_the_standard_template_asks_for_no_narrowing(standard, policy) -> None:
    """A standard that had to be corrected on every clip would not be one. The
    caption page it states is the page the policy allows, so no clip reports
    having been cut down to it."""
    result = plan(standard, policy, source(1920, 1080))

    assert "caption_page_narrowed_for_word_style" not in {factor.code for factor in result.factors}


def test_the_moving_crop_is_on_in_the_standard_template(standard) -> None:
    """On, and what changed is the measurement behind it rather than the flag.

    It was off because the only scanner CROS had answered "where is the picture
    busiest", which on already-edited footage is a newspaper headline, a pot
    plant or a moving arm - and the clip rendered and QC passed with the subject
    out of frame. The scanner wired now finds faces, picks the one whose mouth
    is moving, and reports no opinion when it finds neither, which puts the crop
    back in the middle.

    Turning it on is only safe because of the other half, asserted in
    ``test_provider_wiring``: a machine with no weights gets *no* scanner rather
    than the old one, so this flag does nothing until a model is configured.
    """
    assert standard.follow_picture is True
