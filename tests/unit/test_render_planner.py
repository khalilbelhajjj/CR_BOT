"""The render planner, and the refusals that are the point of it (SPEC 24).

The planner is pure, so these tests are the specification: every rule about what
may be cut, reframed, burned in or refused is stated once here and once in the
code, and nothing in between opens a file.

The bias throughout is the one M2 established. Where the brief demands something
CROS can supply, it is supplied and disclosed; where the brief demands something
CROS cannot supply, there is no clip and there is a reason. What must never
happen is the third thing: a clip that quietly satisfies a rule nobody stated.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest

from cros.core.domain.enums import ContentType
from cros.core.domain.rules_spec import ContentConstraints, ModificationPolicy
from cros.core.policies import RenderPolicy, load_render_policy
from cros.core.render import (
    AssemblyPiece,
    FitMode,
    PlanImpact,
    PlanResult,
    Reframe,
    SourceMedia,
    Span,
    TemplateSpec,
    plan_assembly,
    plan_clip,
)

pytestmark = pytest.mark.unit

NOW = datetime(2026, 8, 17, 12, 0, tzinfo=UTC)


@pytest.fixture(scope="module")
def policy() -> RenderPolicy:
    return load_render_policy()


def _span(start: str = "10.000", end: str = "40.000") -> Span:
    return Span(start_s=Decimal(start), end_s=Decimal(end))


def _source(duration: str = "120.000", **kwargs: object) -> SourceMedia:
    defaults: dict[str, object] = {
        "storage_key": "assets/1/source",
        "media_type": "video/mp4",
        "width": 1920,
        "height": 1080,
        "has_audio": True,
    }
    defaults.update(kwargs)
    return SourceMedia(duration_s=Decimal(duration), **defaults)  # type: ignore[arg-type]


def _template(**kwargs: object) -> TemplateSpec:
    defaults: dict[str, object] = {
        "content_type": ContentType.CREATIVE_CLIP,
        "width": 1080,
        "height": 1920,
    }
    defaults.update(kwargs)
    return TemplateSpec(**defaults)  # type: ignore[arg-type]


#: ``span=None`` is a meaningful argument - it is what TYPE D passes - so the
#: helper needs a separate "not supplied" to default from.
_UNSET: Any = object()


def _plan(
    policy: RenderPolicy,
    *,
    span: Span | None = _UNSET,
    source: SourceMedia | None = None,
    template: TemplateSpec | None = None,
    constraints: ContentConstraints | None = None,
    hook_card: str | None = None,
    has_speech: bool = True,
) -> PlanResult:
    return plan_clip(
        span=_span() if span is _UNSET else span,
        source=source or _source(),
        template=template or _template(),
        template_name="vertical-captions",
        template_version=3,
        constraints=constraints,
        policy=policy,
        now=NOW,
        hook_card=hook_card,
        has_speech=has_speech,
    )


def _codes(result: PlanResult, impact: PlanImpact) -> set[str]:
    return {factor.code for factor in result.factors_with(impact)}


# =============================================================================
# The ordinary case
# =============================================================================


def test_a_moment_becomes_a_trim_and_a_reframe(policy: RenderPolicy) -> None:
    result = _plan(policy)

    assert result.plan is not None
    plan = result.plan
    assert (plan.start_s, plan.end_s) == (Decimal("10.000"), Decimal("40.000"))
    assert plan.duration_s == Decimal("30.000")
    assert (plan.width, plan.height) == (1080, 1920)
    assert plan.aspect_ratio == "9:16"
    assert [op.kind for op in plan.ops] == ["trim", "reframe", "normalise_audio"]


def test_the_cut_points_stay_exact(policy: RenderPolicy) -> None:
    """The moment's Decimals reach the FFmpeg seek unrounded. A cut point that
    differs in the last bit between the record and the render is a cut point
    nobody can reproduce."""
    result = _plan(policy, span=_span("10.001", "27.999"))

    assert result.plan is not None
    assert result.plan.start_s == Decimal("10.001")
    assert result.plan.duration_s == Decimal("17.998")


def test_operations_are_ordered_so_later_ones_see_the_earlier_ones(
    policy: RenderPolicy,
) -> None:
    """Order is part of the plan. A watermark scaled against the output frame
    has to be composited after the reframe, and the audio filter has to see the
    trimmed audio rather than the whole file's."""
    template = _template(
        captions={"enabled": True},
        overlays=({"text": "#ad"},),
        watermark={"storage_key": "brand/mark.png"},
    )

    result = _plan(policy, template=template)

    assert result.plan is not None
    assert [op.kind for op in result.plan.ops] == [
        "trim",
        "reframe",
        "burn_captions",
        "draw_text",
        "overlay",
        "normalise_audio",
    ]


