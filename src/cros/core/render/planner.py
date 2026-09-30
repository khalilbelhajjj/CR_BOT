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

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal

from cros.core.content.models import quantize_time
from cros.core.domain.enums import ContentType
from cros.core.domain.rules_spec import ContentConstraints, ModificationPolicy
from cros.core.policies.render_loader import RenderPolicy
from cros.core.render.framing import crop_window_ratio
from cros.core.render.layout import TileBand
from cros.core.render.models import (
    Assemble,
    AssemblyPiece,
    BurnCaptions,
    BurnHookCard,
    CaptionStyle,
    Cut,
    DrawText,
    FitMode,
    FramePoint,
    NormaliseAudio,
    Overlay,
    PlanFactor,
    PlanImpact,
    PlanResult,
    Position,
    Reframe,
    RenderOp,
    RenderPlan,
    SourceMedia,
    Span,
    TemplateSpec,
    Trim,
    ZoomPoint,
)
from cros.core.render.textguard import TextRun
from cros.core.render.textguard import guard as guard_text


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
    hook_card: str | None = None,
    crop_path: Sequence[FramePoint] = (),
    zoom_path: Sequence[ZoomPoint] = (),
    tile_band: TileBand | None = None,
    text_runs: Sequence[TextRun] = (),
    #: Whether the transcript has anything inside the cut. The caller reads the
    #: cues; this is the one fact the planner needs from them, and it is what
    #: decides whether a caption operation can be honoured. See the branch in
    #: :func:`_operations`.
    has_speech: bool = True,
) -> PlanResult:
    """Decide what to render, or refuse and say why.

    ``span`` is ``None`` for :attr:`ContentType.NO_MODIFICATION`, which posts
    the file as it is and therefore has no span to choose. Every other type
    needs one: a clip is a cut, and a cut needs somewhere to cut.

    ``hook_card`` is the one input here that belongs to the *clip* rather than
    to the template, the source or the brief: the sentence burned over the
    opening seconds. It defaults to ``None`` because most callers have none -
    a clip planned from a detected moment never had words written about it -
    and a template that asks for a card without them says so and goes without.

    ``crop_path`` is where the crop is centred over the cut, measured off the
    file by :mod:`cros.core.render.framing`. Empty is the ordinary answer and
    means the centred crop every clip has always had. The template still
    decides: a path handed to a template with ``follow_picture`` off is dropped
    here, because the template is the thing an operator edits and reads.

    ``zoom_path`` is how tight the frame is over the cut, decided against the
    audio by :mod:`cros.core.render.dynamics`. Empty is the ordinary answer and
    means a frame that never pushes in. Unlike the crop path it is *not* gated
    on a template flag: it removes nothing from the picture and cannot put the
    subject out of frame, so the only thing that has to be true for it to be
    safe is that it was asked for - and the policy's ``max_punches`` is where
    that is said, once, for every template.

    ``text_runs`` is where the words already burned into the picture are,
    measured by :mod:`cros.core.ports.textscan`. Unlike both paths it is not a
    decision arriving from outside - it is a *fact*, and what to do about it is
    decided here by :mod:`cros.core.render.textguard`, because the answer may
    be to change the fill zoom and the fill zoom is this function's to set.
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
    _check_hook_card(template, policy, factors)
    _check_brief_requirements(template, constraints, factors)
    if any(factor.impact is PlanImpact.REFUSAL for factor in factors):
        return PlanResult(None, tuple(factors), policy.version_tag, now)

    # Before the operations, because the guard may lower the fill zoom and the
    # reframe is built out of it, and before the disclosure, because a fill
    # that was capped and then described at the template's number is exactly
    # the class of defect the disclosure exists to catch.
    paths, fill_zoom = _guard_text(
        template=template,
        source=source,
        paths=(_crop_path(template, crop_path, factors),),
        runs=text_runs,
        factors=factors,
    )

    ops = _operations(
        start_s=start_s,
        end_s=end_s,
        source=source,
        template=template,
        policy=policy,
        factors=factors,
        hook_card=hook_card,
        clip_duration_s=duration,
        tile_band=tile_band,
        fill_zoom=fill_zoom,
        has_speech=has_speech,
    )
    # Asked again, because the hook card is planned in there and can refuse: a
    # hook nobody can read in the seconds it is up is not fixed by rendering it.
    if any(factor.impact is PlanImpact.REFUSAL for factor in factors):
        return PlanResult(None, tuple(factors), policy.version_tag, now)
    _disclose(source, template, constraints, factors, fill_zoom=fill_zoom)

    path = paths[0]
    plan = RenderPlan(
        cuts=(
            Cut(
                source_storage_key=source.storage_key,
                start_s=start_s,
                end_s=end_s,
                crop_path=path,
                zoom_path=tuple(zoom_path),
                tiles=tile_band if template.fit is FitMode.STACK else None,
            ),
        ),
        content_type=template.content_type,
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


def plan_assembly(
    *,
    pieces: Sequence[AssemblyPiece],
    template: TemplateSpec,
    template_name: str,
    template_version: int,
    constraints: ContentConstraints | None,
    policy: RenderPolicy,
    now: datetime,
    hook_card: str | None = None,
    tile_band: TileBand | None = None,
    text_runs: Sequence[TextRun] = (),
    #: Whether the transcript has anything inside the cut. The caller reads the
    #: cues; this is the one fact the planner needs from them, and it is what
    #: decides whether a caption operation can be honoured. See the branch in
    #: :func:`_operations`.
    has_speech: bool = True,
) -> PlanResult:
    """Decide what to edit together, or refuse and say why.

    The multi-piece counterpart to :func:`plan_clip`, and it exists because a
    one-span plan can only produce the thing a clipping brief calls *lazy
    re-uploading*: a continuous slice of somebody else's video with a caption
    burned on. Briefs that pay for editing say so - "clean cuts, rearranged
    shots, constant scene changes" - and no amount of choosing the span better
    turns one slice into that.

    Every rule :func:`plan_clip` applies still applies, and applies to the
    *finished* clip: the duration floor and ceiling are checked against the
    total, not against each piece. Three refusals are this function's own:

    * **fewer than two pieces.** One piece is a trim, and :func:`plan_clip`
      already plans one honestly. Calling something an assembly because the
      caller asked for an assembly would put a false claim in the audit trail.
    * **a piece shorter than the policy's floor for one.** The pacing a brief
      asks for is real, but a chop out of the middle of a sentence is a scene
      change *and* a broken sentence - and the audio is what a viewer notices.
      Pieces here keep their own sound, so each has to survive being heard.
      Checked against the *piece*, which may reach here as several spans: a
      passage whose internal pauses were removed is still one passage, and its
      continuations resume in silence rather than mid-word. See
      :class:`~cros.core.render.models.AssemblyPiece`.
    Captions are **not** among them, and were until 2026-08-27. The refusal was
    true about the arithmetic - cues are timed against one source's clock and an
    assembly has none - and wrong about what to do with it: it left the one
    format a montage needs unbuildable, so every edit CROS cut came out silent
    on platforms that play with the sound off. ``cros.core.render.captions``
    does the re-timing, and the caller supplies cues already on the output
    clock; a template with captions on and no cues is refused by the renderer,
    where the cues are.

    ``text_runs`` is every run of burned-in text found across *all* the pieces,
    pooled rather than kept per cut. One fill zoom is set for the whole plan,
    so the constraint that decides it has to be the whole plan's too; and the
    slide each cut gets is computed against that one zoom, which is why the
    pooling happens here rather than in the caller.
    """
    factors: list[PlanFactor] = []

    if len(pieces) < 2:
        return PlanResult(
            None,
            (
                PlanFactor(
                    code="not_an_assembly",
                    label=f"{len(pieces)} piece(s) is not an edit",
                    impact=PlanImpact.REFUSAL,
                    detail=(
                        "An assembly joins at least two pieces. One span is a trim and "
                        "plan_clip plans it; calling it an edit would claim work that "
                        "was not done."
                    ),
                ),
            ),
            policy.version_tag,
            now,
        )

    first_source = pieces[0].source
    early = _refuse_early(
        span=pieces[0].spans[0],
        source=first_source,
        template=template,
        constraints=constraints,
        policy=policy,
    )
    if early is not None:
        return PlanResult(None, (early,), policy.version_tag, now)

    cuts: list[Cut] = []
    trimmed_pauses = 0
    for index, piece in enumerate(pieces, start=1):
        piece_cuts: list[Cut] = []
        for position, span in enumerate(piece.spans):
            bounded = _span(span, piece.source, factors)
            if bounded is None:
                return PlanResult(None, tuple(factors), policy.version_tag, now)
            start_s, end_s = bounded
            piece_cuts.append(
                Cut(
                    source_storage_key=piece.source.storage_key,
                    start_s=start_s,
                    end_s=end_s,
                    crop_path=_crop_path(template, piece.path_for(position), factors),
                    zoom_path=piece.zoom_for(position),
                    tiles=piece.tiles_for(position) if template.fit is FitMode.STACK else None,
                )
            )
        piece_duration = quantize_time(sum((cut.duration_s for cut in piece_cuts), Decimal(0)))
        if piece_duration < policy.output.min_piece_duration_s:
            factors.append(
                PlanFactor(
                    code="piece_too_short",
                    label=f"Piece {index} runs {piece_duration}s",
                    impact=PlanImpact.REFUSAL,
                    detail=(
                        f"The shortest piece an edit may contain is "
                        f"{policy.output.min_piece_duration_s}s. Below that the cut lands "
                        "inside a spoken word, and a viewer hears the join before they "
                        "see it."
                    ),
                )
            )
            return PlanResult(None, tuple(factors), policy.version_tag, now)
        trimmed_pauses += len(piece_cuts) - 1
        cuts.extend(piece_cuts)

    if trimmed_pauses:
        # Disclosed rather than silent. These joins are inside what a viewer
        # hears as one continuous passage, so they are the ones a reviewer would
        # otherwise meet in the file with no idea they were deliberate.
        factors.append(
            PlanFactor(
                code="pauses_removed_inside_pieces",
                label=(
                    f"{trimmed_pauses} silence{'' if trimmed_pauses == 1 else 's'} "
                    "cut out of the middle of a piece"
                ),
                impact=PlanImpact.ADJUSTMENT,
                detail=(
                    "The speech in these pieces is continuous and the file is not: the "
                    "long pauses inside them were taken out, leaving a beat where each "
                    "one was. The words are all still there and in order."
                ),
            )
        )

    total = quantize_time(sum((cut.duration_s for cut in cuts), Decimal(0)))
    bounds = _duration_bounds(constraints, template, policy)

    if total > bounds.maximum:
        # Dropped whole, from the end, rather than shortened: trimming the last
        # piece mid-sentence to hit a ceiling would reintroduce exactly the join
        # the floor above exists to prevent.
        kept: list[Cut] = []
        running = Decimal(0)
        for cut in cuts:
            if running + cut.duration_s > bounds.maximum:
                break
            kept.append(cut)
            running = quantize_time(running + cut.duration_s)
        factors.append(
            PlanFactor(
                code="pieces_dropped_for_ceiling",
                label=f"Kept {len(kept)} of {len(cuts)} pieces",
                impact=PlanImpact.ADJUSTMENT,
                detail=(
                    f"The pieces total {total}s against a {bounds.maximum}s ceiling "
                    f"({bounds.maximum_source}). Whole pieces were dropped from the end "
                    "rather than the last one shortened, so every remaining cut still "
                    "ends where it was meant to."
                ),
            )
        )
        cuts, total = kept, running

    if len(cuts) < 2:
        factors.append(
            PlanFactor(
                code="nothing_left_to_assemble",
                label="The ceiling leaves fewer than two pieces",
                impact=PlanImpact.REFUSAL,
                detail=(
                    f"A {bounds.maximum}s ceiling cannot hold two of these pieces. "
                    "Shorter pieces, or a template with a higher ceiling."
                ),
            )
        )
        return PlanResult(None, tuple(factors), policy.version_tag, now)

    if total < bounds.minimum:
        factors.append(
            PlanFactor(
                code="too_short_after_bounds",
                label=f"{total}s is below the {bounds.minimum}s floor",
                impact=PlanImpact.REFUSAL,
                detail=(
                    f"The pieces total {total}s and the shortest acceptable clip is "
                    f"{bounds.minimum}s ({bounds.minimum_source}). Add another piece."
                ),
            )
        )
        return PlanResult(None, tuple(factors), policy.version_tag, now)

    _check_geometry(template, policy, constraints, factors)
    _check_hook_card(template, policy, factors)
    _check_brief_requirements(template, constraints, factors)
    if any(factor.impact is PlanImpact.REFUSAL for factor in factors):
        return PlanResult(None, tuple(factors), policy.version_tag, now)

    # Against the first piece's geometry, as every other geometry decision in
    # this function is: one reframe fits every cut, and it is built out of one
    # source's shape whether or not the others share it.
    guarded, fill_zoom = _guard_text(
        template=template,
        source=first_source,
        paths=tuple(cut.crop_path for cut in cuts),
        runs=text_runs,
        factors=factors,
    )
    cuts = [replace(cut, crop_path=path) for cut, path in zip(cuts, guarded, strict=True)]

    # The trim the single-span path puts first is replaced by the assembly, and
    # everything after it - reframe, overlays, watermark, audio - is identical:
    # those operate on the finished frame, which does not care how many pieces
    # produced it.
    tail = _operations(
        start_s=cuts[0].start_s,
        end_s=cuts[0].end_s,
        source=first_source,
        template=template,
        policy=policy,
        factors=factors,
        # **Every** piece, not the first one and not any of them. A montage that
        # mixes subtitled footage with clean footage still needs captions, or
        # the clean half is silent; the cue builder leaves the subtitled pieces
        # out, so the words appear exactly where they are missing.
        carries_subtitles=all(piece.source.carries_subtitles for piece in pieces),
        has_speech=has_speech,
        tile_band=tile_band,
        any_tiles=any(cut.tiles is not None for cut in cuts),
        hook_card=hook_card,
        # The finished clip's length, which for an edit is every piece added up.
        # The first cut's duration would be the wrong number to check a card
        # against: it is one piece of the clip the card opens.
        clip_duration_s=total,
        fill_zoom=fill_zoom,
    )
    if any(factor.impact is PlanImpact.REFUSAL for factor in factors):
        return PlanResult(None, tuple(factors), policy.version_tag, now)
    ops: tuple[RenderOp, ...] = (
        Assemble(cuts=tuple(cuts)),
        *(op for op in tail if not isinstance(op, Trim)),
    )

    _disclose(first_source, template, constraints, factors, fill_zoom=fill_zoom)
    factors.append(
        PlanFactor(
            code="assembled_from_pieces",
            label=f"{len(cuts)} cuts across {len({c.source_storage_key for c in cuts})} source(s)",
            impact=PlanImpact.DISCLOSURE,
            detail=(
                "Each piece keeps its own audio, so the joins are audible as well as "
                "visible. That is the honest form of an edit built from spoken footage: "
                "the alternative, a silent montage over one soundtrack, needs an audio "
                "spine this renderer does not have."
            ),
        )
    )

    plan = RenderPlan(
        cuts=tuple(cuts),
        content_type=template.content_type,
        width=template.width,
        height=template.height,
        # Stated rather than left to the source, and only here: the pieces come
        # from files shot at different rates and a join needs one answer. The
        # template's own choice wins when it made one.
        fps=template.fps or policy.output.assembly_fps,
        ops=ops,
        template_name=template_name,
        template_version=template_version,
        renderer_version=policy.renderer_version,
        expects_audio=all(piece.source.has_audio is not False for piece in pieces),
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


def _caption_op(
    template: TemplateSpec,
    policy: RenderPolicy,
    factors: list[PlanFactor],
) -> BurnCaptions:
    """The caption operation, with the moving style's page ceiling applied.

    **The one place a template's own number is overruled rather than refused.**
    Everywhere else in this planner a template outside the policy is a refusal,
    because a silently resized output satisfies nobody. This is the exception,
    and it earns it: the template's figure is not wrong, it is an answer to the
    other question. 42 characters over two lines is what a *subtitle* should be,
    and every template in production states it because until now every caption
    was one. Refusing them would stop the whole pipeline over a number that was
    correct when it was written.

    So it is narrowed and said out loud. The factor is an ADJUSTMENT because
    that is exactly what it is - the clip is not the one the template asked for
    - and it names the fix, so an operator who edits the template once stops
    seeing it.
    """
    captions = template.captions
    per_line = captions.max_chars_per_line
    lines = captions.max_lines

    position = captions.position
    if template.fit is FitMode.STACK and position is not Position.CENTER:
        # **A stacked frame has two faces and one seam, and the seam is the only
        # place text belongs.** Every template says BOTTOM because until now
        # there was one picture and the bottom of it was a chest; the bottom of
        # a *stacked* frame is the lower speaker's face, which is what the
        # operator saw and called serious. The seam is the middle of the output,
        # which is also outside both bands a phone's own interface covers - so
        # the one line that is not the middle of a picture is also the one line
        # nothing else sits on.
        position = Position.CENTER
        factors.append(
            PlanFactor(
                code="captions_moved_to_the_seam",
                label="Captions moved to the join between the two speakers",
                impact=PlanImpact.ADJUSTMENT,
                detail=(
                    f"This template puts captions at {captions.position.value}, which is "
                    "right for one picture and is a face when two are stacked. They are "
                    "drawn on the join instead: the bottom of the upper speaker and the "
                    "top of the lower one, which is the only horizontal line in a "
                    "stacked frame that is not the middle of somebody."
                ),
            )
        )

    if captions.style is CaptionStyle.WORD:
        per_line = min(per_line, policy.captions.word_max_chars_per_line)
        lines = min(lines, policy.captions.word_max_lines)
        if (per_line, lines) != (captions.max_chars_per_line, captions.max_lines):
            factors.append(
                PlanFactor(
                    code="caption_page_narrowed_for_word_style",
                    label=(
                        f"Caption pages cut to {per_line} characters over "
                        f"{lines} line{'' if lines == 1 else 's'}"
                    ),
                    impact=PlanImpact.ADJUSTMENT,
                    detail=(
                        f"This template asks for {captions.max_chars_per_line} characters "
                        f"over {captions.max_lines} line(s), which is a subtitle's shape. "
                        "Its captions follow the spoken word, and a page of that size is "
                        "one nobody can take in at a glance - the lit word has to be "
                        "searched for. The render policy caps a moving caption's page at "
                        f"{policy.captions.word_max_chars_per_line} characters over "
                        f"{policy.captions.word_max_lines} line(s). Set those figures on "
                        "the template to stop being told."
                    ),
                )
            )
    return BurnCaptions(
        position=position,
        font_size_ratio=captions.font_size_ratio,
        max_chars_per_line=per_line,
        max_lines=lines,
        box_colour=captions.box_colour,
        text_colour=captions.text_colour,
        style=captions.style,
        highlight_colour=captions.highlight_colour,
    )


def _already_upright(source: SourceMedia, template: TemplateSpec) -> bool:
    """Whether the source is at least as tall, in proportion, as the output.

    ``False`` when the geometry was never measured, which is the safe answer:
    an unprobed file treated as upright would be scaled to fill a frame it does
    not fit, and the difference would be black bars nobody planned.
    """
    if not source.geometry_known or not source.width or not source.height:
        return False
    source_ratio = Decimal(source.width) / Decimal(source.height)
    return source_ratio <= Decimal(template.width) / Decimal(template.height)


def _crop_path(
    template: TemplateSpec,
    path: Sequence[FramePoint],
    factors: list[PlanFactor],
) -> tuple[FramePoint, ...]:
    """The path this cut will actually be cropped along, and the record of it.

    **The template is the authority, not the caller.** A path measured for a
    template that has ``follow_picture`` off is dropped here rather than
    honoured, because the template is what an operator edits and reads, and a
    clip that moved its crop against what the template says is a clip whose
    template no longer describes it. The measurement was still worth taking -
    it cost a decode - but it does not get to overrule the document.

    A path that is used is **disclosed**, once, whatever its length. The crop
    moving is visible in the output and invisible in every other record, which
    is the exact shape of the defects this planner exists to prevent.
    """
    if not path or not template.follow_picture:
        return ()
    if not any(factor.code == "crop_follows_picture" for factor in factors):
        count = len(path) // 2
        moves = (
            "does not move"
            if count == 0
            else {1: "moves once", 2: "moves twice"}.get(count, f"moves {count} times")
        )
        factors.append(
            PlanFactor(
                code="crop_follows_picture",
                label=f"The crop is placed where the picture is, and {moves}",
                impact=PlanImpact.DISCLOSURE,
                detail=(
                    "A crop into a vertical frame removes most of the width, and it "
                    "removed the middle of it until now whatever was in the shot. The "
                    "picture was measured - where it moves and where the detail is - "
                    "and the crop is placed there instead. Where the measurement had "
                    "no clear answer the crop stays centred, as before."
                ),
            )
        )
    return tuple(path)


def _guard_text(
    *,
    template: TemplateSpec,
    source: SourceMedia,
    paths: Sequence[Sequence[FramePoint]],
    runs: Sequence[TextRun],
    factors: list[PlanFactor],
) -> tuple[tuple[tuple[FramePoint, ...], ...], Decimal | None]:
    """Keep the crop's edges out of the burned-in words, and say what it cost.

    Returns each cut's path - possibly slid, possibly invented - and the fill
    zoom the reframe should actually use. ``None`` for the second means the
    template's own, which is the answer for nearly every clip.

    **The path this produces is not gated on ``follow_picture``, and that is
    deliberate.** The gate in :func:`_crop_path` exists because a crop that
    *follows the picture* is a behaviour the template is entitled to turn off.
    This is not that behaviour: it is the difference between publishing a word
    and publishing most of one, it moves the crop by the smallest amount that
    keeps it whole, and no template has ever asked for its words cut in half.

    **Two passes, because the fix changes the question.** The window the guard
    checks is the share of the width the crop keeps, which for a blurred fill
    is set by the very zoom this may lower. So a cap found in the first pass is
    applied and the slides are recomputed against the wider window - at which
    point the text fits, and the crop is usually back in the middle where it
    started.
    """
    kept = tuple(tuple(path) for path in paths)
    window = crop_window_ratio(template, source)
    if not runs or window is None:
        # Nothing measured, or a template that crops nothing sideways - a pad,
        # or a source no wider in proportion than the frame. There is no edge
        # for a word to fall across.
        return kept, None

    first = tuple(_guard_path(path, runs, window) for path in kept)
    caps = [cap for _path, cap in first if cap is not None]
    if not caps:
        return _slid(kept, tuple(path for path, _cap in first), factors), None

    cap = min(caps)
    if template.fit is not FitMode.BLUR or cap >= template.fill_zoom:
        # **A crop that cannot be widened.** ``CROP`` keeps what the aspect
        # ratios leave it and ignores ``fill_zoom`` entirely, so there is no
        # zoom to lower and the text is wider than anything this template can
        # hold. Said rather than silently half-fixed: the remedy is a template,
        # and it is the operator's to choose.
        factors.append(
            PlanFactor(
                code="text_wider_than_the_crop",
                label="Words in the picture are wider than this frame can keep",
                impact=PlanImpact.DISCLOSURE,
                detail=(
                    "The footage has text burned into it that is wider than the crop, "
                    "so an edge of the frame falls inside it and a word is published "
                    "cut in half. This template cannot widen - a crop keeps what the "
                    "shapes of the two frames leave it. A template that fills with a "
                    "blur can, and would keep the whole line."
                ),
            )
        )
        return _slid(kept, tuple(path for path, _cap in first), factors), None

    widened = Decimal("1") / cap
    second = tuple(_guard_path(path, runs, widened) for path in kept)
    lost = (Decimal(100) * (Decimal("1") - Decimal("1") / template.fill_zoom)).quantize(
        Decimal("1")
    )
    factors.append(
        PlanFactor(
            code="fill_capped_to_keep_text",
            label=f"Filled at {cap}x instead of {template.fill_zoom}x, to keep the words whole",
            impact=PlanImpact.ADJUSTMENT,
            detail=(
                f"This template fills the frame by drawing the source {template.fill_zoom}x "
                f"wide and cropping the sides, which discards {lost}% of the width. The "
                "footage has text burned across more than what is left, so no position "
                "for the crop keeps it whole - the clip would publish a word with its "
                f"first or last letters missing. Drawn at {cap}x instead: more of the "
                "frame is the blurred copy, and the line is readable."
            ),
        )
    )
    return _slid(kept, tuple(path for path, _cap in second), factors), cap


def _slid(
    before: Sequence[Sequence[FramePoint]],
    after: tuple[tuple[FramePoint, ...], ...],
    factors: list[PlanFactor],
) -> tuple[tuple[FramePoint, ...], ...]:
    """The guarded paths, with a disclosure if any of them actually moved.

    Disclosed for the reason the crop path itself is: the move is visible in
    the output and invisible everywhere else, and "why is this clip off-centre"
    is a question somebody will ask about a frame nobody can explain.
    """
    if all(tuple(one) == other for one, other in zip(before, after, strict=True)):
        return after
    factors.append(
        PlanFactor(
            code="crop_slid_off_text",
            label="The crop was nudged sideways to avoid cutting a word in half",
            impact=PlanImpact.ADJUSTMENT,
            detail=(
                "The footage has text burned into it, and an edge of the frame fell "
                "inside it - which publishes a word with letters missing rather than a "
                "word. The crop moved by the smallest amount that puts both edges in "
                "the gaps. Nothing else about the framing changed."
            ),
        )
    )
    return after


def _guard_path(
    path: Sequence[FramePoint],
    runs: Sequence[TextRun],
    window: Decimal,
) -> tuple[tuple[FramePoint, ...], Decimal | None]:
    """One cut's path through the guard, and the cap it would need.

    An empty path is guarded as the centred crop it describes, and comes back
    as a one-point path only if the centre actually moved. That asymmetry is
    the point: a clip whose words are already clear renders the filtergraph it
    has always rendered, byte for byte.
    """
    points = path or (FramePoint(at_s=Decimal("0"), centre_x=Decimal("0.5")),)
    guarded = [guard_text(point.centre_x, runs, window_ratio=window) for point in points]
    cap = min((result.zoom_cap for result in guarded if result.zoom_cap is not None), default=None)
    pairs = zip(guarded, points, strict=True)
    if all(result.centre_x == point.centre_x for result, point in pairs):
        return tuple(path), cap
    return (
        tuple(
            replace(point, centre_x=result.centre_x)
            for point, result in zip(points, guarded, strict=True)
        ),
        cap,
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


def _check_hook_card(
    template: TemplateSpec,
    policy: RenderPolicy,
    factors: list[PlanFactor],
) -> None:
    """The card's geometry, against the policy's bounds for a card.

    Its own bounds rather than the caption block's, because the two are set to
    different jobs: a caption is read while the speech it belongs to plays and
    a card is read at a glance in a feed, so the size that is right for one is
    small for the other. A template that asked for a caption-sized hook would
    pass the caption bounds and fail the thing the card is for.
    """
    spec = template.hook_card
    if spec is None:
        return

    bounds = policy.hook_card
    if not (bounds.min_font_size_ratio <= spec.font_size_ratio <= bounds.max_font_size_ratio):
        factors.append(
            PlanFactor(
                code="hook_card_font_outside_policy",
                label=f"A hook card font ratio of {spec.font_size_ratio} is out of bounds",
                impact=PlanImpact.REFUSAL,
                detail=(
                    f"The render policy allows {bounds.min_font_size_ratio} to "
                    f"{bounds.max_font_size_ratio} of the output height for the opening "
                    "card. Below that it is a caption nobody glances at; above it there "
                    "is no clip left underneath it."
                ),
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
    carries_subtitles: bool | None = None,
    #: Whether the clip has anything to caption. ``True`` by default so that
    #: every caller which does not read a transcript keeps the behaviour it
    #: had; the render path passes what it actually found. See the branch
    #: below - a template with captions on and a cut with no speech in it is
    #: the twin of footage that carries its own words, and takes the same
    #: answer.
    has_speech: bool = True,
    hook_card: str | None = None,
    clip_duration_s: Decimal | None = None,
    tile_band: TileBand | None = None,
    any_tiles: bool = False,
    #: What the fill actually zooms by, which is the template's number unless
    #: the text guard lowered it to keep a word whole. Defaulted so that every
    #: caller which has no opinion gets the template's, as they all did before
    #: the guard existed.
    fill_zoom: Decimal | None = None,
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

    fit, tiles = template.fit, tile_band

    if fit in (FitMode.STACK, FitMode.BLUR) and _already_upright(source, template):
        # **A source that is already at least as tall as the output needs no
        # composing at all**, and both fills actively damage it: the blur draws
        # it wider than the frame and crops the sides off, and the stack halves
        # a picture that was never two pictures. A plain crop is exact here - it
        # fills the frame and discards nothing, because there is nothing to
        # discard.
        #
        # Found by rendering an already-vertical source through the standard
        # template: it came out blown up with the top of a head cut off, and
        # nothing in the plan said anything was wrong.
        fit = FitMode.CROP
        factors.append(
            PlanFactor(
                code="source_already_upright",
                label="The source is already this tall; nothing was composed",
                impact=PlanImpact.DISCLOSURE,
                detail=(
                    "This template stacks or fills a wide source into a tall frame, and "
                    "this source is already at least as tall as the frame in proportion. "
                    "It is scaled to fit and nothing is cropped away sideways - composing "
                    "it would only take the edges off a picture that already fits."
                ),
            )
        )
    elif fit is FitMode.STACK and tiles is None and not any_tiles:
        # **Fallen back, not refused.** A span that turned out not to be a
        # two-shot is ordinary footage, and a blurred fill is what CROS has
        # always made of ordinary footage. Refusing would throw away a clip over
        # a composition it could not improve.
        fit = FitMode.BLUR
        factors.append(
            PlanFactor(
                code="no_two_shot_to_stack",
                label="Nothing to stack here; filled instead",
                impact=PlanImpact.ADJUSTMENT,
                detail=(
                    "This template stacks two people side by side into one above the "
                    "other, and this span is not two people side by side - a single "
                    "camera, a screen share or a full-frame graphic. It is filled the "
                    "usual way, which is what every clip did before stacking existed."
                ),
            )
        )
    ops.append(
        Reframe(
            width=template.width,
            height=template.height,
            fit=fit,
            background=template.background,
            zoom=template.fill_zoom if fill_zoom is None else fill_zoom,
            tiles=tiles if fit is FitMode.STACK else None,
        )
    )

    subtitled = source.carries_subtitles if carries_subtitles is None else carries_subtitles
    if template.captions.enabled and subtitled:
        # Left off rather than refused. The template is not wrong - it is right
        # about every other file it will ever be used on - and the clip is
        # perfectly publishable with the words the footage already carries.
        factors.append(
            PlanFactor(
                code="source_carries_subtitles",
                label="The footage has subtitles of its own; ours are left off",
                impact=PlanImpact.DISCLOSURE,
                detail=(
                    "Burning captions over material that already carries them puts two "
                    "sets of words on one frame - and the second set is a smaller, "
                    "differently-worded copy of the first, because it comes from a "
                    "transcript of the same speech rather than from the same person. "
                    "The template's other work is unaffected."
                ),
            )
        )
    elif template.captions.enabled and not has_speech:
        # **The twin of the branch above, and the one that was missing.** A cut
        # can land in a passage with no speech in it - a reaction, a sting, six
        # seconds between two sentences - and a moment is ranked on loudness and
        # faces, so silence is something the detector picks on purpose.
        #
        # Left off rather than refused, for the same reason: the template is
        # right about every other cut of the same file, and a clip of a silent
        # passage is publishable without words over it. Before this branch the
        # operation went into the plan, the caller had no cues to hand the
        # renderer, and the renderer refused a plan it was right to refuse -
        # which surfaced as an uncaught ProviderError leaving the clip at
        # MOMENT_DETECTED with nothing written on it, and a sweeper re-running
        # the same exception every tick.
        factors.append(
            PlanFactor(
                code="no_speech_to_caption",
                label="Nothing is said over this cut; captions are left off",
                impact=PlanImpact.DISCLOSURE,
                detail=(
                    "This template burns captions and the transcript has no words "
                    "inside the cut, so there is nothing to draw. The clip renders "
                    "without them. If the cut was meant to carry speech, the moment "
                    "is in the wrong place or the transcript is missing a passage - "
                    "both are answered by choosing another moment, not by editing "
                    "the template."
                ),
            )
        )
    elif template.captions.enabled:
        ops.append(_caption_op(template, policy, factors))

    _plan_hook_card(
        ops=ops,
        template=template,
        policy=policy,
        factors=factors,
        text=hook_card,
        clip_duration_s=clip_duration_s,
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


def _plan_hook_card(
    *,
    ops: list[RenderOp],
    template: TemplateSpec,
    policy: RenderPolicy,
    factors: list[PlanFactor],
    text: str | None,
    clip_duration_s: Decimal | None,
) -> None:
    """Put the opening card in the plan, or say why the clip goes without one.

    Three things can be true here and only one of them produces a card.

    **The template does not ask for one.** Nothing to say: a template with no
    ``hook_card`` block is a template that burns no card, which is a decision
    somebody took and not an omission worth a factor.

    **The template asks and the clip brought no words.** An ADJUSTMENT, not a
    refusal. The words are the clip's - they come from whoever chose the cuts -
    and a clip planned from a detected moment has never had them. The template
    is still right about every edited clip it will be used on, and a clip with
    no card is publishable; a clip that cannot be planned is not.

    **The words are longer than the window can carry.** A REFUSAL, and it is
    the one judgement call in this function. Shortening somebody's sentence to
    make it fit is a rewrite, not a fit, and the alternative - leaving the card
    up past the window - is a title card rather than a hook. Both of those
    silently produce something other than what was asked for, where a refusal
    changes no state and is fixed by writing a shorter hook.
    """
    spec = template.hook_card
    if spec is None:
        return

    hook = (text or "").strip()
    if not hook:
        factors.append(
            PlanFactor(
                code="no_hook_card_text",
                label="The template burns an opening card and this clip has no hook line",
                impact=PlanImpact.ADJUSTMENT,
                detail=(
                    "A hook card's words are the clip's, not the template's - a fixed "
                    "hook would be the same promise on every clip, which is the one "
                    "thing a hook may not be. This clip was planned without them, so "
                    "the card is left off and everything else the template asks for "
                    "still happens."
                ),
            )
        )
        return

    bounds = policy.hook_card
    if len(hook) > bounds.max_characters:
        factors.append(
            PlanFactor(
                code="hook_card_too_long",
                label=f"The hook is {len(hook)} characters and {bounds.max_characters} fit",
                impact=PlanImpact.REFUSAL,
                detail=(
                    f"At {bounds.characters_per_second} characters a second this hook "
                    f"needs {len(hook) / bounds.characters_per_second:.1f}s to read and "
                    f"the card may stay {bounds.max_seconds}s. Cutting it down is a "
                    "rewrite of somebody's sentence and leaving it up longer makes it a "
                    "title card, so neither is done here: write a shorter hook."
                ),
            )
        )
        return

    seconds = quantize_time(bounds.seconds_for(hook))
    if clip_duration_s is not None and seconds >= clip_duration_s:
        factors.append(
            PlanFactor(
                code="hook_card_outlasts_the_clip",
                label=f"The card runs {seconds}s of a {clip_duration_s}s clip",
                impact=PlanImpact.REFUSAL,
                detail=(
                    "A card still on screen when the clip ends is a title card, not a "
                    "hook: nothing is left for it to have hooked the viewer into. "
                    "Either the hook is shorter or the clip is longer."
                ),
            )
        )
        return

    ops.append(
        BurnHookCard(
            text=hook,
            end_s=seconds,
            position=spec.position,
            font_size_ratio=spec.font_size_ratio,
            box_colour=spec.box_colour,
            text_colour=spec.text_colour,
        )
    )


# =============================================================================
# Disclosures
# =============================================================================


def _disclose(
    source: SourceMedia,
    template: TemplateSpec,
    constraints: ContentConstraints | None,
    factors: list[PlanFactor],
    *,
    fill_zoom: Decimal | None = None,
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
    elif template.fit is FitMode.BLUR:
        _disclose_fill(source, template, factors, fill_zoom=fill_zoom)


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


def _disclose_fill(
    source: SourceMedia,
    template: TemplateSpec,
    factors: list[PlanFactor],
    *,
    fill_zoom: Decimal | None = None,
) -> None:
    """Say how much of the frame the picture actually occupies, and what it cost.

    A blurred fill loses nothing and can still waste most of a phone screen: a
    16:9 recording drawn edge to edge in a 9:16 frame is 607 of 1920 pixels, so
    two thirds of what a viewer sees is the blurred copy of the third that
    matters. That is invisible to QC - the frame is exactly the size that was
    planned - and it was the first thing the operator said about the output.

    Both numbers are reported because they move against each other: zooming in
    fills the screen by discarding source width, and which trade is right
    depends on the footage, which is a judgement and belongs on the card rather
    than in this function.
    """
    assert source.width is not None and source.height is not None  # geometry_known
    # The zoom that will be *rendered*, which is the template's unless the text
    # guard lowered it. Describing the template's number after capping it would
    # put a figure in the record that no frame of the output has.
    zoom = template.fill_zoom if fill_zoom is None else fill_zoom
    drawn_width = Decimal(template.width) * zoom
    drawn_height = drawn_width * Decimal(source.height) / Decimal(source.width)
    filled = min(Decimal(1), drawn_height / Decimal(template.height)) * 100
    kept = min(Decimal(1), Decimal(template.width) / drawn_width) * 100

    # **Both numbers in the label, not only in the detail.** The card shows
    # labels; the detail is read by somebody who has already decided to look.
    # A fill that keeps 74% of the width cut the left edge off a slide - the
    # title read "AXIMUM OVERALL LOSS" - while the label said only that the
    # picture filled 43% of the frame, which sounds like a framing choice
    # rather than a word missing. The loss is the half that can break a clip,
    # so it is the half that has to be legible at a glance.
    lost_width = (Decimal(100) - kept).quantize(Decimal("1"))
    label = f"The picture fills {filled.quantize(Decimal('1'))}% of the frame"
    if lost_width > 0:
        label += f", and {lost_width}% of its width is cut off"
    else:
        label += "; the rest is the blurred copy"

    factors.append(
        PlanFactor(
            code="fill_leaves_blur",
            label=label,
            impact=PlanImpact.DISCLOSURE,
            detail=(
                f"{source.width}x{source.height} drawn at {zoom}x into "
                f"{template.width}x{template.height}, keeping "
                f"{kept.quantize(Decimal('1'))}% of the source width. Filling more of "
                "the screen means discarding more of the sides; nothing here decides "
                "which of the two matters for this footage."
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
