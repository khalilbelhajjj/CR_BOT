"""The montage page: source footage coming in, and every step from it to a clip.

**Why this page exists.** Everything the montage needs already ran - ingest,
transcribe, detect, cut, render, QC - and none of it had a button. It was
driven from ``python -m cros.cli.assets`` and from a sweeper on a timer, which
means the operator could watch the result arrive on ``/clips`` and could not
start it, could not see where a piece of footage had got to, and could not tell
a step that was running from one that had stopped. Asked for on 2026-10-02 in
exactly those terms: *je veux depuis le dash je fait tout, le scrapping, le
montage, tout*. This is the montage half.

**It dispatches; it does not do.** Every button here sends a Celery task by
name and returns. Not one step of the pipeline is reimplemented, re-ordered or
wrapped in new logic - the chain is ``pipeline.ASSET_STEPS`` and
``pipeline.CLIP_STEPS``, unchanged, and what this module adds is a way to ask
for the next one and a page that says which one that is. An ingest step on this
machine is a download, a 1.5 GB upload and ninety seconds of faster-whisper;
an HTTP request is not where that waits.

**By name, never by import**, like ``/board/refresh`` before it. The API
process has no reason to load the video stack, the Drive client or
faster-whisper in order to ask for them to be run, and a test asserts every
name here against the worker's registry - an unregistered name is a message the
broker accepts and nobody delivers, which is the one failure this project has
already paid for twice.

**One step of the chain is not in the stack, by design.** ``[transcription]`` is
left out of the image - faster-whisper's runtime is large, it downloads weights
on first use, and on this deployment it runs on the host where the GPU is. So an
asset taken in here reaches ``STORED`` and is carried past it from the host venv.
The page says that, with the command and the asset id in it, rather than drawing
a "Transcribe it" the stack would refuse. Until that split closes, this page
drives all of the montage except one step.

**What it still does not do, deliberately.** It cannot take a file off the
operator's desk: ``ingest_asset`` reads a local path, and the path it would
read is in the *worker's* filesystem, which shares no media volume with the
API. A drop zone that silently needed a path only one container can see would
be decoration over an absence. A URL and a Drive link are the two sources that
reach the worker today, and they are the two this page offers.

Discarding a dead asset is also left to ``python -m cros.cli.assets --discard``
- it demands a written reason, and the one thing this page must not do is
invent one. The failure itself is on the card, in full, so nothing is hidden by
the omission.
"""

from __future__ import annotations

import html
import json
import uuid
from dataclasses import dataclass
from functools import lru_cache
from typing import Annotated, Any, Final

from fastapi import APIRouter, Body, Header, HTTPException
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from cros import __version__
from cros.api.board import _BASE_CSS, _NAV_CSS, TOKEN_HEADER, _authorise, _nav, board_token
from cros.core.domain.enums import AssetState, ClipState
from cros.core.logging import get_logger
from cros.infrastructure.postgres.assets import asset_store
from cros.infrastructure.postgres.clips import clip_store
from cros.infrastructure.postgres.models import Asset, Clip
from cros.infrastructure.postgres.moments import moment_store
from cros.infrastructure.postgres.session import session_scope

logger = get_logger(__name__)

router = APIRouter(tags=["montage"])


def _e(text: object) -> str:
    return html.escape(str(text), quote=True)


# =============================================================================
# What the next step is, for an asset and for a clip
#
# One table each, and they are read off ``pipeline.ASSET_STEPS`` and
# ``pipeline.CLIP_STEPS`` rather than invented beside them: a state this page
# offers a button for and the pipeline has no step for would be a button that
# queues a task which immediately refuses. A test asserts the two sets match.
# =============================================================================


@dataclass(frozen=True, slots=True)
class Step:
    """The next thing a machine would do to this entity, and how to ask for it.

    ``task`` is a Celery task name; ``label`` is what the button says. A state
    with no step carries ``why`` instead - the sentence explaining what it is
    waiting for, which is the half an operator actually needs when nothing is
    pressable.
    """

    label: str
    task: str
    #: Where the entity should be when the step is asked for. Sent nowhere - it
    #: is the page's own check, so a button drawn against a stale read is
    #: refused here rather than queued and refused by the worker a minute later.
    expected_state: str


