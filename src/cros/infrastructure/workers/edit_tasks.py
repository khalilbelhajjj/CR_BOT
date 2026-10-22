"""Editing a campaign's footage into a clip, with a model choosing the cuts.

The step that was missing between M3 and M4. Detection finds *passages* - a
span that begins and ends at a pause, which is a fact about the waveform - and
the render pipeline executes whatever it is handed. Nothing in between had ever
read the words, so what got cut was whatever the arithmetic landed on.

    transcripts -> edit_campaign -> a clip with its cuts chosen and justified

**One model call for the whole campaign, not one per file.** The interesting
decisions are comparative: which of eleven videos opens, what follows it, what
is repetition. A call per file could not make any of them.

**The cuts are the transcriber's boundaries.** The model returns segment
indices and :mod:`cros.core.content.editor` turns them into the timestamps the
transcriber recorded, so a cut cannot land inside a word. See that module for
why the whole thing is built that way.

**Its reasoning is stored.** Every piece carries a role and a sentence saying
what it is doing there, and both go on the clip's row. An edit whose author
cannot say why the third shot is in it is the edit that put a greeting in the
middle, and the point of writing it down is that a human can see the mistake
before watching the render rather than after.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from cros.core.clock import Clock, SystemClock
from cros.core.content.edit_planner import EditBudget, decide_edit, find_angles
from cros.core.content.editor import EditPiece, SourceTranscript, segments_of
from cros.core.content.pacing import Pacing
from cros.core.domain.enums import AssetState
from cros.core.errors import CrosError
from cros.core.logging import get_logger
from cros.core.policies import load_render_policy
from cros.core.ports.llm import LLMClient
from cros.infrastructure.postgres.campaign_rules import campaign_rules_store
from cros.infrastructure.postgres.clips import clip_store
from cros.infrastructure.postgres.costs import cost_store
from cros.infrastructure.postgres.models import Asset, Transcript
from cros.infrastructure.postgres.session import session_scope
from cros.infrastructure.postgres.templates import template_store
from cros.infrastructure.workers.celery_app import celery_app
from cros.infrastructure.workers.guards import critical_task

logger = get_logger(__name__)

#: How many of a campaign's files are offered to one call. Every transcript of
#: eleven ten-minute videos is a large prompt but a cheap one against what a
#: bad clip costs; beyond this the prompt stops fitting and the model stops
#: comparing carefully.
MAX_SOURCES: int = 12

_llm: LLMClient | None = None
_clock: Clock = SystemClock()


def configure_editing(*, llm: LLMClient | None = None, clock: Clock | None = None) -> None:
    """Inject the model the editor thinks with."""
    global _llm, _clock
    if llm is not None:
        _llm = llm
    if clock is not None:
        _clock = clock


def reset_editing() -> None:
    global _llm, _clock
    _llm = None
    _clock = SystemClock()


def _require_llm() -> LLMClient:
    if _llm is None:
        raise CrosError(
            "No model is configured, so nothing can decide what to cut",
            remediation=(
                "call configure_editing(llm=...) during start-up; there is no "
                "heuristic fallback, because the heuristic is what produced the "
                "clips this step exists to replace"
            ),
        )
    return _llm


def edit_campaign(
    campaign_id: uuid.UUID,
    *,
    template_name: str,
    target_max_s: int | None = None,
    angle: str | None = None,
    coverage: bool = False,
) -> dict[str, Any]:
    """Read every transcript this campaign has, choose an edit, create the clip.

    Returns the clip id and the decision, without rendering: the render is
    ``generate_clip``, unchanged, and keeping them apart means an edit can be
    read and rejected before anything is encoded.
    """
    llm = _require_llm()
    policy = load_render_policy()

    with session_scope() as session:
        sources, assets_by_number = _transcripts_of(session, campaign_id)
        summary, rules_text = _campaign_context(session, campaign_id)
        template = template_store.by_name(session, template_name)
        spec = template_store.spec_of(template)

    ceiling = Decimal(target_max_s or spec.max_duration_s or policy.output.hard_max_duration_s)
    budget = EditBudget(
        min_total_s=Decimal(policy.output.hard_min_duration_s),
        max_total_s=ceiling,
        min_piece_s=Decimal(policy.output.min_piece_duration_s),
        # Asked for only when the template being cut for burns one. A hook
        # written for a template that shows no card is a paid-for sentence
        # nothing will ever display, and requiring it would refuse an otherwise
        # good edit over a field the render was never going to read.
        max_hook_chars=(policy.hook_card.max_characters if spec.hook_card is not None else None),
        # The cut points move to the speech inside the chosen segments. Passed
        # from the render policy rather than defaulted in the editor, so that
        # the numbers deciding where a clip is cut live in the one file that is
        # digested and recorded against every render.
        pacing=Pacing(
            lead_in_s=policy.pacing.lead_in_s,
            tail_out_s=policy.pacing.tail_out_s,
            min_trim_s=policy.pacing.min_trim_s,
            max_trim_s=policy.pacing.max_trim_s,
            min_pause_s=policy.pacing.min_pause_s,
            keep_pause_s=policy.pacing.keep_pause_s,
            min_span_s=policy.pacing.min_span_s,
        ),
    )

    # Outside the transaction: the call takes seconds and holds no row.
    call = decide_edit(
        llm,
        sources=sources,
        campaign_summary=summary,
        content_rules=rules_text,
        budget=budget,
        angle=angle,
        coverage=coverage,
    )
    decision = call.result

    with session_scope() as session:
        clip = clip_store.create(
            session,
            content_type=spec.content_type,
            campaign_id=campaign_id,
            # The first piece's asset, so everything that already refers to an
            # asset goes on referring to a real one.
            asset_id=assets_by_number[decision.pieces[0].source_number],
            moment_id=None,
            assembled_from=[
                _piece_payload(piece, assets_by_number[piece.source_number])
                for piece in decision.pieces
            ],
            template_id=template.id,
            hook_card=decision.hook_card,
            renderer_version=policy.renderer_version,
            reason=decision.describe(),
        )
        clip_id = clip.id
        cost_store.record(
            session,
            call.usage,
            # The clip, not just the campaign: an operator asking "what did this
            # edit cost" is asking about one clip, and two edits of the same
            # campaign are two answers.
            fallback_identity={"campaign": str(campaign_id), "purpose": "edit_decision"},
            campaign_id=campaign_id,
            clip_id=clip_id,
        )

    logger.info(
        "edit.clip_created",
        clip_id=str(clip_id),
        campaign_id=str(campaign_id),
        pieces=len(decision.pieces),
        duration_s=str(decision.duration_s),
    )
    return {
        "clip_id": str(clip_id),
        "pieces": len(decision.pieces),
        "duration_s": str(decision.duration_s),
        "angle": angle or "",
        "premise": decision.premise,
        "caption": decision.caption,
        "hook_card": decision.hook_card,
        "cuts": [
            {
                "role": piece.role.value,
                "why": piece.why,
                "seconds": f"{piece.start_s}-{piece.end_s}",
                "text": piece.text,
            }
            for piece in decision.pieces
        ],
    }


def _piece_payload(piece: EditPiece, asset_id: uuid.UUID) -> dict[str, Any]:
    """One chosen cut, as the clip row records it.

    A function rather than a literal inside the call because the row is the
    lasting record of an editorial decision, and it now carries four things
    beyond "where in the file this is" - each of which a reviewer months later
    would otherwise have to take on trust.
    """
    return {
        "asset_id": str(asset_id),
        # The piece's outer bounds. Still the first thing here, and still the
        # answer to "where in the source is this passage" - which is what every
        # reader of this row before spans existed was asking.
        "start_s": str(piece.start_s),
        "end_s": str(piece.end_s),
        "role": piece.role.value,
        "why": piece.why,
        # The words in this cut. Stored because the clip row is then
        # self-describing - a reviewer reads what is said rather than a pair of
        # timestamps - and because tag suggestion works from the clip's own
        # text, which for an edited clip exists nowhere else: there is no moment
        # row behind these cuts to carry an excerpt.
        "text": piece.text,
        # How much silence was taken out of this cut. On the row rather than
        # only in the reason line, because it is the one number that says the
        # span here is not the span the segment boundaries gave - a reviewer
        # comparing this against the transcript would otherwise find the two
        # disagreeing with no record of why.
        "trimmed_s": str(piece.trimmed_s),
        # What this piece is actually rendered as: one span, or several with a
        # beat where a pause was. Written even when there is one of them, so a
        # reader never has to decide whether an absent key means "one span" or
        # "written by an older version" - the two would be indistinguishable
        # and only one of them is safe to assume.
        "spans": [{"start_s": str(start), "end_s": str(end)} for start, end in piece.spans],
    }


def _transcripts_of(
    session: Session, campaign_id: uuid.UUID
) -> tuple[tuple[SourceTranscript, ...], dict[int, uuid.UUID]]:
    """Every transcribed asset of this campaign, numbered for the prompt.

    Assets that were never transcribed are skipped rather than refused: a
    campaign whose eleventh video is still encoding should still be editable
    from the ten that are ready.
    """
    rows = (
        session.execute(
            select(Asset)
            .where(Asset.campaign_id == campaign_id)
            .where(Asset.state.in_([AssetState.INDEXED.value, AssetState.TRANSCRIBED.value]))
            .order_by(Asset.created_at)
        )
        .scalars()
        .all()
    )

    sources: list[SourceTranscript] = []
    by_number: dict[int, uuid.UUID] = {}
    for asset in rows:
        if len(sources) >= MAX_SOURCES:
            break
        transcript = session.execute(
            select(Transcript).where(Transcript.asset_id == asset.id)
        ).scalar_one_or_none()
        if transcript is None:
            continue
        segments = segments_of(transcript.segments)
        if not segments:
            continue
        number = len(sources) + 1
        sources.append(
            SourceTranscript(
                number=number,
                label=str((asset.extra or {}).get("note") or asset.id),
                segments=segments,
            )
        )
        by_number[number] = asset.id

    if not sources:
        raise CrosError(
            "this campaign has no transcribed footage to edit",
            entity_type="campaign",
            entity_id=str(campaign_id),
            remediation=(
                "add its footage on the Montage page and let it be transcribed "
                "(the worker does it since 2026-10-22)"
            ),
        )
    return tuple(sources), by_number


def _campaign_context(session: Session, campaign_id: uuid.UUID) -> tuple[str | None, str | None]:
    """What the brief says the clip has to be and must not do."""
    row = campaign_rules_store.current(session, campaign_id)
    if row is None:
        return None, None
    spec = campaign_rules_store.spec_of(row)
    content = spec.content

    rules: list[str] = []
    if content.forbidden_content:
        rules.append("Forbidden: " + "; ".join(content.forbidden_content))
    if content.min_duration_s:
        rules.append(f"Minimum length: {content.min_duration_s}s")
    if content.max_duration_s:
        rules.append(f"Maximum length: {content.max_duration_s}s")
    if content.required_cta:
        rules.append(f"Required caption wording: {content.required_cta}")
    if content.required_hashtags:
        rules.append("Required hashtags: " + " ".join(content.required_hashtags))
    if content.required_mentions:
        rules.append("Required mentions: " + " ".join(content.required_mentions))
    return spec.summary, "\n".join(rules) or None


@celery_app.task(name="cros.critical.edit_campaign")
@critical_task("edit_campaign")
def edit_campaign_task(
    campaign_id: str,
    template_name: str,
    target_max_s: int | None = None,
    angle: str | None = None,
    coverage: bool = False,
) -> dict[str, Any]:
    return edit_campaign(
        uuid.UUID(campaign_id),
        template_name=template_name,
        target_max_s=target_max_s,
        angle=angle,
        coverage=coverage,
    )


__all__ = [
    "configure_editing",
    "edit_batch",
    "edit_batch_task",
    "edit_campaign",
    "edit_campaign_task",
    "reset_editing",
]


def edit_batch(
    campaign_id: uuid.UUID,
    *,
    template_name: str,
    count: int,
    target_max_s: int | None = None,
) -> dict[str, Any]:
    """Find several shorts in this campaign's footage and cut every one of them.

    **One angle pass, then one edit per angle.** The angle pass is what makes
    the batch a batch rather than the same clip N times: the edit call is
    deterministic, so without distinct subjects every run returns the same
    answer, correctly.

    **A failed edit does not fail the batch.** Nine good clips and one refusal
    is nine good clips; raising would throw away the nine and the model calls
    that produced them. Each refusal is returned with its angle, so an operator
    can see which subject the footage would not support.
    """
    llm = _require_llm()
    policy = load_render_policy()

    with session_scope() as session:
        sources, _ = _transcripts_of(session, campaign_id)
        summary, _ = _campaign_context(session, campaign_id)

    angles_call = find_angles(llm, sources=sources, campaign_summary=summary, wanted=count)
    angles = angles_call.result

    with session_scope() as session:
        cost_store.record(
            session,
            angles_call.usage,
            fallback_identity={"campaign": str(campaign_id), "purpose": "edit_angles"},
            campaign_id=campaign_id,
        )

    made: list[dict[str, Any]] = []
    refused: list[dict[str, str]] = []
    for angle in angles:
        try:
            made.append(
                edit_campaign(
                    campaign_id,
                    template_name=template_name,
                    target_max_s=target_max_s,
                    angle=angle.subject,
                )
            )
        except CrosError as exc:
            logger.warning("edit.angle_refused", angle=angle.subject, error=str(exc))
            refused.append({"angle": angle.subject, "error": str(exc)})

    logger.info(
        "edit.batch_done",
        campaign_id=str(campaign_id),
        asked=count,
        angles=len(angles),
        made=len(made),
        refused=len(refused),
    )
    return {
        "angles": [{"subject": angle.subject, "rationale": angle.rationale} for angle in angles],
        "clips": made,
        "refused": refused,
        "renderer_version": policy.renderer_version,
    }


@celery_app.task(name="cros.critical.edit_batch")
@critical_task("edit_batch")
def edit_batch_task(
    campaign_id: str, template_name: str, count: int, target_max_s: int | None = None
) -> dict[str, Any]:
    return edit_batch(
        uuid.UUID(campaign_id),
        template_name=template_name,
        count=count,
        target_max_s=target_max_s,
    )