def test_the_plan_records_the_renderer_it_was_written_for(policy: RenderPolicy) -> None:
    """A plan is not portable across renderer versions: the operations mean
    whatever that renderer does with them."""
    result = _plan(policy)

    assert result.plan is not None
    assert result.plan.renderer_version == policy.renderer_version
    assert result.policy_version == policy.version_tag


def test_the_payload_carries_no_floats(policy: RenderPolicy) -> None:
    """Same rule as the detection and scoring payloads: a decision record may
    not contain a number that cannot be reproduced from its inputs."""
    payload = _plan(policy).payload()

    def _walk(value: object) -> None:
        assert not isinstance(value, float), f"a float reached the payload: {value!r}"
        if isinstance(value, dict):
            for item in value.values():
                _walk(item)
        elif isinstance(value, list):
            for item in value:
                _walk(item)

    _walk(payload)


# =============================================================================
# Production types
# =============================================================================


#: A, B and C. What separates them is what a clip may contain and what rights
#: it needs - questions the legal gate and the price table answer - not how the
#: file is produced. All three are "cut this span and apply the template".
_CUT_TYPES = [
    ContentType.DIRECT_CLIP,
    ContentType.CREATIVE_CLIP,
    ContentType.CAMPAIGN_SPECIFIC,
]


@pytest.mark.parametrize("content_type", _CUT_TYPES, ids=lambda t: t.value)
def test_every_cut_type_plans(policy: RenderPolicy, content_type: ContentType) -> None:
    """M4 claims content types A-D, so each of them is asked for by name.

    C_CAMPAIGN_SPECIFIC had no test of its own until this one: it takes the
    same path as A and B, so it was covered in substance and unnamed in fact,
    which is not the same as being supported.
    """
    result = _plan(policy, template=_template(content_type=content_type))

    assert not result.refused
    assert result.plan is not None
    assert result.plan.duration_s == Decimal("30.000")


def test_the_three_cut_types_plan_identically(policy: RenderPolicy) -> None:
    """The invariant behind the parametrize above, stated once.

    The planner branches on D and on E and on nothing else. Pinning that here
    means a future type-specific branch has to break a test that says why it
    should not exist - the distinction between A, B and C is about rights and
    price, and a renderer that quietly treated them differently would make a
    published clip's provenance depend on a field nobody thought was load-
    bearing.
    """
    plans = [
        _plan(policy, template=_template(content_type=content_type)).plan
        for content_type in _CUT_TYPES
    ]

    assert all(plan is not None for plan in plans)
    first, *rest = plans
    assert first is not None
    for other in rest:
        assert other is not None
        assert other.ops == first.ops
        assert (other.start_s, other.duration_s) == (first.start_s, first.duration_s)
        assert (other.width, other.height) == (first.width, first.height)


def test_type_e_is_refused_because_it_is_generated_not_cut(policy: RenderPolicy) -> None:
    result = _plan(policy, template=_template(content_type=ContentType.AI_UGC))

    assert result.refused
    assert _codes(result, PlanImpact.REFUSAL) == {"type_e_is_not_a_cut"}


def test_a_cut_type_without_a_moment_is_refused(policy: RenderPolicy) -> None:
    result = _plan(policy, span=None)

    assert result.refused
    assert _codes(result, PlanImpact.REFUSAL) == {"no_moment"}


def test_type_d_posts_the_whole_file_and_touches_nothing(policy: RenderPolicy) -> None:
    """No reframe either. D_NO_MODIFICATION means the bytes that were ingested,
    and a plan that resized them would be a modification with a reassuring name."""
    template = _template(content_type=ContentType.NO_MODIFICATION, normalise_audio=False)

    result = _plan(policy, span=None, source=_source("42.000"), template=template)

    assert result.plan is not None
    assert [op.kind for op in result.plan.ops] == ["trim"]
    assert (result.plan.start_s, result.plan.end_s) == (Decimal("0"), Decimal("42.000"))


def test_type_d_is_refused_when_the_file_is_longer_than_the_brief_allows(
    policy: RenderPolicy,
) -> None:
    """It cannot be trimmed to fit: trimming is the one thing this type may not
    do. The refusal says the campaign needs a different type or a shorter file."""
    template = _template(content_type=ContentType.NO_MODIFICATION, normalise_audio=False)

    result = _plan(
        policy,
        span=None,
        source=_source("90.000"),
        template=template,
        constraints=ContentConstraints(max_duration_s=60),
    )

    assert result.refused
    assert _codes(result, PlanImpact.REFUSAL) == {"whole_file_too_long"}