#: An asset's next step, by state. Every live state walks through
#: ``advance_asset``, which runs as many steps as it can and stops where
#: nothing handles the state it reached - so "Transcribe it" and "Cut it" are
#: the same call with an honest label on it, not four routes.
_ASSET_STEPS: Final[dict[str, Step]] = {
    AssetState.REGISTERED: Step(
        "Download it", "cros.critical.advance_asset", AssetState.REGISTERED
    ),
    AssetState.STORED: Step("Transcribe it", "cros.critical.advance_asset", AssetState.STORED),
    AssetState.TRANSCRIBED: Step(
        "Find the moments", "cros.critical.advance_asset", AssetState.TRANSCRIBED
    ),
    AssetState.INDEXED: Step(
        "Cut it into clips", "cros.critical.advance_asset", AssetState.INDEXED
    ),
    AssetState.FAILED: Step("Try it again", "cros.critical.retry_asset", AssetState.FAILED),
}

#: Why an asset in one of the remaining states has no button. ``DOWNLOADING``
#: is the one worth reading twice: re-driving it would download again on top of
#: a partial upload, so the pipeline has no step for it either and stopping
#: visibly for a human is the designed behaviour, not a gap.
_ASSET_WAITS: Final[dict[str, str]] = {
    AssetState.DOWNLOADING: (
        "A download is in flight, or one crashed between its two transitions. "
        "Nothing re-drives this on purpose - a second download would land on a "
        "half-finished upload."
    ),
    AssetState.PURGED: "The media is gone. Register the source again to work on it.",
}

#: A clip's next step, by state. Two steps and then a person, which is the clip
#: pipeline's whole shape.
_CLIP_STEPS: Final[dict[str, Step]] = {
    ClipState.MOMENT_DETECTED: Step(
        "Render it", "cros.critical.generate_clip", ClipState.MOMENT_DETECTED
    ),
    ClipState.CLIP_GENERATED: Step("Check it", "cros.critical.qc_clip", ClipState.CLIP_GENERATED),
}

_CLIP_WAITS: Final[dict[str, str]] = {
    ClipState.VIDEO_REVIEW_REQUIRED: "Waiting to be watched - decide it on the Clips page.",
    ClipState.QC_PENDING: (
        "A check crashed midway. Re-checking a file nothing has changed would "
        "answer the same thing, so this stops for a human."
    ),
    ClipState.QC_FAILED: "The check refused it. The remedy is a different clip, not this one.",
}


def _asset_step(state: str) -> Step | None:
    return _ASSET_STEPS.get(state)


@lru_cache(maxsize=1)
def _can_transcribe() -> bool:
    """Whether a transcriber exists in the image at all.

    **Asked here because ``api`` and ``worker`` are the same image.** Both are
    built from ``*app-base`` in the compose file and differ only in their
    command, so what this process can import is what that one can import. If
    that ever stops being true this check has to move to the worker and come
    back over the wire; the assumption is load-bearing and is written down for
    that reason.

    **And the answer is expected to be no.** ``[transcription]`` is left out of
    the image on purpose - ``docker/Dockerfile`` says why: faster-whisper carries
    the CTranslate2 runtime and downloads weights on first use, and on this
    deployment transcription runs on the host, where the GPU is. So an asset
    ingested from this page reaches ``STORED`` in the stack and is carried the
    rest of the way from the host venv, which does have it. Measured
    2026-10-02: absent in both containers, present in ``.venv``.

    That is a deliberate split and not a defect, but it is a split this page has
    to show. Without this check "Transcribe it" is a button that queues a task,
    is refused by a provider that was never meant to be there, moves nothing and
    writes nothing on the card - the exact shape of the complaint this page was
    built to answer.
    """
    import importlib.util

    return importlib.util.find_spec("faster_whisper") is not None


def _no_transcriber(asset: Asset) -> str:
    """What to do about an asset the stack cannot transcribe, with its id in it.

    Per-asset because the remedy is a command that needs the id, and a sentence
    that makes the operator go and find it is a sentence that gets ignored.
    """
    return (
        "The bytes are stored. Transcription is not in the worker image on "
        "purpose - it runs on the host, where the GPU is - so carry this one "
        f"there: python -m cros.cli.assets --advance {asset.id}. Moments and "
        "the cut follow from it, and this page will show them."
    )


