"""The clip pipeline (SPEC 24, SPEC 25).

Two steps carry a detected moment to something a human can approve::

    MOMENT_DETECTED -> CLIP_GENERATED -> QC_PENDING -> VIDEO_REVIEW_REQUIRED
                                                    -> QC_FAILED

``generate_clip`` plans and renders; ``qc_clip`` measures what came out and
compares it with what was planned. M6 takes over at ``VIDEO_REVIEW_REQUIRED``,
which is a state only a person leaves.

The shapes are the asset pipeline's, for the asset pipeline's reasons.

**The plan is written down before the render runs.** A crash between the two
leaves a clip in ``MOMENT_DETECTED`` carrying the plan it was trying to execute,
which is something an operator can read. The alternative - discovering the plan
by re-running the planner later - would produce whatever today's policy says
rather than what that render was actually attempting.

**QC checks the plan that ran, not a fresh one.** ``clips.render_plan`` is read
back and rebuilt for the check. Re-planning would compare the file against a
plan nothing ever executed, and it would do so most misleadingly exactly when
somebody had just edited the render policy.

**Judging is two transitions, not one.** The clip moves into ``QC_PENDING``
before anything is measured, so a crash mid-check leaves a state that says a
check was underway rather than one that claims the clip was never examined.

**Providers are declared, never defaulted.** As in ``asset_tasks``, leaving the
renderer unset makes the step refuse rather than fall back to something that
would produce a file nobody asked for.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any, Final

from sqlalchemy.orm import Session

from cros.core.clock import Clock, SystemClock
from cros.core.content.action import WORDS_PER_SECOND_FLOOR
from cros.core.content.cutting import DEFAULT_PIECES, CutPlan, plan_cut
from cros.core.content.models import quantize_time
from cros.core.domain.enums import AssetState, ClipState, ContentType
from cros.core.domain.events import Actor, EventType
from cros.core.domain.rules_spec import ContentConstraints
from cros.core.economics.budget import BudgetVerdict, check_render_budget
from cros.core.errors import AgentOfflineError, CrosError
from cros.core.logging import get_logger
from cros.core.policies import (
    EconomicPolicy,
    RenderPolicy,
    load_economic_policy,
    load_render_policy,
)
from cros.core.ports.loudness import LoudnessProbe
from cros.core.ports.salience import SalienceRequest, SalienceScanner
from cros.core.ports.textscan import TextScanner, TextScanRequest
from cros.core.ports.transcription import TranscriptSegment, TranscriptWord
from cros.core.ports.usage import Money
from cros.core.ports.video import RenderRequest, VideoRenderer
from cros.core.render import (
    AssemblyPiece,
    BurnCaptions,
    CaptionCue,
    CaptionStyle,
    CueWord,
    FramePoint,
    PlanFactor,
    PlanImpact,
    PlanResult,
    SourceMedia,
    Span,
    TemplateSpec,
    ZoomPoint,
    check_clip,
    plan_assembly,
    plan_clip,
    plan_from_payload,
    retime,
)
from cros.core.render.dynamics import ZoomRules, plan_zoom
from cros.core.render.framing import FramingRules, crop_window_ratio, plan_path
from cros.core.render.originality import assess as assess_originality
from cros.core.render.textguard import TextRun
from cros.infrastructure.postgres.assets import asset_store
from cros.infrastructure.postgres.campaign_rules import campaign_rules_store
from cros.infrastructure.postgres.clips import clip_store
from cros.infrastructure.postgres.costs import cost_store
from cros.infrastructure.postgres.models import Asset, Campaign, Clip, Moment
from cros.infrastructure.postgres.moments import moment_store
from cros.infrastructure.postgres.session import session_scope
from cros.infrastructure.postgres.templates import template_store
from cros.infrastructure.postgres.transcripts import transcript_store
from cros.infrastructure.postgres.transitions import transition_service
from cros.infrastructure.workers.celery_app import celery_app
from cros.infrastructure.workers.guards import critical_task

logger = get_logger(__name__)

_SYSTEM = Actor.system("clip_pipeline")

#: Where rendered clips live in the bucket.
STORAGE_PREFIX: Final[str] = "clips"


# =============================================================================
# Provider wiring
# =============================================================================

_renderer: VideoRenderer | None = None
_scanner: SalienceScanner | None = None
_loudness: LoudnessProbe | None = None
_text: TextScanner | None = None
_clock: Clock = SystemClock()


def configure_clips(
    *,
    renderer: VideoRenderer | None = None,
    scanner: SalienceScanner | None = None,
    loudness: LoudnessProbe | None = None,
    text: TextScanner | None = None,
    clock: Clock | None = None,
) -> None:
    """Inject the providers the clip pipeline runs against.

    ``scanner``, ``loudness`` and ``text`` are the three that may legitimately
    stay unwired. Every other provider here is something without which no clip
    exists; these two measure the picture and the sound so the crop can be
    placed and the frame can push in, and a pipeline without either produces
    the centred, still clip it always did. So there is no ``_require_scanner``
    and no ``_require_loudness``, and that asymmetry is deliberate rather than
    an oversight - it is what lets a deployment adopt either feature by wiring
    an adapter rather than by changing how clips are made.
    """
    global _renderer, _scanner, _loudness, _text, _clock
    if renderer is not None:
        _renderer = renderer
    if scanner is not None:
        _scanner = scanner
    if loudness is not None:
        _loudness = loudness
    if text is not None:
        _text = text
    if clock is not None:
        _clock = clock


def reset_clips() -> None:
    """Unwire everything, so the pipeline refuses to run. Tests and shutdown."""
    global _renderer, _scanner, _loudness, _text, _clock
    _renderer = None
    _scanner = None
    _loudness = None
    _text = None
    _clock = SystemClock()


def _require_renderer() -> VideoRenderer:
    if _renderer is None:
        raise CrosError(
            "No video renderer is configured",
            remediation=(
                "call configure_clips(renderer=...) during start-up; there is no "
                "default, because a default would produce a file nobody specified"
            ),
        )
    return _renderer


# =============================================================================
# 1. Create
# =============================================================================


def create_clip(
    moment_id: uuid.UUID,
    *,
    template_name: str,
    template_version: int | None = None,
    parent_clip_id: uuid.UUID | None = None,
) -> uuid.UUID:
    """Create a clip row for one moment under one template, and return its id.

    Not guarded by the kill switch: naming what should be cut costs nothing and
    touches nothing. What the switch stops is :func:`generate_clip`, which is
    the step that encodes.

    A moment already cut by this template under this renderer returns the clip
    that exists rather than a second one. Regenerating deliberately - a variant
    after a rejection - passes ``parent_clip_id`` and is never deduplicated
    against the clip it replaces.
    """
    policy = load_render_policy()
    with session_scope() as session:
        moment = _moment(session, moment_id)
        asset = asset_store.get(session, moment.asset_id)
        template = template_store.by_name(session, template_name, version=template_version)
        spec = template_store.spec_of(template)

        if parent_clip_id is None:
            existing = clip_store.find_existing(
                session,
                moment_id=moment_id,
                template_id=template.id,
                renderer_version=policy.renderer_version,
            )
            if existing is not None:
                logger.info(
                    "create_clip.exists",
                    clip_id=str(existing.id),
                    moment_id=str(moment_id),
                    template=f"{template.name} v{template.version}",
                )
                return existing.id

        clip = clip_store.create(
            session,
            content_type=spec.content_type,
            campaign_id=asset.campaign_id,
            asset_id=asset.id,
            moment_id=moment_id,
            template_id=template.id,
            parent_clip_id=parent_clip_id,
            renderer_version=policy.renderer_version,
            reason=(
                f"From {moment.reason or 'a detected moment'} under "
                f"{template.name} v{template.version}."
            ),
        )
        logger.info(
            "clip.created",
            clip_id=str(clip.id),
            moment_id=str(moment_id),
            template=f"{template.name} v{template.version}",
        )
        return clip.id


def create_assembly(
    moment_ids: Sequence[uuid.UUID],
    *,
    template_name: str,
    template_version: int | None = None,
    piece_seconds: int | None = None,
    parent_clip_id: uuid.UUID | None = None,
) -> uuid.UUID:
    """Create a clip edited from several moments, and return its id.

    The multi-piece counterpart to :func:`create_clip`. The moments play in the
    order given - the caller's ordering is an editorial decision and nothing
    here re-sorts it - and they may come from different assets, which is the
    point: a clip that cuts between two speakers is the thing a brief means by
    "rearranged shots".

    **Never deduplicated against an existing clip.** ``find_existing`` matches
    on one moment, one template and one renderer, and the same three moments in
    a different order are a different clip. Asking for an edit is asking for
    this edit.
    """
    if len(moment_ids) < 2:
        raise CrosError(
            "an edited clip is cut from at least two moments",
            remediation="pass more moments, or use create_clip for a single span",
            moments=len(moment_ids),
        )

    policy = load_render_policy()
    with session_scope() as session:
        moments = [_moment(session, moment_id) for moment_id in moment_ids]
        first = moments[0]
        asset = asset_store.get(session, first.asset_id)
        template = template_store.by_name(session, template_name, version=template_version)
        spec = template_store.spec_of(template)

        # The *spans*, not just the moment ids. A moment is 20-60s because the
        # detector looks for a self-contained passage; a piece of an edit is a
        # few seconds because six of them have to fit inside one post. Storing
        # the span makes the clip say what it is actually made of, and lets the
        # same moment appear twice at different lengths.
        pieces: list[dict[str, str]] = []
        for moment in moments:
            start = quantize_time(Decimal(str(moment.start_s)))
            end = quantize_time(Decimal(str(moment.end_s)))
            if piece_seconds is not None:
                # From the moment's own start, which is where the detector found
                # a pause - so the piece opens on a sentence rather than inside
                # one. Trimming from the end instead would open mid-word.
                end = min(end, quantize_time(start + Decimal(piece_seconds)))
            pieces.append(
                {
                    "moment_id": str(moment.id),
                    "start_s": str(start),
                    "end_s": str(end),
                    # What the Montage page shows beside each cut: the index's
                    # own reason for ranking it, and the words it plays.
                    "role": "HOOK" if not pieces else "SUBSTANCE",
                    "why": moment.reason or "",
                    "text": moment.transcript_excerpt or "",
                }
            )

        assets = {moment.asset_id for moment in moments}
        clip = clip_store.create(
            session,
            content_type=spec.content_type,
            campaign_id=asset.campaign_id,
            asset_id=asset.id,
            # The first piece, so de-duplication, QC and the audit trail all go
            # on referring to something real. The list below says the rest.
            moment_id=first.id,
            assembled_from=pieces,
            template_id=template.id,
            parent_clip_id=parent_clip_id,
            renderer_version=policy.renderer_version,
            reason=(
                f"Edited from {len(moments)} moments across {len(assets)} source(s) "
                f"under {template.name} v{template.version}."
            ),
        )
        logger.info(
            "clip.assembly_created",
            clip_id=str(clip.id),
            pieces=len(moments),
            sources=len(assets),
            template=f"{template.name} v{template.version}",
        )
        return clip.id


def cut_plan_for(session: Session, asset: Asset) -> CutPlan:
    """What an automatic cut of this asset would be, or why there is none.

    Reads the rows and asks :func:`plan_cut`, which is pure. Writes nothing, so
    it is safe to ask from anywhere - and the montage page does, because a page
    offering "Cut it into clips" on an asset the planner would refuse is a
    button that queues a task to be told no. Asking the same planner the worker
    asks is the only version of that check that cannot drift from it; a second
    predicate beside it would be a second opinion.
    """
    moments = moment_store.for_asset(session, asset.id, limit=DEFAULT_PIECES)
    existing = clip_store.for_asset(session, asset.id)

    # The campaign's own choice, kept in ``extra`` rather than in a column
    # of its own: it is a preference an operator sets and changes, not a
    # fact the machine derives, and it belongs to the campaign rather than
    # to any of its assets.
    # The asset's own answer first: it is the more specific of the two, and
    # it is how somebody who pasted a link and a word said what they meant.
    # The campaign's is the standing answer for everything under it.
    chosen_template: str | None = (asset.extra or {}).get("clip_template")
    if chosen_template is None and asset.campaign_id is not None:
        campaign = session.get(Campaign, asset.campaign_id)
        if campaign is not None and campaign.extra:
            chosen_template = campaign.extra.get("clip_template")
    # Every active template, not the ones matching a content type: an asset
    # row carries no content type, and the template is what decides one.
    available = tuple(
        dict.fromkeys(row.name for row in template_store.all(session, active_only=True))
    )

    gate = load_render_policy().originality
    brief = _constraints_for(session, asset)
    return plan_cut(
        ranked_moment_ids=tuple(str(moment.id) for moment in moments),
        ranked_starts=tuple(Decimal(str(moment.start_s)) for moment in moments),
        ranked_ends=tuple(Decimal(str(moment.end_s)) for moment in moments),
        campaign_template=chosen_template,
        available_templates=available,
        already_cut=len(existing),
        min_pieces=gate.min_passages,
        max_share=gate.max_straight_share,
        open_on_best=_spoken(session, asset),
        min_total_s=_seconds(brief.min_duration_s) if brief else None,
        max_total_s=_seconds(brief.max_duration_s) if brief else None,
    )


def _seconds(value: int | None) -> Decimal | None:
    return Decimal(value) if value is not None else None


def _spoken(session: Session, asset: Asset) -> bool:
    """Whether somebody talks through this asset, by the detector's own measure.

    The same words-per-second floor that chose the transcript detector over the
    sound one, so a source whose index is its strong spoken moments opens on
    the best of them, and gameplay keeps playing in the order it happened.
    """
    row = transcript_store.current(session, asset.id)
    if row is None:
        return False
    segments = transcript_store.transcript_of(row).segments
    words = sum(len(segment.text.split()) for segment in segments)
    ends = [segment.end_s for segment in segments]
    runtime = Decimal(str(max([asset.duration_s or 0.0, *ends])))
    return runtime > 0 and Decimal(words) / runtime >= WORDS_PER_SECOND_FLOOR


def cut_asset(asset_id: uuid.UUID) -> dict[str, Any]:
    """INDEXED asset -> one clip, chosen without asking anybody.

    The step that was missing between the asset pipeline and the clip one. An
    asset reached ``INDEXED`` and stopped; ``MOMENT_DETECTED`` was a state only
    a typed command could produce, so every automatic step after it was
    unreachable and the bot made no videos on its own.

    **It refuses far more often than it cuts, and says why in a sentence.** No
    template chosen for the campaign, an asset already cut, too few moments -
    each returns a refusal the sweeper records and the operator reads, rather
    than a clip nobody asked for. The judgement is in
    :mod:`cros.core.content.cutting`, which is pure; this reads the rows and
    writes the clip.

    **The asset is not moved.** ``INDEXED`` is where an asset lives once it has
    been indexed, and there is no state for "indexed and cut" - so the guard
    against cutting it twice is that this refuses when a clip already exists,
    not that the asset went somewhere else.
    """
    with session_scope() as session:
        asset = asset_store.get(session, asset_id)
        if asset.state != AssetState.INDEXED.value:
            raise CrosError(
                "an asset is cut once it is indexed, and this one is not",
                entity_type="asset",
                entity_id=str(asset_id),
                expected=AssetState.INDEXED.value,
                actual=asset.state,
            )
        plan = cut_plan_for(session, asset)

    if not plan.can_cut:
        logger.info("clip.not_cut", asset_id=str(asset_id), why=plan.refusal)
        return {"asset_id": str(asset_id), "cut": False, "why": plan.refusal}

    clip_id = create_assembly(
        [uuid.UUID(moment_id) for moment_id in plan.moment_ids],
        template_name=plan.template_name,
    )
    logger.info(
        "clip.cut_automatically",
        asset_id=str(asset_id),
        clip_id=str(clip_id),
        template=plan.template_name,
        pieces=len(plan.moment_ids),
    )
    return {
        "asset_id": str(asset_id),
        "cut": True,
        "clip_id": str(clip_id),
        "template": plan.template_name,
        "pieces": len(plan.moment_ids),
    }


# =============================================================================
# 2. Generate
# =============================================================================


def generate_clip(clip_id: uuid.UUID) -> dict[str, Any]:
    """MOMENT_DETECTED -> CLIP_GENERATED, or a refusal that changes no state.

    A refused plan is not a failed clip. The clip machine has no failure state
    before QC, and deliberately: "the brief forbids editing" and "this template
    is 16:9 and the brief wants 9:16" are answers about the *template*, fixed by
    choosing another one and re-driving this clip - not by throwing it away.
    """
    renderer = _require_renderer()
    scanner = _scanner
    loudness = _loudness
    text = _text
    policy = load_render_policy()

    with session_scope() as session:
        clip = clip_store.get(session, clip_id)
        _require_clip_state(clip, ClipState.MOMENT_DETECTED)
        inputs = _gather(session, clip)

    # Outside the transaction: probing and encoding, neither holding a lock.
    source = _measure_source(renderer, inputs.source)
    if inputs.pieces:
        # Each piece is probed, not just the first: an edit joins files that
        # were shot differently, and a plan made against one file's geometry
        # would be a plan made against a guess for all the others.
        measured = tuple(
            _followed(
                replace(piece, source=_measure_source(renderer, piece.source)),
                template=inputs.spec,
                scanner=scanner,
                loudness=loudness,
                policy=policy,
                # This piece's own file's words. Zipped rather than indexed off
                # the piece, because a piece does not know which asset it came
                # from - only which file - and two pieces of an edit routinely
                # share neither.
                words=piece_words,
            )
            for piece, piece_words in zip(
                inputs.pieces,
                inputs.piece_words or ((),) * len(inputs.pieces),
                strict=True,
            )
        )
        result = plan_assembly(
            pieces=measured,
            # Pooled across every span of every piece, because one fill zoom is
            # set for the whole plan and the thing that may lower it therefore
            # has to be everything the clip will show.
            text_runs=tuple(
                run
                for piece in measured
                for span in piece.spans
                for run in _text_runs_for(
                    piece.source, span=span, template=inputs.spec, text=text, policy=policy
                )
            ),
            template=inputs.spec,
            template_name=inputs.template_name,
            template_version=inputs.template_version,
            constraints=inputs.constraints,
            policy=policy,
            now=_clock.now(),
            hook_card=inputs.hook_card,
            # What the transcript has inside the cuts, read before the plan is
            # made. A caption operation the caller cannot supply cues for is a
            # plan the renderer is right to refuse, so the planner is told the
            # one fact that settles it rather than finding out downstream.
            has_speech=bool(inputs.captions),
        )
    else:
        result = plan_clip(
            crop_path=(
                _crop_path_for(
                    source,
                    span=inputs.span,
                    template=inputs.spec,
                    scanner=scanner,
                    policy=policy,
                )
                if inputs.span is not None
                else ()
            ),
            zoom_path=(
                _zoom_path_for(
                    source,
                    span=inputs.span,
                    loudness=loudness,
                    policy=policy,
                    words=inputs.words,
                )
                if inputs.span is not None
                else ()
            ),
            text_runs=(
                _text_runs_for(
                    source,
                    span=inputs.span,
                    template=inputs.spec,
                    text=text,
                    policy=policy,
                )
                if inputs.span is not None
                else ()
            ),
            span=inputs.span,
            source=source,
            template=inputs.spec,
            template_name=inputs.template_name,
            template_version=inputs.template_version,
            constraints=inputs.constraints,
            policy=policy,
            now=_clock.now(),
            hook_card=inputs.hook_card,
            has_speech=bool(inputs.captions),
        )

    if result.plan is None:
        return _refuse(clip_id, result, source)

    # Before the encode, not after it. The ceilings have existed since M2 and
    # only scoring respected them; this is the render path finally asking the
    # same question, at the one moment where the answer can still prevent the
    # spend rather than explain it.
    verdict = _budget_verdict(result.plan.content_type)
    if not verdict.allowed:
        return _refuse_over_budget(clip_id, result, verdict)

    output_key = f"{STORAGE_PREFIX}/{clip_id}/clip.mp4"
    # Held separately from ``result``, which is rebound just below: the plan is
    # what gets rendered and is already known not to be None, and the rebinding
    # only adds a factor to the record beside it.
    plan = result.plan
    cues = inputs.captions if plan.has("burn_captions") else ()
    result = _disclose_still_captions(result, cues)
    call = renderer.render(
        RenderRequest(
            plan=plan,
            output_key=output_key,
            captions=cues,
            metadata={"clip_id": str(clip_id), "asset_id": str(inputs.asset_id)},
        )
    )
    rendered = call.result

    with session_scope() as session:
        clip = clip_store.get(session, clip_id)
        clip_store.record_plan(
            session,
            clip,
            plan_payload=result.payload(),
            renderer_version=plan.renderer_version,
        )
        clip_store.record_rendered(
            session,
            clip,
            storage_key=rendered.storage_key,
            checksum=rendered.checksum_sha256,
            size_bytes=rendered.probe.size_bytes,
            duration_s=float(rendered.probe.duration_s),
            width=rendered.probe.width,
            height=rendered.probe.height,
        )
        cost_store.record(
            session,
            call.usage,
            clip_id=clip_id,
            campaign_id=clip.campaign_id,
            fallback_identity={"clip": clip_id, "purpose": "render"},
        )
        transition_service.transition(
            session,
            entity_type="clip",
            entity_id=clip_id,
            to_state=ClipState.CLIP_GENERATED,
            expected_from=ClipState.MOMENT_DETECTED,
            actor=Actor.provider(renderer.renderer_id),
            reason=result.explain(),
            event_type=EventType.CLIP_GENERATED,
            policy_version=result.policy_version,
            output={
                "storage_key": rendered.storage_key,
                "checksum_sha256": rendered.checksum_sha256,
                "size_bytes": rendered.probe.size_bytes,
                "duration_s": str(rendered.probe.duration_s),
                "frame": f"{rendered.probe.width}x{rendered.probe.height}",
                "plan": result.payload(),
            },
        )

    logger.info(
        "clip.generated",
        clip_id=str(clip_id),
        storage_key=rendered.storage_key,
        duration_s=str(rendered.probe.duration_s),
        size_bytes=rendered.probe.size_bytes,
    )
    return {
        "clip_id": str(clip_id),
        "state": ClipState.CLIP_GENERATED.value,
        "storage_key": rendered.storage_key,
        "duration_s": str(rendered.probe.duration_s),
    }


def preview_plan(clip_id: uuid.UUID) -> PlanResult:
    """Plan a clip and write nothing.

    A genuine preview, not an approximation of one: the planner is pure, so the
    same inputs through the same policy produce exactly the plan a render would
    execute. It is what a template change should be checked against before
    anything is encoded - it costs a probe, where a render costs minutes.
    """
    renderer = _require_renderer()
    policy = load_render_policy()
    with session_scope() as session:
        inputs = _gather(session, clip_store.get(session, clip_id))
    return plan_clip(
        span=inputs.span,
        source=_measure_source(renderer, inputs.source),
        template=inputs.spec,
        template_name=inputs.template_name,
        template_version=inputs.template_version,
        constraints=inputs.constraints,
        policy=policy,
        now=_clock.now(),
        hook_card=inputs.hook_card,
        # Same fact as the render path's, so a preview shows the plan that would
        # actually be rendered rather than one with a caption operation on it.
        has_speech=bool(inputs.captions),
    )


# =============================================================================
# 3. QC
# =============================================================================


def qc_clip(clip_id: uuid.UUID) -> dict[str, Any]:
    """CLIP_GENERATED -> QC_PENDING -> VIDEO_REVIEW_REQUIRED, or -> QC_FAILED.

    ``QC_FAILED`` is terminal (SPEC 25): a failed clip is never revived, and
    producing another one means rendering a new clip from the same moment. That
    is why the checks are narrow enough to fail only when the renderer did not
    do what it was told.
    """
    renderer = _require_renderer()
    policy = load_render_policy()

    with session_scope() as session:
        clip = clip_store.get(session, clip_id)
        _require_clip_state(clip, ClipState.CLIP_GENERATED)
        if not clip.storage_key or not clip.render_plan:
            raise CrosError(
                "clip is CLIP_GENERATED but carries no file or no plan",
                entity_type="clip",
                entity_id=str(clip_id),
                remediation="re-render it; there is nothing here to check",
            )
        storage_key = clip.storage_key
        plan_payload = dict(clip.render_plan)
        transition_service.transition(
            session,
            entity_type="clip",
            entity_id=clip_id,
            to_state=ClipState.QC_PENDING,
            expected_from=ClipState.CLIP_GENERATED,
            actor=_SYSTEM,
            reason="Checking the file against the plan it was rendered from.",
        )

    try:
        plan = plan_from_payload(plan_payload["plan"])
    except (KeyError, TypeError, ValueError) as exc:
        raise CrosError(
            "the stored render plan cannot be read back, so nothing can be checked against it",
            entity_type="clip",
            entity_id=str(clip_id),
            detail=str(exc),
        ) from exc

    probe = renderer.probe(storage_key).result
    report = check_clip(plan=plan, probe=probe, policy=policy, now=_clock.now())

    # Recorded beside QC rather than inside it: QC fails only when the renderer
    # did not do what it was told, and an unoriginal clip is exactly what it was
    # told. The verdict is enforced where a person would let it out - see
    # approve_clip.
    originality = assess_originality(plan.cuts, policy.originality)

    with session_scope() as session:
        clip = clip_store.get(session, clip_id)
        clip_store.record_qc(
            session, clip, {**report.payload(), "originality": originality.payload()}
        )
        transition_service.transition(
            session,
            entity_type="clip",
            entity_id=clip_id,
            to_state=(ClipState.VIDEO_REVIEW_REQUIRED if report.passed else ClipState.QC_FAILED),
            expected_from=ClipState.QC_PENDING,
            actor=_SYSTEM,
            reason=report.explain(),
            event_type=EventType.QC_PASSED if report.passed else EventType.QC_FAILED,
            policy_version=report.policy_version,
            output=report.payload(),
        )

    logger.info(
        "clip.checked",
        clip_id=str(clip_id),
        passed=report.passed,
        failed=[check.code for check in report.failures],
    )
    return {
        "clip_id": str(clip_id),
        "state": (
            ClipState.VIDEO_REVIEW_REQUIRED.value if report.passed else ClipState.QC_FAILED.value
        ),
        "passed": report.passed,
        "failed": [check.code for check in report.failures],
    }


# =============================================================================
# The human's decision
#
# ``VIDEO_REVIEW_REQUIRED`` is the one clip state no machine may leave, and
# these are the two ways out of it. They live here rather than in the CLI for
# the reason every other transition does: a transport that could decide would
# be a second place the rules live, and the next transport - a Telegram clip
# card, whenever M5 is re-opened for one - has to reach the same two functions
# rather than reimplement them.
#
# **Approval does not publish.** It moves the clip to ``HUMAN_APPROVED`` and
# stops. ``HUMAN_APPROVED -> PUBLISH_PENDING`` is M6's, and it is deliberately
# absent from ``CLIP_STEPS`` so that no walk carries a clip past the approval
# into a publisher that does not exist yet.
# =============================================================================


def approve_clip(clip_id: uuid.UUID, *, reason: str | None = None, actor: Actor) -> dict[str, Any]:
    """VIDEO_REVIEW_REQUIRED -> HUMAN_APPROVED. A person watched it.

    ``reason`` is optional here and mandatory in :func:`reject_clip`, and the
    asymmetry is deliberate rather than an oversight. Approval is the outcome a
    button would express with no free text at all - the campaign vocabulary
    records a fixed "Approved by the operator." - so demanding prose on the
    happy path buys nothing. A rejection is terminal, and a terminal decision
    with no recorded reason cannot be acted on afterwards.
    """
    with session_scope() as session:
        clip = clip_store.get(session, clip_id)
        _require_clip_state(clip, ClipState.VIDEO_REVIEW_REQUIRED)
        _require_original(clip)
        transition_service.transition(
            session,
            entity_type="clip",
            entity_id=clip_id,
            to_state=ClipState.HUMAN_APPROVED,
            expected_from=ClipState.VIDEO_REVIEW_REQUIRED,
            actor=actor,
            reason=reason or "Approved by the operator after watching it.",
            event_type=EventType.VIDEO_APPROVED,
            output={"decision": "approved"},
        )

    logger.info("clip.approved", clip_id=str(clip_id), actor=actor.render())
    return {
        "clip_id": str(clip_id),
        "state": ClipState.HUMAN_APPROVED.value,
        "decision": "approved",
    }


def _require_original(clip: Clip) -> None:
    """Refuse to approve a clip that is the source played straight.

    TikTok struck the account on 2026-10-31 for unoriginal content, and every
    struck clip had been approved by a person who watched it - so watching is
    not the protection. A clip with no originality verdict at all (checked
    before the gate existed) is refused too: an unknown is not a pass.
    """
    verdict = (clip.qc_report or {}).get("originality")
    if not isinstance(verdict, dict):
        raise CrosError(
            "this clip was never checked for originality, so it cannot be approved",
            entity_type="clip",
            entity_id=str(clip.id),
            remediation="reject it and render a new edit; the new one is checked at QC",
        )
    if not verdict.get("passed"):
        raise CrosError(
            "this clip is the source played straight and TikTok strikes that as "
            "unoriginal content: " + "; ".join(str(f) for f in verdict.get("failures", [])),
            entity_type="clip",
            entity_id=str(clip.id),
            remediation=(
                "reject it and render a new edit from several short passages, "
                "rearranged, none of them a long stretch of the source"
            ),
        )


def reject_clip(clip_id: uuid.UUID, *, reason: str, actor: Actor) -> dict[str, Any]:
    """VIDEO_REVIEW_REQUIRED -> HUMAN_REJECTED. Terminal, structurally (SPEC 25).

    ``HUMAN_REJECTED`` has no outgoing transitions, so no retry, replay or race
    can walk this clip into ``PUBLISHED``. Making another attempt means creating
    a *new* clip with ``--parent``, which is why the reason matters: it is the
    only record of what was wrong with the one being replaced.
    """
    if not reason.strip():
        raise CrosError(
            "a rejection needs a reason; it is terminal and nothing else records why",
            entity_type="clip",
            entity_id=str(clip_id),
        )

    with session_scope() as session:
        clip = clip_store.get(session, clip_id)
        _require_clip_state(clip, ClipState.VIDEO_REVIEW_REQUIRED)
        transition_service.transition(
            session,
            entity_type="clip",
            entity_id=clip_id,
            to_state=ClipState.HUMAN_REJECTED,
            expected_from=ClipState.VIDEO_REVIEW_REQUIRED,
            actor=actor,
            reason=reason,
            event_type=EventType.VIDEO_REJECTED,
            output={"decision": "rejected"},
        )

    logger.info("clip.rejected", clip_id=str(clip_id), actor=actor.render())
    return {
        "clip_id": str(clip_id),
        "state": ClipState.HUMAN_REJECTED.value,
        "decision": "rejected",
    }


# =============================================================================
# Gathering what a plan needs
# =============================================================================


@dataclass(frozen=True, slots=True)
class _Inputs:
    """Everything read out of the database in one transaction.

    Gathered in one go and then let go of: the plan and the render happen with
    no session open, so nothing below holds a row or a lock while FFmpeg runs.
    """

    asset_id: uuid.UUID
    source: SourceMedia
    span: Span | None
    spec: TemplateSpec
    template_name: str
    template_version: int
    constraints: ContentConstraints | None
    captions: tuple[CaptionCue, ...]
    #: Every word of the source's transcript, on the source's clock. Read here
    #: rather than in the planner because this is the one place with a session
    #: open, and carried separately from ``captions`` because those are re-timed
    #: onto the clip and a punch-in is placed against the *source*.
    words: tuple[TranscriptWord, ...] = ()
    #: The same, per piece and in the same order as ``pieces``.
    piece_words: tuple[tuple[TranscriptWord, ...], ...] = ()
    #: The pieces of an edited clip, in playing order, when there are several.
    #: Empty for an ordinary trim, which ``source`` and ``span`` describe.
    pieces: tuple[AssemblyPiece, ...] = ()
    #: The line burned over the opening seconds, when somebody wrote one. The
    #: only input to a plan that belongs to the clip rather than to the asset,
    #: the template or the brief.
    hook_card: str | None = None


def _gather(session: Session, clip: Clip) -> _Inputs:
    if clip.asset_id is None or clip.template_id is None:
        raise CrosError(
            "clip has no asset or no template, so nothing can be planned",
            entity_type="clip",
            entity_id=str(clip.id),
        )
    asset = asset_store.get(session, clip.asset_id)
    if not asset.storage_key:
        raise CrosError(
            "the asset behind this clip was never stored",
            entity_type="clip",
            entity_id=str(clip.id),
            asset_id=str(asset.id),
        )
    template = template_store.get(session, clip.template_id)
    spec = template_store.spec_of(template)

    span: Span | None = None
    if clip.moment_id is not None:
        moment = _moment(session, clip.moment_id)
        # Back to exact milliseconds at the same boundary M3 converted them at:
        # the column is double precision, and the plan, the audit payload and
        # the FFmpeg seek should all read the value the detector chose.
        span = Span(
            start_s=quantize_time(Decimal(str(moment.start_s))),
            end_s=quantize_time(Decimal(str(moment.end_s))),
        )
    elif not clip.assembled_from and spec.content_type is not ContentType.NO_MODIFICATION:
        # An edited clip legitimately names no moment: its cuts were chosen
        # from transcript segments, not from detected passages, so there is no
        # moment row to point at. The pieces below are what it is made of.
        raise CrosError(
            "clip names neither a moment nor any pieces, and its production type is a cut",
            entity_type="clip",
            entity_id=str(clip.id),
            content_type=spec.content_type.value,
        )

    pieces: list[AssemblyPiece] = []
    #: Each piece's cues, on its *own* source's clock, paired with the span
    #: being taken. ``retime`` turns the list into one timeline below.
    piece_cues: list[tuple[tuple[CaptionCue, ...], Span]] = []
    #: Per piece, not per span: the words are the whole transcript of that
    #: piece's file, and each span picks out its own from them.
    piece_words: list[tuple[TranscriptWord, ...]] = []
    for entry in clip.assembled_from or ():
        # Two shapes, one meaning. A piece chosen from a detected moment names
        # the moment; a piece chosen by the editor names the asset directly,
        # because the editor works from transcript segments and there is no
        # moment row behind its cuts. Both carry the span, which is the part
        # the plan actually needs.
        if "asset_id" in entry:
            piece_asset = asset_store.get(session, uuid.UUID(str(entry["asset_id"])))
        else:
            piece_moment = _moment(session, uuid.UUID(str(entry["moment_id"])))
            piece_asset = asset_store.get(session, piece_moment.asset_id)
        if not piece_asset.storage_key:
            raise CrosError(
                "a piece of this clip was never stored",
                entity_type="clip",
                entity_id=str(clip.id),
                asset_id=str(piece_asset.id),
            )
        piece_source = SourceMedia(
            storage_key=piece_asset.storage_key,
            duration_s=_source_duration(piece_asset),
            media_type=piece_asset.media_type,
            carries_subtitles=piece_asset.carries_subtitles,
        )
        pieces.append(AssemblyPiece(source=piece_source, spans=_spans_of(entry)))
        piece_words.append(_words(session, piece_asset.id))
        # **Per span, not per piece.** A piece whose pauses were removed plays
        # as several spans with material missing between them, and the cues have
        # to be re-timed against what plays rather than against the passage the
        # editor chose - otherwise every caption after the first removed pause
        # is late by the length of it.
        for span in pieces[-1].spans:
            piece_cues.append(
                (
                    () if piece_asset.carries_subtitles else _cues(session, piece_asset.id, span),
                    span,
                )
            )

    return _Inputs(
        asset_id=asset.id,
        source=SourceMedia(
            storage_key=asset.storage_key,
            # The transcript's duration when nothing has probed the container.
            # A source with no duration at all cannot be planned against.
            duration_s=_source_duration(asset),
            media_type=asset.media_type,
            carries_subtitles=asset.carries_subtitles,
        ),
        span=span,
        spec=spec,
        template_name=template.name,
        template_version=template.version,
        constraints=_constraints_for(session, asset),
        # An edit's captions come from its pieces, each on its own source's
        # clock and every one of them re-timed onto the finished clip's; a trim
        # has one source and its cues are rebased by the renderer against the
        # trim. Never both - a clip is one shape or the other.
        captions=(
            retime(piece_cues)
            if piece_cues
            else ()
            if asset.carries_subtitles
            else _cues(session, asset.id, span)
        ),
        words=_words(session, asset.id),
        piece_words=tuple(piece_words),
        pieces=tuple(pieces),
        hook_card=clip.hook_card,
    )


def _followed(
    piece: AssemblyPiece,
    *,
    template: TemplateSpec,
    scanner: SalienceScanner | None,
    policy: RenderPolicy,
    # Defaulted, unlike ``scanner``: a caller that has not adopted the punch-in
    # gets the still frame every clip had before it existed, and does not have
    # to say so. ``scanner`` stays required because it was already.
    loudness: LoudnessProbe | None = None,
    words: tuple[TranscriptWord, ...] = (),
) -> AssemblyPiece:
    """The piece with a crop path and a zoom path per span, or the piece itself.

    Two independent measurements, and either can come back empty without
    affecting the other: a talking head that never moves gets a punch-in and no
    crop path, a silent screen recording gets a crop path and no punch-in, and
    most cuts get neither. ``replace`` is only called when something was
    actually found, so the common case returns the identical object.
    """
    paths = tuple(
        _crop_path_for(piece.source, span=span, template=template, scanner=scanner, policy=policy)
        for span in piece.spans
    )
    zooms = tuple(
        _zoom_path_for(piece.source, span=span, loudness=loudness, policy=policy, words=words)
        for span in piece.spans
    )
    if not any(paths) and not any(zooms):
        return piece
    return replace(
        piece,
        crop_paths=paths if any(paths) else (),
        zoom_paths=zooms if any(zooms) else (),
    )


def _zoom_path_for(
    source: SourceMedia,
    *,
    span: Span,
    loudness: LoudnessProbe | None,
    policy: RenderPolicy,
    words: tuple[TranscriptWord, ...],
) -> tuple[ZoomPoint, ...]:
    """How the frame tightens across one span, or nothing at all.

    **Every failure here is "nothing at all"**, which is the same design the
    crop path follows and for the same reason: a still frame is what CROS has
    always produced, and a clip that did not render is not. A missing probe, a
    file with no audio, a transcript nobody made, a decoder that will not start
    and a policy with ``max_punches`` at zero all arrive at the same answer.

    The measurement is skipped entirely - not run and discarded - when the
    policy asks for no punches or the span is too short to hold one. It costs a
    decode of the audio, and a decode nobody uses is the render budget spent on
    a frame that will not move.
    """
    if loudness is None or not words or policy.zoom.max_punches <= 0:
        return ()
    if span.end_s - span.start_s < policy.zoom.min_cut_s:
        return ()
    try:
        envelope = loudness.envelope(
            source.storage_key, start_s=span.start_s, end_s=span.end_s
        ).result
    except AgentOfflineError:
        raise
    except CrosError as exc:
        # Warned rather than raised, exactly as a failed salience scan is: the
        # clip is fine and its frame will hold, and what is not fine is a
        # render failing over a measurement it does not need.
        logger.warning(
            "clip.loudness_probe_failed",
            storage_key=source.storage_key,
            error=str(exc),
        )
        return ()
    return plan_zoom(
        words,
        envelope,
        start_s=span.start_s,
        end_s=span.end_s,
        rules=ZoomRules(
            rise_db=policy.zoom.rise_db,
            scale=policy.zoom.scale,
            attack_s=policy.zoom.attack_s,
            min_gap_s=policy.zoom.min_gap_s,
            max_punches=policy.zoom.max_punches,
            min_cut_s=policy.zoom.min_cut_s,
        ),
    )


def _text_runs_for(
    source: SourceMedia,
    *,
    span: Span,
    template: TemplateSpec,
    text: TextScanner | None,
    policy: RenderPolicy,
) -> tuple[TextRun, ...]:
    """Where this span has words burned into it, or nothing at all.

    **Every failure here is "nothing at all"**, the third time that sentence
    appears in this module and for the third identical reason: what the guard
    does with a scan is an improvement on a clip that renders either way, and a
    render that failed over a measurement is not.

    Skipped entirely - not run and discarded - when the policy asks for no
    frames or the template crops nothing sideways. A pad has no edge for a word
    to fall across, and a decode nobody uses is budget spent on nothing.
    """
    if text is None or policy.text.frames < 2:
        return ()
    if crop_window_ratio(template, source) is None:
        return ()
    try:
        scan = text.scan(
            TextScanRequest(
                storage_key=source.storage_key,
                start_s=span.start_s,
                end_s=span.end_s,
                frames=policy.text.frames,
            )
        ).result
    except AgentOfflineError:
        raise
    except CrosError as exc:
        logger.warning(
            "clip.text_scan_failed",
            storage_key=source.storage_key,
            error=str(exc),
        )
        return ()
    return scan.runs


def _crop_path_for(
    source: SourceMedia,
    *,
    span: Span,
    template: TemplateSpec,
    scanner: SalienceScanner | None,
    policy: RenderPolicy,
) -> tuple[FramePoint, ...]:
    """Where the crop should sit across one span, or nothing at all.

    **Every failure here is "nothing at all", and that is the whole design.**
    A crop that is centred is what CROS has always produced; a clip that did not
    render is not. So a missing scanner, a decoder that will not start, a span
    the measurement has no opinion about and a template that asks for no
    horizontal crop all arrive at the same answer, and only the ones worth
    knowing about are logged.

    The scan is skipped entirely - not run and discarded - whenever the template
    turns it off or crops nothing horizontally. It costs a decode pass, and a
    decode nobody uses is the render budget spent on a still frame.
    """
    if scanner is None or not template.follow_picture:
        return ()
    window = crop_window_ratio(template, source)
    if window is None:
        return ()
    try:
        scan = scanner.scan(
            SalienceRequest(
                storage_key=source.storage_key,
                start_s=span.start_s,
                end_s=span.end_s,
                samples_per_second=Decimal(policy.framing.samples_per_second),
                window_ratio=window,
            )
        ).result
    except AgentOfflineError:
        # Not a measurement that failed: the maker's PC that makes it is gone.
        # A centred crop now would be a worse video nobody chose.
        raise
    except CrosError as exc:
        # Warned rather than raised. The clip is fine and will be centred; what
        # is not fine is a render failing over a measurement it does not need.
        logger.warning(
            "clip.salience_scan_failed",
            storage_key=source.storage_key,
            error=str(exc),
        )
        return ()
    return plan_path(
        scan.samples,
        start_s=span.start_s,
        end_s=span.end_s,
        rules=FramingRules(
            dead_zone_ratio=policy.framing.dead_zone_ratio,
            settle_s=policy.framing.settle_s,
            move_s=policy.framing.move_s,
            min_share=policy.framing.min_share,
            min_coverage=policy.framing.min_coverage,
        ),
    )


def _measure_source(renderer: VideoRenderer, source: SourceMedia) -> SourceMedia:
    """Probe the source so the plan is made against the file, not a guess.

    Everything the planner does with geometry - which way a crop discards frame,
    whether audio is expected - is a disclosure or an adjustment rather than a
    refusal, so a probe that fails is survivable: the plan is made against what
    is known and says that the frame was not measured.
    """
    try:
        probe = renderer.probe(source.storage_key).result
    except AgentOfflineError:
        raise
    except CrosError as exc:
        logger.warning("clip.source_probe_failed", storage_key=source.storage_key, error=str(exc))
        return source
    return replace(
        source,
        duration_s=probe.duration_s,
        width=probe.width,
        height=probe.height,
        has_audio=probe.has_audio,
    )


def _source_duration(asset: Asset) -> Decimal:
    if asset.duration_s is None:
        raise CrosError(
            "the asset has no measured duration, so no span can be checked against it",
            entity_type="asset",
            entity_id=str(asset.id),
            remediation="transcribe or probe the asset first",
        )
    return Decimal(str(asset.duration_s))


def _disclose_still_captions(result: PlanResult, cues: Sequence[CaptionCue]) -> PlanResult:
    """Say when the moving caption asked for cannot be drawn.

    **This is the failure that hides.** A template asks for the word being
    spoken to light up - the one thing that makes a caption read as a voice
    rather than a paragraph - and a transcript with no word timings gets a
    still caption instead. The clip renders, QC passes on every check it has,
    and the file is simply not what was asked for. The renderer already logs
    it; a log line is not somewhere an operator watching on a phone will ever
    look, and the difference is invisible on a single frame.

    So it becomes a factor, which is what the card shows. The remedy is named,
    because it is not a template change: the words have to come from the
    decoder, and a transcript taken before word timings existed has none.
    """
    plan = result.plan
    if plan is None:
        return result
    op = next((op for op in plan.ops if isinstance(op, BurnCaptions)), None)
    if op is None or op.style is not CaptionStyle.WORD:
        return result
    if not cues or any(cue.words for cue in cues):
        return result

    return replace(
        result,
        factors=(
            *result.factors,
            PlanFactor(
                code="captions_still_no_word_timings",
                label="Captions do not follow the words; this transcript has none",
                impact=PlanImpact.ADJUSTMENT,
                detail=(
                    "This template lights the word being spoken, which needs the "
                    "transcript's own word boundaries. This transcript carries times "
                    "for whole segments only, so the caption is drawn a page at a "
                    "time instead - readable, and not the caption that was asked "
                    "for. Nothing here splits the text on spaces to fake it: a "
                    "highlight timed by division drifts a word behind by the middle "
                    "of a sentence, which looks like a fault in a way a still "
                    "caption does not. Re-transcribe the source to get word timings."
                ),
            ),
        ),
    )


def _cues(session: Session, asset_id: uuid.UUID, span: Span | None) -> tuple[CaptionCue, ...]:
    """The transcript segments that overlap the span, as caption cues.

    Read whether or not the template burns captions: the read is cheap, the
    template may change between planning and rendering, and a renderer asked to
    burn captions with no cues refuses rather than producing a silent-looking
    clip.

    Footage that carries its own subtitles yields none, and the caller checks
    that rather than this function: for a single cut the planner has already
    dropped the caption operation, and for an edit the decision is per piece -
    a montage mixing subtitled and clean footage captions the clean half only.
    """
    row = transcript_store.current(session, asset_id)
    if row is None or span is None:
        return ()
    transcript = transcript_store.transcript_of(row)
    return tuple(
        CaptionCue(
            start_s=Decimal(str(segment.start_s)),
            end_s=Decimal(str(segment.end_s)),
            text=segment.text,
            words=_cue_words(segment),
        )
        for segment in transcript.segments
        if Decimal(str(segment.end_s)) > span.start_s
        and Decimal(str(segment.start_s)) < span.end_s
        and segment.text.strip()
    )


def _words(session: Session, asset_id: uuid.UUID) -> tuple[TranscriptWord, ...]:
    """Every timed word of an asset's current transcript, in time order.

    On the source's clock and unclipped, because the caller cuts several
    different spans out of one file and each one selects its own. Empty for an
    asset nobody has transcribed and for footage that carries its own
    subtitles - both of which mean the same thing here, which is that no
    punch-in can be placed and the frame holds.
    """
    row = transcript_store.current(session, asset_id)
    if row is None:
        return ()
    transcript = transcript_store.transcript_of(row)
    return tuple(
        word for segment in transcript.segments for word in segment.words if word.text.strip()
    )


def _cue_words(segment: TranscriptSegment) -> tuple[CueWord, ...]:
    """The segment's word timings as cue words, or none at all.

    **Not clipped to the span here, and that is not an oversight.** A trim's
    cues stay on the source's clock all the way to the renderer, which rebases
    them against the trim; an edit's go through ``retime``, which clips them to
    each piece. Clipping in this function would do it a third time, in the one
    place that does not know which of the two shapes the clip is.

    Whitespace-only words are dropped rather than refused. Some decoders emit a
    timed token for the pause between sentences, and a highlight on an empty
    string is a highlight that appears to be on nothing.
    """
    return tuple(
        CueWord(
            start_s=Decimal(str(word.start_s)),
            end_s=Decimal(str(word.end_s)),
            text=word.text,
        )
        for word in segment.words
        if word.text.strip()
    )


def _spans_of(entry: dict[str, Any]) -> tuple[Span, ...]:
    """What one stored piece is rendered as.

    ``spans`` is written by every version that can remove a pause, and its
    absence therefore means an older row: one span, the piece's own bounds. A
    row whose ``spans`` is unreadable falls back to the same thing rather than
    failing the clip - the bounds are always there, and a clip rendered with its
    pauses left in is a worse clip, not a wrong one.
    """
    raw = entry.get("spans")
    if isinstance(raw, list) and raw:
        spans: list[Span] = []
        for item in raw:
            try:
                spans.append(
                    Span(
                        start_s=Decimal(str(item["start_s"])),
                        end_s=Decimal(str(item["end_s"])),
                    )
                )
            except (KeyError, TypeError, ValueError, ArithmeticError):
                logger.warning("clip.piece_span_unreadable", span=item)
                spans = []
                break
        if spans:
            return tuple(spans)
    return (
        Span(
            start_s=Decimal(str(entry["start_s"])),
            end_s=Decimal(str(entry["end_s"])),
        ),
    )


def _constraints_for(session: Session, asset: Asset) -> ContentConstraints | None:
    if asset.campaign_id is None:
        return None
    row = campaign_rules_store.current(session, asset.campaign_id)
    if row is None:
        return None
    return campaign_rules_store.spec_of(row).content


def _moment(session: Session, moment_id: uuid.UUID) -> Moment:
    moment = session.get(Moment, moment_id)
    if moment is None:
        raise CrosError("moment not found", entity_type="moment", entity_id=str(moment_id))
    return moment


def _refuse(clip_id: uuid.UUID, result: PlanResult, source: SourceMedia) -> dict[str, Any]:
    """Record why no clip was planned, and leave the clip where it is.

    The reasons go onto the row rather than only into a log line, because they
    are what the operator acts on: "the brief does not accept 16:9" is fixed by
    choosing a different template and re-driving this same clip.
    """
    with session_scope() as session:
        clip = clip_store.get(session, clip_id)
        clip.render_plan = result.payload()
        # Written directly: the clip did not move, and what changed is the
        # explanation of why it is still where it is.
        clip.state_reason = result.explain()
    logger.warning(
        "clip.plan_refused",
        clip_id=str(clip_id),
        storage_key=source.storage_key,
        reasons=[factor.code for factor in result.refusals],
    )
    raise CrosError(
        result.explain(),
        entity_type="clip",
        entity_id=str(clip_id),
        refusals=[factor.code for factor in result.refusals],
    )


def _budget_verdict(content_type: ContentType) -> BudgetVerdict:
    """Price this clip and ask both ceilings about it.

    Its own short session, deliberately. The planning and probing above happen
    outside a transaction because they are slow, and today's spend has to be
    read as late as possible - a total computed before a probe that took a
    minute is a total that may already be wrong. One round trip against an
    operation measured in minutes is not a cost worth optimising.
    """
    policy = load_economic_policy()
    amount = policy.cost_per_clip(content_type)
    estimated = None if amount is None else Money(amount, policy.currency)

    with session_scope() as session:
        remaining = _remaining_daily_budget(session, policy)

    return check_render_budget(
        estimated=estimated,
        per_clip_ceiling=Money(policy.budgets.max_cost_per_clip, policy.currency),
        remaining_today=remaining,
    )


def _remaining_daily_budget(session: Session, policy: EconomicPolicy) -> Money:
    """Today's infrastructure ceiling minus what today has already spent.

    The day is UTC, matching every other timestamp in the system, and the same
    reckoning ``campaign_tasks`` uses to bound the capacity a score claims. A
    negative result is passed through rather than clamped: "we are already over"
    and "there is nothing left" are different facts, and both refuse.
    """
    midnight = _clock.now().replace(hour=0, minute=0, second=0, microsecond=0)
    spent = cost_store.spend_since(session, midnight, currency=policy.currency)
    return Money(policy.budgets.max_daily_infrastructure_cost, policy.currency) - spent


def _refuse_over_budget(
    clip_id: uuid.UUID, result: PlanResult, verdict: BudgetVerdict
) -> dict[str, Any]:
    """Record why nothing was encoded, and leave the clip where it is.

    The same shape as :func:`_refuse`, for the same reason: a clip refused on
    budget is not a failed clip. The plan is sound and is written to the row -
    it is what *would* have been encoded, and the operator comparing it against
    the ceiling is the point. What changes is the explanation of why the clip is
    still in ``MOMENT_DETECTED``, and re-driving it after the ceiling moves, or
    after midnight, is the route through.
    """
    with session_scope() as session:
        clip = clip_store.get(session, clip_id)
        clip.render_plan = result.payload()
        clip.state_reason = verdict.reason

    logger.warning(
        "clip.render_over_budget",
        clip_id=str(clip_id),
        code=verdict.code,
        content_type=result.plan.content_type.value if result.plan else None,
    )
    raise CrosError(
        verdict.reason,
        entity_type="clip",
        entity_id=str(clip_id),
        refusals=[verdict.code],
    )


def _require_clip_state(clip: Clip, expected: ClipState) -> None:
    """Fail before doing work when the clip is not where we expect."""
    if clip.state != expected.value:
        raise CrosError(
            "clip is not in the expected state",
            entity_type="clip",
            entity_id=str(clip.id),
            expected=expected.value,
            actual=clip.state,
        )


# =============================================================================
# Kill-switch-guarded entry points
# =============================================================================

generate_clip_guarded = critical_task("generate_clip")(generate_clip)
cut_asset_guarded = critical_task("cut_asset")(cut_asset)
qc_clip_guarded = critical_task("qc_clip")(qc_clip)

#: Approving is guarded; rejecting is not, and the asymmetry is the same one
#: ``ControlPlane._ensure_allowed`` applies to campaigns. The switch stops
#: advancement, not withdrawal: an approval moves a clip toward publication and
#: is exactly the work an operator who threw the switch meant to halt, while a
#: rejection only reduces what the system will do. Blocking that would make the
#: switch harder to use in the emergency it exists for and prevent nothing -
#: the person who has just halted everything is the one who should still be
#: able to clear the review queue.
approve_clip_guarded = critical_task("approve_clip")(approve_clip)


@celery_app.task(name="cros.critical.generate_clip")
def generate_clip_task(clip_id: str) -> dict[str, Any]:
    return generate_clip_guarded(uuid.UUID(clip_id))


@celery_app.task(name="cros.critical.qc_clip")
def qc_clip_task(clip_id: str) -> dict[str, Any]:
    return qc_clip_guarded(uuid.UUID(clip_id))