def test_a_type_d_template_that_would_modify_anything_is_not_a_template_at_all() -> None:
    """Rejected by the spec rather than the planner: there is no source material
    that would make a captioning D_NO_MODIFICATION template correct."""
    with pytest.raises(ValueError, match="may not modify"):
        TemplateSpec(
            content_type=ContentType.NO_MODIFICATION,
            width=1080,
            height=1920,
            captions={"enabled": True},
        )


def test_a_brief_that_forbids_editing_refuses_every_editing_type(policy: RenderPolicy) -> None:
    result = _plan(
        policy,
        constraints=ContentConstraints(modification_policy=ModificationPolicy.NO_MODIFICATION),
    )

    assert result.refused
    assert _codes(result, PlanImpact.REFUSAL) == {"brief_forbids_modification"}


def test_an_unstated_modification_policy_is_disclosed_not_assumed(policy: RenderPolicy) -> None:
    """Absence of a stated policy is not permission to edit. The risk gate says
    so at the campaign; this says so where the editing happens."""
    result = _plan(policy, constraints=ContentConstraints())

    assert result.plan is not None
    assert "modification_policy_unknown" in _codes(result, PlanImpact.DISCLOSURE)


# =============================================================================
# The span against the file
# =============================================================================


def test_a_moment_running_past_the_end_of_the_file_is_cut_to_the_file(
    policy: RenderPolicy,
) -> None:
    """The decoder reports the container's duration and the segmenter reports
    where speech stopped; rounding lives between them."""
    result = _plan(policy, span=_span("10.000", "65.000"), source=_source("60.000"))

    assert result.plan is not None
    assert result.plan.end_s == Decimal("60.000")
    assert "span_truncated_to_source" in _codes(result, PlanImpact.ADJUSTMENT)


def test_a_moment_starting_after_the_file_ends_is_refused(policy: RenderPolicy) -> None:
    """The transcript and the media do not belong to each other, and cutting
    something out of the part that exists would be inventing an answer."""
    result = _plan(policy, span=_span("70.000", "95.000"), source=_source("60.000"))

    assert result.refused
    assert _codes(result, PlanImpact.REFUSAL) == {"span_outside_source"}


# =============================================================================
# Duration
# =============================================================================


def test_the_tail_is_trimmed_to_the_briefs_ceiling_and_the_start_is_left_alone(
    policy: RenderPolicy,
) -> None:
    """The start was chosen to fall on a pause or a sentence boundary. That is
    the edge a viewer hears, so the ceiling takes the other end."""
    result = _plan(
        policy,
        span=_span("10.000", "70.000"),
        constraints=ContentConstraints(max_duration_s=45),
    )

    assert result.plan is not None
    assert result.plan.start_s == Decimal("10.000")
    assert result.plan.duration_s == Decimal("45")
    assert "trimmed_to_ceiling" in _codes(result, PlanImpact.ADJUSTMENT)


def test_the_template_may_tighten_the_ceiling_further(policy: RenderPolicy) -> None:
    result = _plan(
        policy,
        span=_span("0.000", "60.000"),
        template=_template(max_duration_s=20),
        constraints=ContentConstraints(max_duration_s=45),
    )

    assert result.plan is not None
    assert result.plan.duration_s == Decimal("20")


def test_a_clip_below_the_floor_is_refused_and_the_floor_is_attributed(
    policy: RenderPolicy,
) -> None:
    """ "Below the 15s floor" is a fact. "Below the 15s floor the brief set" is
    something a human can go and change."""
    result = _plan(
        policy,
        span=_span("10.000", "18.000"),
        constraints=ContentConstraints(min_duration_s=15),
    )

    assert result.refused
    refusal = result.refusals[0]
    assert refusal.code == "too_short_after_bounds"
    assert "the brief" in refusal.detail


def test_the_policy_floor_applies_when_the_brief_states_none(policy: RenderPolicy) -> None:
    result = _plan(policy, span=_span("10.000", "12.000"))

    assert result.refused
    assert "render policy" in result.refusals[0].detail


# =============================================================================
# The frame
# =============================================================================


def test_an_aspect_ratio_the_brief_did_not_allow_is_refused(policy: RenderPolicy) -> None:
    """Reframing to a ratio the brief did not ask for is a decision for a human,
    not a fallback."""
    result = _plan(
        policy,
        template=_template(width=1920, height=1080),
        constraints=ContentConstraints(allowed_aspect_ratios=("9:16",)),
    )

    assert result.refused
    assert _codes(result, PlanImpact.REFUSAL) == {"aspect_ratio_not_allowed"}


def test_the_allowed_ratio_is_matched_in_the_form_a_brief_states_it(
    policy: RenderPolicy,
) -> None:
    result = _plan(
        policy,
        template=_template(width=1080, height=1920),
        constraints=ContentConstraints(allowed_aspect_ratios=("9:16", "1:1")),
    )

    assert result.plan is not None


