"""Turning a moment, a template and a brief into a render plan (SPEC 24).

Pure, like the detector and the economic engine, and for the same three reasons:
the same inputs always produce the same plan, a plan can be previewed without
encoding anything, and every refusal can be read back months later against the
brief that caused it.

**The plan is the whole answer, including "no".** A brief that permits only 9:16
and a template that outputs 16:9 do not produce a clip in the wrong shape and a
warning; they produce no clip and a reason. The rule throughout is the one M2
established: where the conflict is between what the brief demands and what CROS
can make, the honest answer is a refusal that reaches a human.

**Adjustments are recorded, never absorbed.** Some conflicts *are* resolvable -
a moment that runs past the end of the file can only be cut to the end of the
file - and each one leaves an ``ADJUSTMENT`` factor saying what was changed and
why. A clip that is four seconds shorter than the moment it came from is not a
surprise anybody should discover in review.

**What is not decided here:** the caption text (M4's renderer reads it from the
stored transcript), the post's caption and hashtags (M6 - they are text attached
to a publication, not pixels), and anything about TYPE E, which does not cut
source material at all and gets its own path.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from cros.core.content.models import quantize_time
from cros.core.domain.enums import ContentType
from cros.core.domain.rules_spec import ContentConstraints, ModificationPolicy
from cros.core.policies.render_loader import RenderPolicy
from cros.core.render.models import (
    BurnCaptions,
    DrawText,
    FitMode,
    NormaliseAudio,
    Overlay,
    PlanFactor,
    PlanImpact,
    PlanResult,
    Reframe,
    RenderOp,
    RenderPlan,
    SourceMedia,
    Span,
    TemplateSpec,
    Trim,
)


def plan_clip(
    *,
    span: Span | None,
    source: SourceMedia,
    template: TemplateSpec,
    template_name: str,
    template_version: int,
    constraints: ContentConstraints | None,
    policy: RenderPolicy,
    now: datetime,
) -> PlanResult:
    """Decide what to render, or refuse and say why.

    ``span`` is ``None`` for :attr:`ContentType.NO_MODIFICATION`, which posts
    the file as it is and therefore has no span to choose. Every other type
    needs one: a clip is a cut, and a cut needs somewhere to cut.
    """
    factors: list[PlanFactor] = []

    refusal = _refuse_early(
        span=span, source=source, template=template, constraints=constraints, policy=policy
    )
    if refusal is not None:
        return PlanResult(None, (refusal,), policy.version_tag, now)

    cut = _span(span, source, factors)
    if cut is None:
        return PlanResult(None, tuple(factors), policy.version_tag, now)

    start_s, end_s = cut
    duration = quantize_time(end_s - start_s)

    bounds = _duration_bounds(constraints, template, policy)
    trimmed = _apply_ceiling(start_s, duration, bounds.maximum, factors)
    if trimmed is not None:
        end_s, duration = trimmed

    if duration < bounds.minimum:
        factors.append(
            PlanFactor(
                code="too_short_after_bounds",
                label=f"{duration}s is below the {bounds.minimum}s floor",
                impact=PlanImpact.REFUSAL,
                detail=(
                    f"The cut is {duration}s and the shortest acceptable clip is "
                    f"{bounds.minimum}s ({bounds.minimum_source}). Padding it out would "
                    "mean inventing footage; shortening the floor is a decision for "
                    "whoever owns the brief."
                ),
            )
        )
        return PlanResult(None, tuple(factors), policy.version_tag, now)

    _check_geometry(template, policy, constraints, factors)
    _check_captions(template, policy, factors)
    _check_brief_requirements(template, constraints, factors)
    if any(factor.impact is PlanImpact.REFUSAL for factor in factors):
        return PlanResult(None, tuple(factors), policy.version_tag, now)

    ops = _operations(
        start_s=start_s,
        end_s=end_s,
        source=source,
        template=template,
        policy=policy,
        factors=factors,
    )
    _disclose(source, template, constraints, factors)

    plan = RenderPlan(
        source_storage_key=source.storage_key,
        content_type=template.content_type,
        start_s=start_s,
        end_s=end_s,
        width=template.width,
        height=template.height,
        fps=template.fps,
        ops=ops,
        template_name=template_name,
        template_version=template_version,
        renderer_version=policy.renderer_version,
        # ``None`` means nobody has probed the source, and an unknown is not a
        # no: a clip from an unprobed file is still expected to have sound.
        expects_audio=source.has_audio is not False,
    )
    return PlanResult(plan, tuple(factors), policy.version_tag, now)


# =============================================================================
# Refusals that do not depend on the span
# =============================================================================


def _refuse_early(
    *,
    span: Span | None,
    source: SourceMedia,
    template: TemplateSpec,
    constraints: ContentConstraints | None,
    policy: RenderPolicy,
) -> PlanFactor | None:
    """The conflicts that make the rest of the planning meaningless.

    Ordered by how fundamental they are, and the first one wins: a TYPE E
    template is not a cut of anything, so there is no point telling its author
    that the aspect ratio is also wrong.
    """
    if template.content_type is ContentType.AI_UGC:
        return PlanFactor(
            code="type_e_is_not_a_cut",
            label="TYPE E is generated, not cut",
            impact=PlanImpact.REFUSAL,
            detail=(
                "AI UGC produces a video from a script, a voice and an avatar. It has "
                "no source span, so this planner has nothing to plan. It also does not "
                "fit the per-clip budget ceiling, which is the reason it is not simply "
                "wired up here."
            ),
        )

    if span is None and template.content_type is not ContentType.NO_MODIFICATION:
        return PlanFactor(
            code="no_moment",
            label="No moment to cut",
            impact=PlanImpact.REFUSAL,
            detail=(
                f"{template.content_type.value} is a cut of source material and no span "
                "was given. Only D_NO_MODIFICATION posts the whole file."
            ),
        )

    modification = _brief_modification_policy(constraints)
    if (
        modification is ModificationPolicy.NO_MODIFICATION
        and template.content_type is not ContentType.NO_MODIFICATION
    ):
        return PlanFactor(
            code="brief_forbids_modification",
            label="The brief forbids editing",
            impact=PlanImpact.REFUSAL,
            detail=(
                f"The brief states NO_MODIFICATION and {template.content_type.value} "
                "edits the source. Cutting a span is itself a modification, so this is "
                "not a matter of which template features are switched on."
            ),
        )

    if template.content_type is ContentType.NO_MODIFICATION:
        return _refuse_unposted_whole_file(source, constraints, policy)

    return None


def _refuse_unposted_whole_file(
    source: SourceMedia,
    constraints: ContentConstraints | None,
    policy: RenderPolicy,
) -> PlanFactor | None:
    """TYPE D posts the file as it is, so the file itself has to be acceptable.

    Nothing can be done about a source that is too long for the brief: shortening
    it is the one thing this production type may not do. The refusal is the
    answer, and it is a useful one - it says the campaign needs a different
    production type or a different source.
    """
    limit = _brief_maximum(constraints)
    hard = Decimal(policy.output.hard_max_duration_s)
    ceiling = min(limit, hard) if limit is not None else hard
    if source.duration_s > ceiling:
        return PlanFactor(
            code="whole_file_too_long",
            label=f"The source runs {source.duration_s}s and the limit is {ceiling}s",
            impact=PlanImpact.REFUSAL,
            detail=(
                "D_NO_MODIFICATION posts the file unchanged, so it cannot be trimmed to "
                "fit. Either the campaign needs a production type that may edit, or it "
                "needs a shorter source."
            ),
        )
    return None


# =============================================================================
# The span
# =============================================================================


def _span(
    span: Span | None,
    source: SourceMedia,
    factors: list[PlanFactor],
) -> tuple[Decimal, Decimal] | None:
    """The cut, bounded by the file that actually exists.

    A transcript can name a time past the end of its own media - the decoder
    reports the container's duration and the segmenter reports where speech
    stopped, and rounding lives between them. Cutting to the end of the file is
    the only thing that can be done about it, so it is done and disclosed.
    """
    if span is None:
        return Decimal("0"), source.duration_s

    if span.start_s >= source.duration_s:
        factors.append(
            PlanFactor(
                code="span_outside_source",
                label="The moment starts after the file ends",
                impact=PlanImpact.REFUSAL,
                detail=(
                    f"The moment begins at {span.start_s}s and the source is "
                    f"{source.duration_s}s long. The transcript and the media do not "
                    "belong to each other."
                ),
            )
        )
        return None

    end_s = span.end_s
    if end_s > source.duration_s:
        factors.append(
            PlanFactor(
                code="span_truncated_to_source",
                label=f"Cut short at the end of the file ({source.duration_s}s)",
                impact=PlanImpact.ADJUSTMENT,
                detail=(
                    f"The moment ran to {span.end_s}s, past the end of the media. "
                    "The clip ends where the file does."
                ),
            )
        )
        end_s = source.duration_s

    return span.start_s, quantize_time(end_s)


# =============================================================================
# Duration
# =============================================================================


@dataclass(frozen=True, slots=True)
class _Bounds:
    """The duration window this clip has to land in, and where it came from."""

    minimum: Decimal
    minimum_source: str
    maximum: Decimal
    maximum_source: str


def _duration_bounds(
    constraints: ContentConstraints | None,
    template: TemplateSpec,
    policy: RenderPolicy,
) -> _Bounds:
    """The tightest of the brief, the template and the policy, each named.

    Named because the refusal has to be actionable: "below the 15s floor" is a
    fact, and "below the 15s floor the brief set" is something a human can go
    and change.
    """
    minimum = Decimal(policy.output.hard_min_duration_s)
    minimum_source = "the render policy's hard floor"
    brief_minimum = (
        Decimal(constraints.min_duration_s)
        if constraints is not None and constraints.min_duration_s is not None
        else None
    )
    if brief_minimum is not None and brief_minimum > minimum:
        minimum, minimum_source = brief_minimum, "the brief"

    maximum = Decimal(policy.output.hard_max_duration_s)
    maximum_source = "the render policy's hard ceiling"
    brief_maximum = _brief_maximum(constraints)
    if brief_maximum is not None and brief_maximum < maximum:
        maximum, maximum_source = brief_maximum, "the brief"
    if template.max_duration_s is not None and Decimal(template.max_duration_s) < maximum:
        maximum, maximum_source = Decimal(template.max_duration_s), "the template"

    return _Bounds(minimum, minimum_source, maximum, maximum_source)


def _apply_ceiling(
    start_s: Decimal,
    duration: Decimal,
    ceiling: Decimal,
    factors: list[PlanFactor],
) -> tuple[Decimal, Decimal] | None:
    """Cut the tail when the span is longer than it is allowed to be.

    The tail rather than the head: the moment was chosen to start at an anchor -
    a pause, or the start of a sentence - and moving the start would throw that
    away, which is the one edge a viewer notices immediately.
    """
    if duration <= ceiling:
        return None
    factors.append(
        PlanFactor(
            code="trimmed_to_ceiling",
            label=f"Trimmed from {duration}s to {ceiling}s",
            impact=PlanImpact.ADJUSTMENT,
            detail=(
                "The end was cut back to the longest allowed duration. The start was "
                "left alone: it was chosen to fall on a pause or a sentence boundary, "
                "and that is the edge a viewer hears."
            ),
        )
    )
    return quantize_time(start_s + ceiling), ceiling


# =============================================================================
# Frame and captions
# =============================================================================


def _check_geometry(
    template: TemplateSpec,
    policy: RenderPolicy,
    constraints: ContentConstraints | None,
    factors: list[PlanFactor],
) -> None:
    bounds = policy.output
    if not (bounds.min_width <= template.width <= bounds.max_width) or not (
        bounds.min_height <= template.height <= bounds.max_height
    ):
        factors.append(
            PlanFactor(
                code="frame_outside_policy",
                label=f"{template.width}x{template.height} is outside the policy bounds",
                impact=PlanImpact.REFUSAL,
                detail=(
                    f"The render policy allows {bounds.min_width}x{bounds.min_height} to "
                    f"{bounds.max_width}x{bounds.max_height}."
                ),
            )
        )

    if template.fps is not None and not (bounds.min_fps <= template.fps <= bounds.max_fps):
        factors.append(
            PlanFactor(
                code="fps_outside_policy",
                label=f"{template.fps} fps is outside the policy bounds",
                impact=PlanImpact.REFUSAL,
                detail=f"The render policy allows {bounds.min_fps} to {bounds.max_fps} fps.",
            )
        )

    allowed = constraints.allowed_aspect_ratios if constraints is not None else ()
    if allowed and template.aspect_ratio not in allowed:
        factors.append(
            PlanFactor(
                code="aspect_ratio_not_allowed",
                label=f"The brief does not accept {template.aspect_ratio}",
                impact=PlanImpact.REFUSAL,
                detail=(
                    f"The template outputs {template.width}x{template.height} "
                    f"({template.aspect_ratio}) and the brief accepts {list(allowed)}. "
                    "Reframing to a ratio the brief did not ask for is a decision for a "
                    "human, not a fallback."
                ),
            )
        )


def _check_captions(
    template: TemplateSpec,
    policy: RenderPolicy,
    factors: list[PlanFactor],
) -> None:
    """Caption geometry has to be legible, and the policy says what that means."""
    captions = template.captions
    if not captions.enabled:
        return

    bounds = policy.captions
    if not (bounds.min_font_size_ratio <= captions.font_size_ratio <= bounds.max_font_size_ratio):
        factors.append(
            PlanFactor(
                code="caption_font_outside_policy",
                label=f"A caption font ratio of {captions.font_size_ratio} is out of bounds",
                impact=PlanImpact.REFUSAL,
                detail=(
                    f"The render policy allows {bounds.min_font_size_ratio} to "
                    f"{bounds.max_font_size_ratio} of the output height. Below that "
                    "nobody reads it on a phone; above it, it covers the speaker."
                ),
            )
        )

    if captions.max_chars_per_line > bounds.max_chars_per_line:
        factors.append(
            PlanFactor(
                code="caption_line_too_long",
                label=f"{captions.max_chars_per_line} characters per line is too many",
                impact=PlanImpact.REFUSAL,
                detail=f"The render policy allows at most {bounds.max_chars_per_line}.",
            )
        )

    if captions.max_lines > bounds.max_lines:
        factors.append(
            PlanFactor(
                code="caption_too_many_lines",
                label=f"{captions.max_lines} caption lines is too many",
                impact=PlanImpact.REFUSAL,
                detail=f"The render policy allows at most {bounds.max_lines}.",
            )
        )


# =============================================================================
# Operations
# =============================================================================


def _operations(
    *,
    start_s: Decimal,
    end_s: Decimal,
    source: SourceMedia,
    template: TemplateSpec,
    policy: RenderPolicy,
    factors: list[PlanFactor],
) -> tuple[RenderOp, ...]:
    """The steps, in the order the renderer must apply them.

    Order is part of the plan, not an implementation detail: a watermark scaled
    against the output frame has to be composited after the reframe, and audio
    normalisation has to see the trimmed audio rather than the whole file's.
    """
    ops: list[RenderOp] = [Trim(start_s=start_s, end_s=end_s)]

    if template.content_type is ContentType.NO_MODIFICATION:
        # Not even a reframe. The trim above is the whole file, so the plan says
        # "this exact material", and QC has something to check the output against.
        return tuple(ops)

    ops.append(
        Reframe(
            width=template.width,
            height=template.height,
            fit=template.fit,
            background=template.background,
        )
    )

    if template.captions.enabled:
        ops.append(
            BurnCaptions(
                position=template.captions.position,
                font_size_ratio=template.captions.font_size_ratio,
                max_chars_per_line=template.captions.max_chars_per_line,
                max_lines=template.captions.max_lines,
                box_colour=template.captions.box_colour,
                text_colour=template.captions.text_colour,
            )
        )

    ops.extend(
        DrawText(
            text=overlay.text,
            position=overlay.position,
            font_size_ratio=overlay.font_size_ratio,
            text_colour=overlay.text_colour,
        )
        for overlay in template.overlays
    )

    if template.watermark is not None:
        ops.append(
            Overlay(
                storage_key=template.watermark.storage_key,
                position=template.watermark.position,
                scale_ratio=template.watermark.scale_ratio,
                opacity=template.watermark.opacity,
            )
        )

    if template.normalise_audio:
        if source.has_audio is False:
            factors.append(
                PlanFactor(
                    code="no_audio_to_normalise",
                    label="The source has no audio track",
                    impact=PlanImpact.ADJUSTMENT,
                    detail=(
                        "Audio normalisation was dropped from the plan because there is "
                        "nothing to normalise. QC will report the missing track "
                        "separately - a silent clip is usually a mistake, not a style."
                    ),
                )
            )
        else:
            ops.append(NormaliseAudio(target_lufs=policy.encode.loudness_target_lufs))

    return tuple(ops)


# =============================================================================
# Disclosures
# =============================================================================


def _disclose(
    source: SourceMedia,
    template: TemplateSpec,
    constraints: ContentConstraints | None,
    factors: list[PlanFactor],
) -> None:
    """Everything true and worth saying that changed nothing."""
    if _brief_modification_policy(constraints) is ModificationPolicy.UNKNOWN:
        factors.append(
            PlanFactor(
                code="modification_policy_unknown",
                label="The brief does not say what may be edited",
                impact=PlanImpact.DISCLOSURE,
                detail=(
                    "Absence of a stated policy is not permission to edit. The risk gate "
                    "already raised this; it is repeated on the clip because this is "
                    "where the editing actually happens."
                ),
            )
        )

    if not source.geometry_known:
        factors.append(
            PlanFactor(
                code="source_frame_unknown",
                label="The source frame size is not known",
                impact=PlanImpact.DISCLOSURE,
                detail=(
                    f"The {template.fit.value} was planned without knowing what it is "
                    "fitting. Nothing here assumed a size; the renderer will fit "
                    "whatever the file turns out to be."
                ),
            )
        )
    elif template.fit is FitMode.CROP:
        _disclose_crop(source, template, factors)


def _check_brief_requirements(
    template: TemplateSpec,
    constraints: ContentConstraints | None,
    factors: list[PlanFactor],
) -> None:
    """What the brief demands of the finished video, against what this makes."""
    if constraints is None:
        return

    if constraints.watermark_required and template.watermark is None:
        factors.append(
            PlanFactor(
                code="watermark_required_and_absent",
                label="The brief requires a watermark and the template has none",
                impact=PlanImpact.REFUSAL,
                detail=(
                    "Publishing without it would breach the brief; adding one CROS was "
                    "not given is not something this planner can invent."
                ),
            )
        )

    if constraints.required_disclosure and not template.overlays:
        factors.append(
            PlanFactor(
                code="disclosure_not_burned_in",
                label="The required disclosure is not burned into the video",
                impact=PlanImpact.DISCLOSURE,
                detail=(
                    f"The brief requires {constraints.required_disclosure!r}. This "
                    "template carries no text overlay, so it has to appear in the post "
                    "text at publication - which is M6's job and is not verified here."
                ),
            )
        )


def _disclose_crop(
    source: SourceMedia,
    template: TemplateSpec,
    factors: list[PlanFactor],
) -> None:
    """Say how much of the frame a crop throws away.

    16:9 into 9:16 discards about 72% of the width. That is normal, and it is
    still where a second speaker ends up outside the frame.
    """
    assert source.width is not None and source.height is not None  # geometry_known
    source_ratio = Decimal(source.width) / Decimal(source.height)
    target_ratio = Decimal(template.width) / Decimal(template.height)
    if source_ratio <= target_ratio:
        return
    kept = target_ratio / source_ratio
    lost = (Decimal(1) - kept) * 100
    factors.append(
        PlanFactor(
            code="crop_discards_frame",
            label=f"The crop discards about {lost.quantize(Decimal('1'))}% of the width",
            impact=PlanImpact.DISCLOSURE,
            detail=(
                f"{source.width}x{source.height} into {template.width}x{template.height}. "
                "Whatever is at the edges - a second speaker, a lower third - will not "
                "be in the clip."
            ),
        )
    )


# =============================================================================
# Small readers of the brief
# =============================================================================


def _brief_modification_policy(constraints: ContentConstraints | None) -> ModificationPolicy:
    if constraints is None:
        return ModificationPolicy.UNKNOWN
    return constraints.modification_policy


def _brief_maximum(constraints: ContentConstraints | None) -> Decimal | None:
    if constraints is None or constraints.max_duration_s is None:
        return None
    return Decimal(constraints.max_duration_s)