def _cut_refusal(session: Session, asset: Asset) -> str | None:
    """Why this indexed asset cannot be cut right now, in the worker's own words.

    ``INDEXED`` is the one asset state whose step can refuse without the state
    changing - an asset already cut keeps the state it had, so the table above
    would go on offering "Cut it into clips" for ever on an asset the planner
    answers *already cut into 1 clip(s)*. Two of the four assets on this machine
    are in exactly that position, swept at ``attempt: 3`` for a no-op since the
    30th of September.

    So the page asks :func:`cut_plan_for`, which is the function the worker
    asks, and prints its refusal instead of a button. The refusal sentence is
    worth reading - *another one is a command somebody types, not something a
    timer does* - because it names what is missing: a second cut is legitimate
    when a human asks for it, and there is nowhere here to ask yet. Until there
    is, the honest page says so rather than offering a press that queues a
    refusal.
    """
    from cros.infrastructure.workers.clip_tasks import cut_plan_for

    plan = cut_plan_for(session, asset)
    if plan.can_cut:
        return None
    return plan.refusal or "The cut planner refused, without saying why."


def _refusal(session: Session, asset: Asset) -> str | None:
    """Why this asset's next step would refuse if it were asked for, or None.

    Two states can refuse while leaving the asset exactly where the step table
    expects it, which is what makes them invisible to a table keyed on state
    alone - and a button that queues a refusal is the complaint this page
    answers. ``STORED`` refuses when the image has no transcriber; ``INDEXED``
    refuses when the planner has nothing left to cut.
    """
    state = str(asset.state)
    if state == AssetState.STORED and not _can_transcribe():
        return _no_transcriber(asset)
    if state == AssetState.INDEXED:
        return _cut_refusal(session, asset)
    return None


def _clip_step(state: str) -> Step | None:
    return _CLIP_STEPS.get(state)


# =============================================================================
# JSON
# =============================================================================


def _clip_json(clip: Clip) -> dict[str, Any]:
    step = _clip_step(str(clip.state))
    return {
        "clip_id": str(clip.id),
        "state": str(clip.state),
        "state_reason": clip.state_reason,
        "duration_s": float(clip.duration_s) if clip.duration_s is not None else None,
        "width": clip.width,
        "height": clip.height,
        "size_bytes": clip.size_bytes,
        "renderer_version": clip.renderer_version,
        "has_video": bool(clip.storage_key),
        "next": {"label": step.label, "task": step.task} if step else None,
        "waiting_for": _CLIP_WAITS.get(str(clip.state)),
    }


def _asset_json(
    asset: Asset, *, moments: int, clips: list[Clip], refusal: str | None = None
) -> dict[str, Any]:
    step = _asset_step(str(asset.state))
    # A refusal takes the button away. The state tables cannot see these:
    # one is a row the planner reads, the other is a package the image
    # lacks, and both leave the asset exactly where the table expects it.
    if step is not None and refusal is not None:
        step = None
    extra = asset.extra or {}
    return {
        "asset_id": str(asset.id),
        "campaign_id": str(asset.campaign_id) if asset.campaign_id else None,
        "state": str(asset.state),
        "state_reason": asset.state_reason,
        "state_changed_at": (
            asset.state_changed_at.isoformat() if asset.state_changed_at else None
        ),
        "source_url": asset.source_url,
        "note": extra.get("note"),
        "clip_template": extra.get("clip_template"),
        "media_type": asset.media_type,
        "size_bytes": asset.size_bytes,
        "duration_s": float(asset.duration_s) if asset.duration_s is not None else None,
        "width": asset.width,
        "height": asset.height,
        "carries_subtitles": asset.carries_subtitles,
        "created_at": asset.created_at.isoformat() if asset.created_at else None,
        "moments": moments,
        "clips": [_clip_json(clip) for clip in clips],
        "next": {"label": step.label, "task": step.task} if step else None,
        "waiting_for": refusal or _ASSET_WAITS.get(str(asset.state)),
    }


def _read(limit: int = 30) -> list[dict[str, Any]]:
    """Every recent asset with its moments and its clips, in one read.

    The moment count is taken from the rows rather than from
    ``count_for(detector_version=...)``: the page is reporting what was found,
    not auditing which detector found it, and asking per-version would show
    zero for an asset indexed by a detector since bumped.
    """
    with session_scope() as session:
        assets = asset_store.recent(session, limit=limit)
        return [
            _asset_json(
                asset,
                moments=len(moment_store.for_asset(session, asset_id=asset.id)),
                clips=clip_store.for_asset(session, asset.id),
                refusal=_refusal(session, asset),
            )
            for asset in assets
        ]