def test_a_frame_outside_the_policy_bounds_is_refused(policy: RenderPolicy) -> None:
    tight = policy.model_copy(
        update={"output": policy.output.model_copy(update={"max_height": 1280})}
    )

    result = _plan(tight)

    assert result.refused
    assert _codes(result, PlanImpact.REFUSAL) == {"frame_outside_policy"}


def test_an_fps_outside_the_policy_bounds_is_refused(policy: RenderPolicy) -> None:
    result = _plan(policy, template=_template(fps=120))

    assert result.refused
    assert _codes(result, PlanImpact.REFUSAL) == {"fps_outside_policy"}


def test_odd_dimensions_are_refused_by_the_template_itself() -> None:
    """H.264 with 4:2:0 chroma cannot encode them, and FFmpeg would say so late,
    in a subprocess, in a message about a filter chain."""
    with pytest.raises(ValueError, match="even"):
        TemplateSpec(content_type=ContentType.DIRECT_CLIP, width=1081, height=1920)


def test_a_crop_says_how_much_of_the_frame_it_discards(policy: RenderPolicy) -> None:
    """16:9 into 9:16 is normal, and it is still where a second speaker ends up
    outside the frame."""
    result = _plan(policy, template=_template(fit=FitMode.CROP))

    assert result.plan is not None
    disclosure = next(factor for factor in result.factors if factor.code == "crop_discards_frame")
    assert "68%" in disclosure.label


def test_a_pad_discards_nothing_and_says_nothing(policy: RenderPolicy) -> None:
    result = _plan(policy, template=_template(fit=FitMode.PAD))

    assert "crop_discards_frame" not in _codes(result, PlanImpact.DISCLOSURE)


def test_an_unmeasured_source_frame_is_disclosed_rather_than_assumed(
    policy: RenderPolicy,
) -> None:
    result = _plan(policy, source=_source(width=None, height=None))

    assert result.plan is not None
    codes = _codes(result, PlanImpact.DISCLOSURE)
    assert "source_frame_unknown" in codes
    assert "crop_discards_frame" not in codes, "nothing may be computed from an unknown frame"


# =============================================================================
# Captions
# =============================================================================


@pytest.mark.parametrize(
    ("captions", "code"),
    [
        ({"enabled": True, "font_size_ratio": "0.005"}, "caption_font_outside_policy"),
        ({"enabled": True, "font_size_ratio": "0.500"}, "caption_font_outside_policy"),
        ({"enabled": True, "max_chars_per_line": 70}, "caption_line_too_long"),
        ({"enabled": True, "max_lines": 4}, "caption_too_many_lines"),
    ],
)
def test_captions_outside_the_policy_bounds_are_refused(
    policy: RenderPolicy, captions: dict[str, object], code: str
) -> None:
    """Below the band nobody reads it on a phone; above it, it covers the
    speaker. Either way it is a modification with no benefit."""
    result = _plan(policy, template=_template(captions=captions))

    assert result.refused
    assert code in _codes(result, PlanImpact.REFUSAL)


def test_captions_inside_the_bounds_are_planned(policy: RenderPolicy) -> None:
    result = _plan(policy, template=_template(captions={"enabled": True}))

    assert result.plan is not None
    assert result.plan.has("burn_captions")


# =============================================================================
# What the brief demands of the finished video
# =============================================================================


def test_a_required_watermark_the_template_cannot_produce_is_refused(
    policy: RenderPolicy,
) -> None:
    """Publishing without it breaches the brief; inventing one CROS was never
    given is not something a planner may do."""
    result = _plan(policy, constraints=ContentConstraints(watermark_required=True))

    assert result.refused
    assert _codes(result, PlanImpact.REFUSAL) == {"watermark_required_and_absent"}


def test_a_required_watermark_the_template_carries_is_planned(policy: RenderPolicy) -> None:
    result = _plan(
        policy,
        template=_template(watermark={"storage_key": "brand/mark.png"}),
        constraints=ContentConstraints(watermark_required=True),
    )

    assert result.plan is not None
    assert result.plan.has("overlay")


def test_a_required_disclosure_not_burned_in_is_carried_to_publication(
    policy: RenderPolicy,
) -> None:
    """Not a refusal: the disclosure can legitimately live in the post text.
    What it must not do is go unrecorded, because nothing here verifies M6."""
    result = _plan(
        policy,
        constraints=ContentConstraints(required_disclosure="Paid partnership"),
    )

    assert result.plan is not None
    assert "disclosure_not_burned_in" in _codes(result, PlanImpact.DISCLOSURE)


# =============================================================================
# Audio
# =============================================================================


def test_a_source_with_no_audio_drops_the_normalisation_and_says_so(
    policy: RenderPolicy,
) -> None:
    result = _plan(policy, source=_source(has_audio=False))

    assert result.plan is not None
    assert not result.plan.has("normalise_audio")
    assert "no_audio_to_normalise" in _codes(result, PlanImpact.ADJUSTMENT)


def test_an_unknown_audio_track_is_planned_for_rather_than_skipped(
    policy: RenderPolicy,
) -> None:
    """``None`` means nobody has probed the file. Skipping normalisation on that
    basis would be treating an unknown as a no."""
    result = _plan(policy, source=_source(has_audio=None))

    assert result.plan is not None
    assert result.plan.has("normalise_audio")


def test_a_template_that_does_not_normalise_leaves_the_audio_alone(
    policy: RenderPolicy,
) -> None:
    result = _plan(policy, template=_template(normalise_audio=False))

    assert result.plan is not None
    assert not result.plan.has("normalise_audio")


# =============================================================================
# Explanations
# =============================================================================


def test_a_refusal_explains_itself_in_one_line(policy: RenderPolicy) -> None:
    result = _plan(policy, template=_template(content_type=ContentType.AI_UGC))

    assert result.explain().startswith("No clip planned:")


def test_an_adjusted_plan_says_what_was_adjusted(policy: RenderPolicy) -> None:
    result = _plan(
        policy,
        span=_span("10.000", "70.000"),
        constraints=ContentConstraints(max_duration_s=45),
    )

    assert "adjusted:" in result.explain()


def test_an_unadjusted_plan_does_not_pad_its_explanation(policy: RenderPolicy) -> None:
    result = _plan(policy)

    assert "adjusted:" not in result.explain()


# =============================================================================
# An edit may carry the words it says
# =============================================================================


def _assembly(
    policy: RenderPolicy,
    template: TemplateSpec | None = None,
    *,
    hook_card: str | None = None,
    has_speech: bool = True,
) -> PlanResult:
    return plan_assembly(
        pieces=[
            AssemblyPiece.whole(_source(), Span(start_s=Decimal("0"), end_s=Decimal("8"))),
            AssemblyPiece.whole(_source(), Span(start_s=Decimal("40"), end_s=Decimal("50"))),
        ],
        template=template or _template(),
        template_name="an-edit",
        template_version=1,
        constraints=None,
        policy=policy,
        now=NOW,
        hook_card=hook_card,
        has_speech=has_speech,
    )


def test_an_edit_with_captions_is_planned_rather_than_refused(policy: RenderPolicy) -> None:
    """It was refused until 2026-08-27, on true reasoning about the clock and a
    wrong conclusion: it left a montage with no words, on platforms that play
    with the sound off."""
    result = _assembly(policy, _template(captions={"enabled": True}))

    assert not result.refused
    assert result.plan is not None
    assert result.plan.has("burn_captions")
    assert result.plan.has("assemble")


def test_an_edit_without_captions_still_plans_without_them(policy: RenderPolicy) -> None:
    result = _assembly(policy)

    assert result.plan is not None
    assert not result.plan.has("burn_captions")


# =============================================================================
# How much of a phone screen the picture actually gets
# =============================================================================


def test_a_blurred_fill_says_how_little_of_the_frame_the_picture_is(
    policy: RenderPolicy,
) -> None:
    """Invisible to QC - the frame is exactly the size that was planned - and
    the first thing the operator said about the output."""
    result = _plan(policy, template=_template(fit=FitMode.BLUR))

    assert not result.refused
    (factor,) = [f for f in result.factors if f.code == "fill_leaves_blur"]
    # 1920x1080 drawn edge to edge in 1080x1920 is 607 pixels of 1920.
    assert "32%" in factor.label
    assert "100% of the source width" in factor.detail


def test_zooming_a_fill_trades_source_width_for_screen(policy: RenderPolicy) -> None:
    result = _plan(policy, template=_template(fit=FitMode.BLUR, fill_zoom=Decimal("1.8")))

    assert result.plan is not None
    (factor,) = [f for f in result.factors if f.code == "fill_leaves_blur"]
    assert "57%" in factor.label
    assert "56% of the source width" in factor.detail


def test_the_label_names_the_width_that_is_cut_off(policy: RenderPolicy) -> None:
    """The half that can break a clip has to be legible at a glance.

    A fill keeping 74% of the width cut the left edge off a slide - the title
    read "AXIMUM OVERALL LOSS" - while the label said only that the picture
    filled 43% of the frame, which sounds like a framing choice rather than a
    word missing. The card shows labels; the detail is read by somebody who has
    already decided to look.
    """
    result = _plan(policy, template=_template(fit=FitMode.BLUR, fill_zoom=Decimal("1.8")))

    assert result.plan is not None
    (factor,) = [f for f in result.factors if f.code == "fill_leaves_blur"]
    assert "44% of its width is cut off" in factor.label