@router.get("/montage.json")
def montage_json() -> dict[str, Any]:
    """The montage as data, so the page is never the only way to read it."""
    rows = _read()
    return {"version": __version__, "total": len(rows), "rows": rows}


# =============================================================================
# The three things this page asks for
# =============================================================================


@router.post("/montage/ingest")
def ingest(
    payload: Annotated[dict[str, Any], Body()],
    token: Annotated[str | None, Header(alias=TOKEN_HEADER)] = None,
) -> dict[str, Any]:
    """Take a URL or a Drive link and start walking it.

    A URL is registered here and walked by the worker. Registering touches
    nothing and reaches nowhere - it writes down where a video came from, which
    is why ``register_asset`` is deliberately not kill-switch-guarded - and the
    step that reaches out is the one the worker runs.

    A Drive link is not registered here at all: one link can be a folder of
    forty videos, so what becomes an asset is only known once the folder has
    been resolved, and resolving it needs the Drive client this process has no
    reason to load. The whole job goes to the worker as one task.
    """
    _authorise(token)

    url = str(payload.get("url") or "").strip()
    drive = str(payload.get("drive") or "").strip()
    if bool(url) == bool(drive):
        raise HTTPException(
            status_code=400,
            detail="Give exactly one of a media URL or a Drive link.",
        )

    campaign_id: uuid.UUID | None = None
    raw_campaign = str(payload.get("campaign_id") or "").strip()
    if raw_campaign:
        try:
            campaign_id = uuid.UUID(raw_campaign)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="campaign_id must be a uuid") from exc

    note = str(payload.get("note") or "").strip() or None
    template = str(payload.get("template") or "").strip() or None

    from cros.infrastructure.workers.celery_app import celery_app

    if drive:
        if not drive.lower().startswith("https://"):
            raise HTTPException(status_code=400, detail="A Drive link must be an https URL.")
        try:
            celery_app.send_task(
                "cros.critical.ingest_from_drive",
                kwargs={
                    "link": drive,
                    "campaign_id": str(campaign_id) if campaign_id else None,
                    "note": note or "",
                },
            )
        except Exception as exc:  # pragma: no cover - broker down
            return _no_queue(exc)
        logger.info("montage.drive_queued", link=drive)
        return {
            "queued": True,
            "asset_id": None,
            "message": (
                "Queued. A folder becomes one asset per video, and they appear "
                "here as the worker resolves them."
            ),
        }

    if not url.lower().startswith("https://"):
        raise HTTPException(
            status_code=400,
            detail="A media URL must be https. The fetcher refuses anything else.",
        )

    # The real media type is whatever the server sends and the fetcher checks
    # it; this is the placeholder the ingest step overwrites, exactly as the
    # CLI passes it.
    from cros.infrastructure.workers.asset_tasks import register_asset

    asset_id = register_asset(
        media_type="video/mp4",
        source_url=url,
        campaign_id=campaign_id,
        note=note,
        clip_template=template,
    )

    try:
        celery_app.send_task("cros.critical.advance_asset", args=[str(asset_id)])
    except Exception as exc:  # pragma: no cover - broker down
        # The row stands. An asset registered and not walked is exactly what
        # "Download it" is for, so the operator loses the dispatch and not the
        # link they pasted.
        logger.warning("montage.dispatch_failed", asset_id=str(asset_id), error=str(exc))
        return {
            "queued": False,
            "asset_id": str(asset_id),
            "message": (
                f"Registered as {asset_id}, but the queue did not take it - the "
                f"worker or Redis is not running. ({exc}) Press Download it when it is."
            ),
        }

    logger.info("montage.ingest_queued", asset_id=str(asset_id), source_url=url)
    return {
        "queued": True,
        "asset_id": str(asset_id),
        "message": (
            f"Registered as {asset_id} and queued. Download, transcribe and "
            "moment detection run one after another - minutes, not seconds."
        ),
    }