def test_an_unzoomed_fill_says_the_rest_is_blur_and_claims_no_loss(
    policy: RenderPolicy,
) -> None:
    """At zoom 1 nothing is discarded, and saying "0% is cut off" would read as
    a warning about a trade that was not made."""
    result = _plan(policy, template=_template(fit=FitMode.BLUR))

    assert result.plan is not None
    (factor,) = [f for f in result.factors if f.code == "fill_leaves_blur"]
    assert "cut off" not in factor.label
    assert "blurred copy" in factor.label


def test_the_zoom_reaches_the_plan(policy: RenderPolicy) -> None:
    result = _plan(policy, template=_template(fit=FitMode.BLUR, fill_zoom=Decimal("1.8")))

    assert result.plan is not None
    (reframe,) = [op for op in result.plan.ops if isinstance(op, Reframe)]
    assert reframe.zoom == Decimal("1.8")


def test_a_zoom_without_a_fill_is_refused_where_it_is_written() -> None:
    """CROP already fills the frame and PAD exists to lose nothing; a zoom on
    either is a template asking for something the renderer will not do."""
    with pytest.raises(ValueError, match="only meaningful with fit=BLUR"):
        _template(fit=FitMode.CROP, fill_zoom=Decimal("1.8"))


# =============================================================================
# Footage that already has its words in the picture
# =============================================================================


def test_captions_are_left_off_footage_that_already_carries_them(
    policy: RenderPolicy,
) -> None:
    """Two sets of words on one frame, and the second disagrees with the first:
    it comes from a transcript of the same speech, not from the same person."""
    result = _plan(
        policy,
        source=_source(carries_subtitles=True),
        template=_template(captions={"enabled": True}),
    )

    assert result.plan is not None
    assert not result.plan.has("burn_captions")
    assert "source_carries_subtitles" in _codes(result, PlanImpact.DISCLOSURE)


def test_the_rest_of_the_template_still_applies(policy: RenderPolicy) -> None:
    """Left off, not refused: the template is right about every other file."""
    result = _plan(
        policy,
        source=_source(carries_subtitles=True),
        template=_template(captions={"enabled": True}),
    )

    assert result.plan is not None
    assert result.plan.has("reframe")
    assert not result.refused


def test_captions_are_left_off_a_cut_with_no_speech_in_it(
    policy: RenderPolicy,
) -> None:
    """The twin of the subtitled case, and the one that used to reach FFmpeg.

    A moment is ranked on loudness and faces, so a cut landing between two
    sentences is something the detector chooses on purpose. With the caption
    operation in the plan and no cues to hand the renderer, the renderer refused
    a plan it was right to refuse - and the refusal arrived as an uncaught
    ProviderError that left the clip at MOMENT_DETECTED with nothing written on
    it. Reproduced on 2026-09-30 against a real asset whose transcript has a
    gap from 19.97s to 26.56s and a moment at 20.2-26.2s.
    """
    result = _plan(
        policy,
        template=_template(captions={"enabled": True}),
        has_speech=False,
    )

    assert result.plan is not None
    assert not result.plan.has("burn_captions")
    assert "no_speech_to_caption" in _codes(result, PlanImpact.DISCLOSURE)
    # Left off, not refused: a silent passage is a publishable clip.
    assert not result.refused
    assert result.plan.has("reframe")


def test_an_edit_with_nothing_said_over_it_is_captioned_no_differently(
    policy: RenderPolicy,
) -> None:
    """The assembly path takes the same argument, so the same gap cannot open
    on the format the operator actually cuts."""
    result = _assembly(policy, _template(captions={"enabled": True}), has_speech=False)

    assert result.plan is not None
    assert not result.plan.has("burn_captions")
    assert "no_speech_to_caption" in _codes(result, PlanImpact.DISCLOSURE)


def test_clean_footage_is_captioned_as_before(policy: RenderPolicy) -> None:
    result = _plan(policy, template=_template(captions={"enabled": True}))

    assert result.plan is not None
    assert result.plan.has("burn_captions")
    assert "source_carries_subtitles" not in _codes(result, PlanImpact.DISCLOSURE)


def test_an_edit_keeps_captions_unless_every_piece_carries_its_own(
    policy: RenderPolicy,
) -> None:
    """A montage mixing subtitled and clean footage still needs captions, or the
    clean half plays silent. The cue builder leaves the subtitled pieces out."""
    result = plan_assembly(
        pieces=[
            AssemblyPiece.whole(
                _source(carries_subtitles=True),
                Span(start_s=Decimal("0"), end_s=Decimal("8")),
            ),
            AssemblyPiece.whole(_source(), Span(start_s=Decimal("40"), end_s=Decimal("50"))),
        ],
        template=_template(captions={"enabled": True}),
        template_name="an-edit",
        template_version=1,
        constraints=None,
        policy=policy,
        now=NOW,
    )

    assert result.plan is not None
    assert result.plan.has("burn_captions")