@router.post("/montage/step")
def step(
    payload: Annotated[dict[str, Any], Body()],
    token: Annotated[str | None, Header(alias=TOKEN_HEADER)] = None,
) -> dict[str, Any]:
    """Run the next step on one asset or one clip.

    The state is re-read here rather than trusted from the page. A board tab can
    sit open for a day, and a button drawn against a state the entity has since
    left must be refused with the sentence saying so - not queued, to be refused
    by the worker a minute later where nobody is looking.

    A refusal is a 200 with ``queued: false``, for the reason ``/board/press``
    gives: a stale button is an ordinary event, and the operator needs the
    sentence rather than a red toast with no content in it.
    """
    _authorise(token)

    kind = str(payload.get("kind") or "").strip()
    if kind not in ("asset", "clip"):
        raise HTTPException(status_code=400, detail="kind must be 'asset' or 'clip'")
    try:
        entity_id = uuid.UUID(str(payload.get("id", "")))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="id must be a uuid") from exc

    refused: str | None = None
    with session_scope() as session:
        if kind == "asset":
            asset = session.get(Asset, entity_id)
            if asset is None:
                raise HTTPException(status_code=404, detail="asset not found")
            state = str(asset.state)
            # The same question the page asked when it drew the button, asked
            # again against the rows as they are now. A tab open since before
            # the asset was cut would otherwise queue a cut to be refused in
            # the worker, where nobody reads the answer.
            refused = _refusal(session, asset)
        else:
            clip = session.get(Clip, entity_id)
            if clip is None:
                raise HTTPException(status_code=404, detail="clip not found")
            state = str(clip.state)

    if refused is not None:
        return {"queued": False, "state": state, "message": refused}

    chosen = _asset_step(state) if kind == "asset" else _clip_step(state)
    if chosen is None:
        waiting = (_ASSET_WAITS if kind == "asset" else _CLIP_WAITS).get(state)
        return {
            "queued": False,
            "state": state,
            "message": waiting or f"Nothing in the pipeline advances a {kind} at {state}.",
        }

    from cros.infrastructure.workers.celery_app import celery_app

    try:
        celery_app.send_task(chosen.task, args=[str(entity_id)])
    except Exception as exc:  # pragma: no cover - broker down
        return _no_queue(exc)

    logger.info("montage.step_queued", kind=kind, entity_id=str(entity_id), task=chosen.task)
    return {
        "queued": True,
        "state": state,
        "message": f"{chosen.label}: queued from {state}. The worker has it now.",
    }


def _no_queue(exc: Exception) -> dict[str, Any]:
    logger.warning("montage.queue_unavailable", error=str(exc))
    return {
        "queued": False,
        "message": f"The queue did not take it - the worker or Redis is not running. ({exc})",
    }


# =============================================================================
# The page
# =============================================================================

#: Which pill a state wears. The same three-way reduction the board's own pills
#: use - mine to answer / running / over - because an operator scanning two
#: pages should not have two legends to hold.
_LOOK: Final[dict[str, str]] = {
    AssetState.REGISTERED: "wait",
    AssetState.DOWNLOADING: "calm",
    AssetState.STORED: "wait",
    AssetState.TRANSCRIBED: "wait",
    AssetState.INDEXED: "good",
    AssetState.FAILED: "bad",
    AssetState.PURGED: "dead",
    ClipState.MOMENT_DETECTED: "wait",
    ClipState.CLIP_GENERATED: "calm",
    ClipState.QC_PENDING: "calm",
    ClipState.VIDEO_REVIEW_REQUIRED: "good",
    ClipState.QC_FAILED: "bad",
    ClipState.HUMAN_APPROVED: "good",
    ClipState.HUMAN_REJECTED: "dead",
    ClipState.PUBLISHED: "good",
}


def _word(state: str) -> str:
    return state.replace("_", " ").lower()


def _pill(state: str, reason: str | None = None) -> str:
    look = _LOOK.get(state, "dead")
    title = f' title="{_e(reason)}"' if reason else ""
    return f'<span class="pill {look}"{title}>{_e(_word(state))}</span>'


def _size(size_bytes: int | None) -> str:
    if not size_bytes:
        return ""
    if size_bytes >= 1_000_000_000:
        return f"{size_bytes / 1_000_000_000:.1f} GB"
    return f"{size_bytes / 1_000_000:.0f} MB"


def _clock(seconds: float | None) -> str:
    if seconds is None:
        return ""
    whole = int(seconds)
    return f"{whole // 60}:{whole % 60:02d}"