def test_an_edit_of_wholly_subtitled_footage_leaves_captions_off(
    policy: RenderPolicy,
) -> None:
    result = plan_assembly(
        pieces=[
            AssemblyPiece.whole(
                _source(carries_subtitles=True),
                Span(start_s=Decimal("0"), end_s=Decimal("8")),
            ),
            AssemblyPiece.whole(
                _source(carries_subtitles=True),
                Span(start_s=Decimal("40"), end_s=Decimal("50")),
            ),
        ],
        template=_template(captions={"enabled": True}),
        template_name="an-edit",
        template_version=1,
        constraints=None,
        policy=policy,
        now=NOW,
    )

    assert result.plan is not None
    assert not result.plan.has("burn_captions")


# =============================================================================
# The opening card
#
# The brief asks for a hook in the first seconds and until now the only part of
# that CROS did was choose the footage. These are about the other part: the line
# a viewer with the sound off reads before deciding to stay.
# =============================================================================


def _hooked(**kwargs: object) -> TemplateSpec:
    """A template that burns a card, with captions kept out of its band."""
    spec: dict[str, object] = {"hook_card": {}, "captions": {"enabled": True}}
    spec.update(kwargs)
    return _template(**spec)


def test_a_hook_card_reaches_the_plan_with_its_words(policy: RenderPolicy) -> None:
    result = _plan(policy, template=_hooked(), hook_card="$9,650 in four days")

    assert result.plan is not None
    card = next(op for op in result.plan.ops if op.kind == "burn_hook_card")
    assert card.text == "$9,650 in four days"
    assert card.end_s > 0


def test_the_card_stays_up_as_long_as_its_words_take_to_read(
    policy: RenderPolicy,
) -> None:
    """Not a fixed duration. A card is given the time its own text needs at the
    policy's reading rate, so a five-character hook does not sit through three
    seconds of a clip that has already started."""
    short = _plan(policy, template=_hooked(), hook_card="Watch")
    longer = _plan(policy, template=_hooked(), hook_card="x" * 30)

    assert short.plan is not None and longer.plan is not None
    brief_card = next(op for op in short.plan.ops if op.kind == "burn_hook_card")
    long_card = next(op for op in longer.plan.ops if op.kind == "burn_hook_card")
    assert brief_card.end_s == policy.hook_card.min_seconds
    assert long_card.end_s > brief_card.end_s
    assert long_card.end_s <= policy.hook_card.max_seconds


def test_a_hook_nobody_could_read_in_the_window_is_refused(policy: RenderPolicy) -> None:
    """The one judgement call in the feature. Shortening somebody's sentence is
    a rewrite and leaving the card up longer makes it a title card, so neither
    is done quietly: no clip, and a reason that says to write a shorter hook."""
    too_long = "x" * (policy.hook_card.max_characters + 1)

    result = _plan(policy, template=_hooked(), hook_card=too_long)

    assert result.plan is None
    assert "hook_card_too_long" in _codes(result, PlanImpact.REFUSAL)


def test_the_longest_readable_hook_is_planned(policy: RenderPolicy) -> None:
    """The boundary is inclusive, and it is the one the policy computes from its
    own reading rate rather than a second number written down beside it."""
    result = _plan(policy, template=_hooked(), hook_card="x" * policy.hook_card.max_characters)

    assert result.plan is not None
    assert result.plan.has("burn_hook_card")


def test_a_template_that_asks_for_a_card_without_words_says_so(
    policy: RenderPolicy,
) -> None:
    """An adjustment, not a refusal: the words are the clip's and a clip planned
    from a detected moment has never had them. The template is still right about
    every edited clip it will be used on."""
    result = _plan(policy, template=_hooked())

    assert result.plan is not None
    assert not result.plan.has("burn_hook_card")
    assert "no_hook_card_text" in _codes(result, PlanImpact.ADJUSTMENT)
    assert result.plan.has("reframe")


def test_a_template_with_no_card_ignores_a_hook_it_was_handed(
    policy: RenderPolicy,
) -> None:
    """Silently, and that is right: a template with no ``hook_card`` block burns
    no card, which is a decision somebody took rather than an omission."""
    result = _plan(policy, hook_card="$9,650 in four days")

    assert result.plan is not None
    assert not result.plan.has("burn_hook_card")
    assert "no_hook_card_text" not in _codes(result, PlanImpact.ADJUSTMENT)