def _facts(row: dict[str, Any]) -> str:
    """The measured facts about one piece of footage, and only the measured ones.

    A field that was never filled is left out rather than drawn as a dash: the
    page is read to find out what is known, and twelve em-dashes say nothing
    four facts would not have said better.
    """
    bits: list[str] = []
    if row["duration_s"]:
        bits.append(_clock(row["duration_s"]))
    if row["width"] and row["height"]:
        bits.append(f"{row['width']}&times;{row['height']}")
    if row["size_bytes"]:
        bits.append(_size(row["size_bytes"]))
    if row["media_type"]:
        bits.append(_e(row["media_type"]))
    if row["carries_subtitles"]:
        bits.append("carries its own subtitles")
    return "".join(f'<span class="chip soft">{bit}</span>' for bit in bits)


def _clip_line(clip: dict[str, Any]) -> str:
    short = clip["clip_id"][:8]
    facts: list[str] = []
    if clip["duration_s"]:
        facts.append(f"{clip['duration_s']:.1f}s")
    if clip["width"] and clip["height"]:
        facts.append(f"{clip['width']}&times;{clip['height']}")
    if clip["size_bytes"]:
        facts.append(_size(clip["size_bytes"]))
    if clip["renderer_version"]:
        facts.append(_e(clip["renderer_version"]))

    if clip["next"]:
        action = (
            f'<button class="go" data-kind="clip" data-id="{_e(clip["clip_id"])}">'
            f"{_e(clip['next']['label'])}</button>"
        )
    elif clip["state"] == ClipState.VIDEO_REVIEW_REQUIRED:
        action = '<a class="go link" href="/clips">Watch it</a>'
    else:
        action = ""

    return f"""<li>
  <code>{_e(short)}</code>
  {_pill(clip["state"], clip["state_reason"])}
  <span class="facts">{" &middot; ".join(facts)}</span>
  {action}
</li>"""


def _card(row: dict[str, Any]) -> str:
    short = row["asset_id"][:8]
    name = row["note"] or row["source_url"] or f"asset {short}"

    if row["next"]:
        button = (
            f'<button class="go" data-kind="asset" data-id="{_e(row["asset_id"])}">'
            f"{_e(row['next']['label'])}</button>"
        )
    else:
        button = ""

    waiting = row["waiting_for"] or (row["state_reason"] if row["state"] == "FAILED" else None)
    said = f'<p class="said">{_e(waiting)}</p>' if waiting else ""

    clips = row["clips"]
    if clips:
        listing = f'<ul class="clips">{"".join(_clip_line(clip) for clip in clips)}</ul>'
    elif row["moments"]:
        listing = (
            f'<p class="said">{row["moments"]} moment(s) found and nothing cut from them yet.</p>'
        )
    else:
        listing = ""

    template = row["clip_template"]
    return f"""<article class="card" data-asset="{_e(row["asset_id"])}">
  <header>
    {_pill(row["state"], row["state_reason"])}
    <code class="id">{_e(short)}</code>
    {f'<span class="chip soft">{_e(template)}</span>' if template else ""}
    <span class="counts">{row["moments"]} moment(s) &middot; {len(clips)} clip(s)</span>
  </header>
  <h2>{_e(name)}</h2>
  <div class="facts">{_facts(row)}</div>
  {said}
  {listing}
  <footer>{button}<span class="msg"></span></footer>
</article>"""


@router.get("/montage", response_class=HTMLResponse)
def montage_page() -> HTMLResponse:
    return HTMLResponse(_page(_read()))


def _page(rows: list[dict[str, Any]]) -> str:
    cards = "".join(_card(row) for row in rows) or (
        '<p class="empty">No footage yet. Paste a media URL or a Drive link above.</p>'
    )
    clips = sum(len(row["clips"]) for row in rows)
    waiting = sum(1 for row in rows if row["next"])

    return f"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>CROS &mdash; montage</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Archivo:wght@400;500;600&amp;family=Newsreader:opsz,wght@6..72,300;6..72,400&amp;display=swap">