def test_a_card_the_clip_never_outlives_is_refused(policy: RenderPolicy) -> None:
    """A card still on screen when the clip ends is a title card: there is
    nothing left for it to have hooked the viewer into."""
    result = _plan(
        policy,
        span=Span(start_s=Decimal("10.000"), end_s=Decimal("13.000")),
        template=_hooked(),
        hook_card="x" * policy.hook_card.max_characters,
    )

    assert result.plan is None
    assert "hook_card_outlasts_the_clip" in _codes(result, PlanImpact.REFUSAL)


def test_an_edit_carries_the_card_too(policy: RenderPolicy) -> None:
    """The shape a hook card is actually for: the clip whose cuts a model chose,
    which is the only thing in the system that has read the footage."""
    result = _assembly(policy, _hooked(), hook_card="$9,650 in four days")

    assert result.plan is not None
    assert result.plan.has("burn_hook_card")
    assert result.plan.has("assemble")


def test_the_card_is_checked_against_the_whole_edit_not_its_first_cut(
    policy: RenderPolicy,
) -> None:
    """An eight-second opening piece is not the clip the card opens. The clip is
    every piece added up, and that is the length a card has to be shorter than."""
    result = _assembly(policy, _hooked(), hook_card="x" * policy.hook_card.max_characters)

    assert result.plan is not None
    assert result.plan.has("burn_hook_card")


def test_a_card_font_outside_the_policy_is_refused(policy: RenderPolicy) -> None:
    """Its own bounds rather than the caption block's: the size that is right
    for words read alongside speech is small for one read at a glance."""
    result = _plan(
        policy,
        template=_hooked(hook_card={"font_size_ratio": Decimal("0.300")}),
        hook_card="Look at this",
    )

    assert result.plan is None
    assert "hook_card_font_outside_policy" in _codes(result, PlanImpact.REFUSAL)


def test_burned_text_may_not_share_a_band_with_the_card() -> None:
    """Refused where it is written rather than moved at plan time. Two pieces of
    burned text aligned to one edge are drawn on top of each other, and this is
    the one version of that defect decidable from the template alone."""
    with pytest.raises(ValueError, match="does not stack"):
        _template(
            hook_card={"position": "BOTTOM"},
            captions={"enabled": True, "position": "BOTTOM"},
        )

    with pytest.raises(ValueError, match="does not stack"):
        _template(hook_card={"position": "TOP"}, overlays=({"text": "#ad"},))


def test_a_no_modification_template_may_not_burn_a_card() -> None:
    """TYPE D modifies nothing, and a card is a modification like any other."""
    with pytest.raises(ValueError, match="hook card"):
        _template(content_type=ContentType.NO_MODIFICATION, hook_card={})


# =============================================================================
# The moving caption's page ceiling
# =============================================================================


def _burn_captions(result: PlanResult) -> Any:
    from cros.core.render import BurnCaptions

    assert result.plan is not None
    return next(op for op in result.plan.ops if isinstance(op, BurnCaptions))


def test_a_subtitles_page_is_narrowed_for_the_moving_caption_and_said_out_loud() -> None:
    """The one place a template's own number is overruled rather than refused.

    42 characters over two lines is what a subtitle should be, and every
    template in production says it because until now every caption was one.
    Refusing them all would stop the pipeline over a figure that was correct
    when it was written - so it is narrowed, and the adjustment names the fix.
    """
    from cros.core.render import CaptionSpec, CaptionStyle

    policy = load_render_policy()
    template = _template(
        captions=CaptionSpec(enabled=True, style=CaptionStyle.WORD, max_chars_per_line=42)
    )

    result = plan_clip(
        span=Span(start_s=Decimal("0"), end_s=Decimal("20")),
        source=_source(),
        template=template,
        template_name="t",
        template_version=1,
        constraints=None,
        policy=policy,
        now=NOW,
    )

    op = _burn_captions(result)
    assert op.max_chars_per_line == policy.captions.word_max_chars_per_line
    codes = {factor.code for factor in result.adjustments}
    assert "caption_page_narrowed_for_word_style" in codes


def test_the_still_caption_keeps_the_page_its_template_asked_for() -> None:
    """The ceiling is about a page being taken in at a glance while a highlight
    crosses it. A still caption is read at the reader's pace and the broadcast
    figure is right for it."""
    from cros.core.render import CaptionSpec, CaptionStyle

    result = plan_clip(
        span=Span(start_s=Decimal("0"), end_s=Decimal("20")),
        source=_source(),
        template=_template(
            captions=CaptionSpec(enabled=True, style=CaptionStyle.STATIC, max_chars_per_line=42)
        ),
        template_name="t",
        template_version=1,
        constraints=None,
        policy=load_render_policy(),
        now=NOW,
    )

    assert _burn_captions(result).max_chars_per_line == 42
    assert not [
        factor
        for factor in result.adjustments
        if factor.code == "caption_page_narrowed_for_word_style"
    ]