<style>
{_BASE_CSS}{_NAV_CSS}
  .sheet{{
    max-width:86rem;margin:2.5rem auto;padding:2rem 3rem 4rem;
    background:rgba(15,15,20,0.65);
    backdrop-filter:blur(24px);-webkit-backdrop-filter:blur(24px);
    border-radius:24px;border:1px solid rgba(255,255,255,0.06);
    box-shadow:0 25px 50px -12px rgba(0,0,0,0.5),inset 0 1px 0 rgba(255,255,255,0.1);
  }}
  header.top{{
    display:flex;flex-wrap:wrap;gap:.6rem 1.5rem;align-items:baseline;
    margin:0 0 1.6rem;padding-bottom:1rem;border-bottom:1px solid var(--hair);
  }}
  header.top h1{{margin:0;font-size:1.8rem;font-weight:600;letter-spacing:-.02em;color:var(--ink);}}
  nav.cros{{padding-top:1.4rem}}

  form.feed{{
    display:grid;grid-template-columns:1fr auto;gap:.6rem;
    margin:0 0 1.8rem;padding:1.25rem 1.5rem;
    border:1px solid var(--hair);border-radius:1rem;background:rgba(10,10,15,0.4);
  }}
  form.feed .wide{{grid-column:1/-1;display:flex;flex-wrap:wrap;gap:.6rem}}
  form.feed input{{
    flex:1 1 14rem;padding:.5rem .8rem;border:1px solid var(--rule);border-radius:.5rem;
    background:rgba(255,255,255,0.03);color:var(--ink);font:inherit;
    transition:border-color .2s,box-shadow .2s;
  }}
  form.feed input:focus{{
    outline:none;border-color:var(--accent);box-shadow:0 0 0 2px var(--accentbg);
  }}
  form.feed input::placeholder{{color:var(--faint)}}
  form.feed .hint{{grid-column:1/-1;margin:0;color:var(--faint);font-size:.78rem}}
  form.feed .hint code{{
    background:var(--field);border:1px solid var(--rule);border-radius:.3rem;
    padding:.1rem .4rem;color:var(--soft);
  }}

  .grid{{display:flex;flex-direction:column;gap:1rem}}
  .card{{
    border:1px solid var(--hair);border-radius:1rem;background:rgba(10,10,15,0.4);
    padding:1.25rem 1.5rem;box-shadow:0 10px 30px -10px rgba(0,0,0,0.5);
  }}
  .card>header{{display:flex;align-items:center;gap:.55rem;flex-wrap:wrap}}
  .card>h2{{
    margin:.6rem 0 .5rem;font-size:1rem;font-weight:600;color:var(--ink);
    overflow-wrap:anywhere;
  }}
  .id{{color:var(--faint);font-size:.76rem}}
  .counts{{margin-left:auto;color:var(--faint);font-size:.76rem;white-space:nowrap}}
  .pill{{
    padding:.2rem .6rem .2rem .5rem;border-radius:2rem;font-size:.72rem;white-space:nowrap;
    background:var(--calmbg);color:var(--calm);display:inline-flex;align-items:center;gap:.35rem;
  }}
  .pill::before{{content:"";width:.4rem;height:.4rem;border-radius:50%;background:currentColor}}
  .pill.good{{background:var(--accentbg);color:var(--accent);font-weight:500}}
  .pill.wait{{background:var(--waitbg);color:var(--wait);font-weight:500}}
  .pill.calm{{background:var(--calmbg);color:var(--calm);font-weight:500}}
  .pill.bad{{background:var(--badbg);color:var(--bad);font-weight:500}}
  .pill.dead{{background:var(--deadbg);color:var(--dead)}}
  .facts{{display:flex;flex-wrap:wrap;gap:.35rem;color:var(--faint);font-size:.76rem}}
  .chip.soft{{
    font-size:.72rem;padding:.15rem .5rem;border-radius:.4rem;
    background:transparent;border:1px solid var(--hair);color:var(--faint);
  }}
  .said{{margin:.6rem 0 0;color:var(--soft);font-size:.82rem;max-width:52rem}}

  ul.clips{{list-style:none;margin:.8rem 0 0;padding:0;border-top:1px solid var(--hair)}}
  ul.clips li{{
    display:flex;align-items:center;gap:.6rem;flex-wrap:wrap;
    padding:.5rem 0;border-bottom:1px solid var(--hair);font-size:.82rem;
  }}
  ul.clips li:last-child{{border-bottom:0}}
  ul.clips code{{color:var(--faint);font-size:.76rem}}
  ul.clips .facts{{margin-right:auto}}

  .card>footer{{display:flex;align-items:center;gap:.6rem;margin-top:.8rem}}
  button.go,a.go.link{{
    border:1px solid var(--accent);border-radius:.5rem;background:var(--accent);color:#04140e;
    font:inherit;font-size:.82rem;font-weight:600;padding:.35rem .85rem;cursor:pointer;
    text-decoration:none;transition:filter .15s;
  }}
  button.go:hover,a.go.link:hover{{filter:brightness(1.08)}}
  button.go[disabled]{{opacity:.55;cursor:default;filter:none}}
  button.quiet{{
    border:1px solid var(--rule);background:var(--field);color:var(--ink);
    border-radius:.5rem;font:inherit;font-size:.82rem;padding:.5rem 1rem;cursor:pointer;
  }}
  button.quiet:hover{{border-color:var(--soft)}}
  .msg{{font-size:.78rem;color:var(--soft)}}
  .empty{{color:var(--faint);padding:2rem 0}}
  .foot{{
    margin-top:3rem;padding-top:1rem;border-top:1px solid var(--hair);
    color:var(--faint);font-size:.78rem;max-width:52rem;line-height:1.6;
  }}
</style>
</head><body>
<div class="sheet">
  {_nav("/montage", ("/montage.json", "montage.json"))}
  <header class="top">
    <h1>{len(rows)} piece{"" if len(rows) == 1 else "s"} of footage, {clips} clip(s)</h1>
  </header>

  <form class="feed" id="feed">
    <div class="wide">
      <input name="url" type="url" placeholder="https://&hellip;/footage.mp4">
      <input name="drive" type="url" placeholder="or a Google Drive file or folder link">
    </div>
    <div class="wide">
      <input name="template" placeholder="clip template (optional)">
      <input name="campaign_id" placeholder="campaign id (optional)">
      <input name="note" placeholder="note (optional)">
    </div>
    <button class="quiet" type="submit">Take it in</button>
    <span class="msg" id="feedmsg"></span>
    <p class="hint">A URL is fetched by the address-pinned fetcher; a Drive link
      becomes one asset per video in the folder. A file on this desk goes in with
      <code>python -m cros.cli.assets --file</code> - the worker reads the path,
      and it does not share a disk with this page.</p>
  </form>

  <div class="grid">{cards}</div>

  <p class="foot">
    {waiting} of {len(rows)} can be carried further right now &middot; every button
    here queues the worker's own step and waits for nothing &middot; a clip that
    reaches <em>video review required</em> is watched and decided on
    <a href="/clips">Clips</a> &middot; CROS {_e(__version__)}
  </p>
</div>

<script>
const TOKEN = {json.dumps(board_token())};

async function call(path, body) {{
  const res = await fetch(path, {{
    method: 'POST',
    headers: {{'Content-Type': 'application/json', '{TOKEN_HEADER}': TOKEN}},
    body: JSON.stringify(body),
  }});
  const data = await res.json().catch(() => ({{}}));
  if (!res.ok) throw new Error(data.detail || ('HTTP ' + res.status));
  return data;
}}

// A step that was queued is not a step that finished. Every one of these runs
// for minutes on this machine - ninety seconds of faster-whisper, a minute and
// a half of FFmpeg - so the button says it was taken and the page reloads
// itself a little later to show where the footage got to. Reloading rather
// than patching rows in, for the reason the board gives: every figure here is
// rendered on the server and a half-patched row is a second renderer.
function later() {{ setTimeout(() => location.reload(), 4000); }}

document.querySelectorAll('button.go[data-kind]').forEach(btn => {{
  btn.onclick = async () => {{
    const card = btn.closest('.card');
    const msg = card.querySelector('footer .msg');
    btn.disabled = true;
    try {{
      const out = await call('/montage/step', {{kind: btn.dataset.kind, id: btn.dataset.id}});
      msg.textContent = out.message;
      if (out.queued) later(); else btn.disabled = false;
    }} catch (err) {{
      msg.textContent = String(err.message || err);
      btn.disabled = false;
    }}
  }};
}});

const feed = document.getElementById('feed');
feed.onsubmit = async (event) => {{
  event.preventDefault();
  const msg = document.getElementById('feedmsg');
  const button = feed.querySelector('button');
  const body = {{}};
  for (const field of feed.querySelectorAll('input')) {{
    if (field.value.trim()) body[field.name] = field.value.trim();
  }}
  if (!body.url && !body.drive) {{
    msg.textContent = 'Paste a media URL or a Drive link first.';
    return;
  }}
  button.disabled = true;
  try {{
    const out = await call('/montage/ingest', body);
    msg.textContent = out.message;
    if (out.queued) later(); else button.disabled = false;
  }} catch (err) {{
    msg.textContent = String(err.message || err);
    button.disabled = false;
  }}
}};
</script>
</body></html>"""
