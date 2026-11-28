"""The campaign board: every campaign at once, and every decision on it.

**Why this exists, when the phone already worked.** One message per campaign is
the right shape for *news* and the wrong shape for a *market*. The operator's
loop is find, judge, cut - and judging fifty-seven campaigns means comparing
them, which a chat cannot do: the rate is in message eleven, the one that pays
twice as much is in message forty, and neither is on screen at the same time. A
board is the artefact the job needs. The phone stays for what it is good at -
telling you something happened while you are not at the desk.

**It decides nothing.** Every button here is minted by
:class:`~cros.control.service.ControlPlane`, pressed through the same
``press``, spent by the same one-shot token, refused by the same kill switch
and audited into the same table as the phone's. The page is a *rendering* of
the cards the control plane produces, which is why there is no second copy of
any rule in this file: it asks the control plane to present a campaign and
draws what came back. See :mod:`cros.control.web`.

**Loopback, and the header is not decoration.** Like the rest of this API the
service binds to ``127.0.0.1``, so the network is the outer fence. The inner
one is real and worth stating: this page *changes state*, so a drive-by page in
another tab must not be able to POST to it. Every mutating route requires
``X-CROS-Board`` carrying a token the page is served with, which a cross-origin
script cannot read (it is never allowed to read our responses) and a
cross-origin form cannot set (a custom header forces a preflight we answer to
nobody). Unset in the environment, the token is minted per process - so the
board works out of the box and an open tab stops working when the API
restarts, which is the right way round.

**Reads stay open.** ``/board`` and ``/board.json`` are as unauthenticated as
``/dashboard`` is, and for the same reason: the fence is the bind address. If
this service is ever published past loopback, it needs real authentication
before it needs anything else - and that sentence is in ``dashboard.py`` and in
``app.py`` too, because it is the one that stops being true quietly.
"""

from __future__ import annotations

import html
import json
import secrets
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import lru_cache
from typing import Annotated, Any, Final

from fastapi import APIRouter, Body, Header, HTTPException, Query
from fastapi.responses import HTMLResponse

from cros import __version__
from cros.control.views import BoardPage, BoardPulse, BoardRow, ClipView
from cros.control.web import WebNotifier, board_control, board_user_id
from cros.core.config import get_settings
from cros.core.domain.rules_spec import payout_unit_phrase
from cros.core.errors import CrosError, UnauthorisedError
from cros.core.logging import get_logger
from cros.core.ports.notification import ActionButton
from cros.core.scoring.models import BlockerKind
from cros.infrastructure.postgres.board import board_store
from cros.infrastructure.postgres.session import session_scope

logger = get_logger(__name__)

router = APIRouter(tags=["board"])

#: The header a mutating request must carry. See the module docstring - it is
#: an anti-CSRF measure, not authentication, and the difference matters: it
#: stops another origin acting *as* the operator's browser and does nothing
#: about somebody who can already reach this port.
TOKEN_HEADER = "X-CROS-Board"  # noqa: S105 - a header name, not a secret

#: The buckets the board offers, in the order it offers them. ``open`` first
#: because it is the one somebody scanning for work wants - everything that has
#: not been decided, which is not any single state.
BUCKETS: tuple[tuple[str, str], ...] = (
    ("open", "Open"),
    ("waiting", "Needs you"),
    ("unread", "Unread"),
    ("live", "Live"),
    ("closed", "Closed"),
    ("all", "All"),
)

#: The states a campaign is in *while the gate walk is running*, in the order
#: it walks them, each with what it is doing. Measured on this machine on
#: 2026-10-02: one Approve is twenty-five minutes and 37 ``llama3.1`` calls at
#: 38-78s each, and for all twenty-five minutes the board drew a neutral pill,
#: an empty button row and nothing else. That is the whole of "approve ne fait
#: rien" - the press worked, the walk ran, and the page never said so.
#:
#: One dict, read twice: it is the pill's word (through ``STATE_WORDS`` below)
#: and the walk line's step. Two lists of the same five states would be two
#: lists to remember on the day a sixth is added.
_GATE_STEPS: dict[str, str] = {
    "ETHICAL_REVIEW": "checking the ethics",
    "LEGAL_REVIEW": "checking the law",
    "RISK_REVIEW": "checking the risk",
    "ELIGIBILITY_CHECK": "checking we are eligible",
    "SCORING": "pricing it",
}

#: How a state reads to a person, where the enum's own word would mislead. Only
#: the ones that need it: ``ACTIVE`` and ``COMPLETED`` say what they mean.
STATE_WORDS: dict[str, str] = {
    **_GATE_STEPS,
    "DISCOVERED": "found, unread",
    "DEDUPED": "unread",
    "PARSED": "read",
    "REVIEW_REQUIRED": "needs you",
    "RECOMMENDED": "recommended",
    "HUMAN_APPROVED": "approved",
    "MANUAL_JOIN_REQUIRED": "join it yourself",
    "NOT_ELIGIBLE": "not eligible",
    "HUMAN_REJECTED": "you rejected it",
    "REJECTED_ETHICAL": "refused, ethics",
    "REJECTED_LEGAL": "refused, legal",
    "REJECTED_RISK": "refused, risk",
}

#: Which colour a state's pill takes. Four classes, not twenty-two: a person
#: scanning wants "mine to answer" / "working on it" / "over" / "nothing to do
#: about it yet", and a palette with one entry per state is a legend to
#: memorise. ``_RUNNING_LOOK`` was the missing one - a gate walk used to take
#: the same neutral pill as a campaign nobody had looked at.
_WAITING_LOOK = ("REVIEW_REQUIRED", "RECOMMENDED", "HUMAN_APPROVED", "MANUAL_JOIN_REQUIRED")
_RUNNING_LOOK = tuple(_GATE_STEPS)
_DEAD_LOOK = (
    "REJECTED_ETHICAL",
    "REJECTED_LEGAL",
    "REJECTED_RISK",
    "NOT_ELIGIBLE",
    "HUMAN_REJECTED",
    "EXPIRED",
    "ABANDONED",
    "KILLED",
)


@lru_cache(maxsize=1)
def board_token() -> str:
    """The token the page is served with and mutating routes demand.

    Configured, it is stable across restarts, which is what a script driving
    the JSON API needs. Unconfigured, it is minted once per process: the board
    works with no setup, and a tab left open across a restart stops being able
    to change anything until it is reloaded. That is the failure everybody
    wants - a reload - rather than a board that refuses to do anything until
    somebody reads a docstring.
    """
    configured = get_settings().board_token.get_secret_value().strip()
    return configured or secrets.token_urlsafe(32)


def _authorise(token: str | None) -> int:
    """Refuse anything that did not come from the page, and say who is acting.

    Two refusals, and they are different situations: a request with no valid
    token is somebody else's page talking to ours, and a valid token with no
    operator configured is *this* board with nobody authorised to act - the
    same fail-closed rule ``control_operator_ids`` carries, reached from the
    other side.
    """
    if not token or not secrets.compare_digest(token, board_token()):
        raise HTTPException(status_code=403, detail="This request did not come from the board.")
    user_id = board_user_id()
    if user_id is None:
        raise HTTPException(
            status_code=503,
            detail="Nobody is authorised to decide anything: CROS_CONTROL_OPERATOR_IDS is empty.",
        )
    return user_id


# =============================================================================
# JSON
# =============================================================================


@router.get("/board.json")
def board_json(
    bucket: str = Query("open"),
    search: str | None = Query(None),
    limit: int = Query(60, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    """The board as data, so the page is never the only way to read it."""
    with session_scope() as session:
        page = board_store.page(session, bucket=bucket, search=search, limit=limit, offset=offset)
    return _page_json(page)


def _page_json(page: BoardPage) -> dict[str, Any]:
    return {
        "at": datetime.now(UTC).isoformat(),
        "version": __version__,
        "bucket": page.bucket,
        "search": page.search,
        "total": page.total,
        "offset": page.offset,
        "next_offset": page.next_offset,
        "counts": page.counts,
        "rows": [_row_json(row) for row in page.rows],
    }


def _row_json(row: BoardRow) -> dict[str, Any]:
    return {
        "campaign_id": str(row.campaign_id),
        "title": row.title,
        "state": row.state,
        "state_word": STATE_WORDS.get(row.state, row.state.replace("_", " ").lower()),
        "state_reason": row.view.state_reason,
        "advertiser": row.view.advertiser,
        "site": row.site_name,
        "source": row.source,
        "url": row.view.url,
        "discovered_at": row.discovered_at.isoformat(),
        "last_update": (row.last_update or row.discovered_at).isoformat(),
        "ends_at": row.view.ends_at.isoformat() if row.view.ends_at else None,
        "parsed": row.parsed,
        "needs_review": row.needs_review,
        "summary": row.summary,
        "niches": list(row.niches),
        "rate": _num(row.rate),
        "currency": row.currency,
        "payout_model": row.payout_model,
        "pool_total": _num(row.pool_total),
        "minimum_views": row.minimum_views,
        "platforms": list(row.platforms),
        "platform_rates": [
            {"platform": platform, "rate": _num(rate)} for platform, rate in row.platform_rates
        ],
        "unparsed_clauses": list(row.view.unparsed_clauses),
        "listing_facts": [{"label": label, "value": value} for label, value in row.listing_facts],
        # Whether a gate walk is running on this campaign, which step, and
        # since when - ``None`` when nothing is in flight. On every row rather
        # than only on the opened card, because a script polling the board is
        # the reader most likely to mistake a walk for a stall.
        "running": _walk(row),
        "materials": [{"label": label, "url": url} for label, url in row.materials],
        "score": _score_json(row),
        "decision": _decision_json(row),
    }


def _decision_json(row: BoardRow) -> dict[str, Any] | None:
    """The 0-100 decision, as the card draws it and in the same words.

    ``ScoreCard.payload()`` verbatim, with nothing composed on top. The page
    renders the same three figures from the same object, so a script reading the
    board and a person reading the card cannot disagree - which is the rule the
    walk line is already held to: **this page has one renderer.**

    ``None`` means no spec on file, or that the scoring layer is not importable
    on this machine. Deliberately not an object full of zeroes: a reader has to
    be able to tell "nothing to judge" from "judged and bad", and that is the one
    distinction this whole subsystem is built around.
    """
    card = row.decision
    return None if card is None else card.payload()


def _score_json(row: BoardRow) -> dict[str, Any] | None:
    score = row.view.score
    if score is None:
        return None
    confidence = getattr(score, "confidence", None)
    expected_value = getattr(score, "expected_value", None)
    return {
        # CampaignScore's field is `verdict`, not `decision` - the getattr
        # default made every card report "" instead of raising, the same
        # shape as the two defects below.
        "decision": str(getattr(score, "verdict", "")),
        # A Money, not a bare Decimal - unlike every other field here, which
        # board_store has already reduced to plain numbers at the query. This
        # is the one place _row_json touches the domain CampaignScore itself.
        "expected_value": None if expected_value is None else _num(expected_value.amount),
        # **Three numbers, because one of them is the answer and it is not the
        # first.** ``break_even_views`` is what covers the cost of making the
        # clip; ``brief_minimum_views`` is what the campaign pays nothing below.
        # The page has always printed the harder of the two and this block sent
        # only the softer - so a campaign whose brief pays nothing under 100,000
        # views went out as "break_even_views: 22", and a reader who believed it
        # would think a clip needed twenty-two views to be worth making.
        #
        # The same reasoning as ``estimate`` below, which this file already
        # states: a script reading the board is the reader most likely to treat
        # a number as settled, and it has no caveat in front of it the way the
        # card does. ``break_even_views`` stays, because it is a real figure and
        # removing it would break a reader that wanted the cost recovery on its
        # own; ``required_views`` is the one to act on.
        "break_even_views": getattr(score, "break_even_views", None),
        "brief_minimum_views": getattr(score, "brief_minimum_views", None),
        "required_views": getattr(score, "required_views", None),
        # Which of the two floors dominates, so a reader does not have to
        # recompute the comparison to find out what it is looking at.
        "binding_floor": getattr(score, "binding_floor", None),
        "confidence": None if confidence is None else str(confidence),
        # Whether the scoring gate wrote this or the board priced it just now.
        # On the JSON as well as on the page: a script reading the board is the
        # reader most likely to treat a number as settled, and it has no caveat
        # in front of it the way the card does.
        "estimate": row.view.score_is_estimate,
    }


def _num(value: Decimal | float | None) -> float | None:
    """A figure for JSON, or ``None``. Never ``0`` standing in for an absence."""
    return None if value is None else float(value)


@router.get("/board/campaign/{campaign_id}")
def campaign_card(campaign_id: uuid.UUID) -> dict[str, Any]:
    """One campaign, with the buttons its current state allows.

    The tokens are minted by ``ControlPlane.present`` - the same call the phone
    makes - and the message it would have sent is read back off the notifier
    rather than re-rendered here. So the text on the board is the text on the
    phone, and a rule that changes one changes both.

    **Opening a campaign mints tokens.** That is the same trade the phone makes
    every time a card is drawn, and the tokens expire; nothing is decided by
    minting one.
    """
    user_id = board_user_id()
    control, notifier = board_control()
    try:
        control.present(campaign_id, to_user_id=user_id)
    except CrosError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    with session_scope() as session:
        row = board_store.get(session, campaign_id)
    if row is None:  # pragma: no cover - present would have raised first
        raise HTTPException(status_code=404, detail="campaign not found")

    return {"row": _row_json(row), **_spoken(notifier)}


@router.get("/board/clips")
def clip_queue(limit: int = Query(12, ge=1, le=50), offset: int = Query(0, ge=0)) -> dict[str, Any]:
    """Clips waiting to be watched, each with its video and its buttons.

    The video travels as a presigned link rather than as bytes, which is the
    one thing a browser can do that Telegram could not on this deployment: the
    object store is on loopback and so is the operator. See
    ``WebNotifier.fetches_media_urls``.
    """
    user_id = board_user_id()
    control, _ = board_control()
    page = control.clip_queue(limit=limit, offset=offset)

    clips: list[dict[str, Any]] = []
    for view in page.views:
        # One notifier per clip, so the card and the buttons that came back
        # belong to that clip and not to whichever was presented last.
        one_control, one_notifier = board_control()
        try:
            one_control.present_clip(view.clip_id, to_user_id=user_id)
        except CrosError as exc:  # pragma: no cover - a clip deleted mid-page
            logger.info("board.clip_unpresentable", clip_id=str(view.clip_id), error=str(exc))
            continue
        clips.append({**_clip_json(view), **_spoken(one_notifier)})

    return {
        "total": page.total,
        "offset": page.offset,
        "next_offset": page.next_offset,
        "clips": clips,
    }


def _clip_json(view: ClipView) -> dict[str, Any]:
    return {
        "clip_id": str(view.clip_id),
        "state": view.state,
        "content_type": view.content_type,
        "template": view.template,
        "duration_s": view.duration_s,
        "frame": view.frame,
        "campaign_title": view.campaign_title,
        "state_reason": view.state_reason,
        "hook_card": view.hook_card,
        "edit_notes": list(view.edit_notes),
        "has_video": view.has_video,
        "original": view.original,
        "originality_says": view.originality_says,
    }


def _spoken(notifier: WebNotifier) -> dict[str, Any]:
    """What the control plane said, as the page needs it.

    The last message is the card; anything before it is context the control
    plane sent first - the unparsed clauses, which are obligations and are
    deliberately not folded into the card.
    """
    if not notifier.sent:
        return {"card": None, "notes": [], "buttons": [], "media": None}
    delivered, message = notifier.sent[-1]
    return {
        "card": message.text,
        "notes": [earlier.text for _, earlier in notifier.sent[:-1] if earlier.text],
        "buttons": [_button_json(button) for button in message.buttons],
        "media": message.media_key,
        "message": {"chat_id": delivered.chat_id, "message_id": delivered.message_id},
    }


def _button_json(button: ActionButton) -> dict[str, str]:
    return {"action_id": str(button.action_id), "label": button.label}


@router.post("/board/press")
def press(
    payload: Annotated[dict[str, str], Body()],
    token: Annotated[str | None, Header(alias=TOKEN_HEADER)] = None,
) -> dict[str, Any]:
    """Press one button, through the same path the phone presses it.

    A refusal is a 200 with ``applied: false``, not an error status. A stale
    button is an ordinary event in a system where a card can sit on a screen
    for a day, and the operator needs the sentence explaining what happened -
    which an HTTP error would turn into a red toast with no content.
    """
    user_id = _authorise(token)
    try:
        action_id = uuid.UUID(str(payload.get("action_id", "")))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="action_id must be a uuid") from exc

    control, notifier = board_control()
    try:
        outcome = control.press(action_id, by_user_id=user_id)
    except UnauthorisedError as exc:
        # Not the same thing as a refused press, and it must not be dressed as
        # one: this is the board acting as somebody the control plane does not
        # know, which is a misconfiguration rather than a decision.
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except CrosError as exc:
        # A spent or expired token, a kill switch thrown, a campaign that
        # moved. All of them are things the operator has to read, so they come
        # back as text rather than as a status code.
        return {"applied": False, "message": str(exc), "question": None}

    return {
        "applied": outcome.applied,
        "message": outcome.message,
        "entity_type": outcome.entity_type,
        "entity_id": str(outcome.entity_id),
        "from_state": outcome.from_state,
        "to_state": outcome.to_state,
        "dispatched": outcome.dispatched,
        "question": _question(notifier),
        "follow_with_post": (
            str(outcome.follow_with_post) if outcome.follow_with_post is not None else None
        ),
    }


def _question(notifier: WebNotifier) -> dict[str, Any] | None:
    """The question a press asked, addressed so an answer can find it.

    A prompt is routed back by the pair its question was delivered under, so
    those ids go to the page and come back with the answer. Nothing else the
    control plane said is a question, which is why this looks for the flag
    rather than assuming the last message is one.
    """
    for delivered, message in reversed(notifier.sent):
        if message.force_reply:
            return {
                "chat_id": delivered.chat_id,
                "message_id": delivered.message_id,
                "text": message.text,
                "placeholder": message.input_placeholder,
                # A default answer where the question has one, so Approve is the
                # one press the operator asked for. It arrives in the box, shown
                # and editable, because the sentence it writes is the only record
                # of why a flag was released.
                "prefill": message.suggested_reply,
            }
    return None


@router.post("/board/answer")
def answer(
    payload: Annotated[dict[str, Any], Body()],
    token: Annotated[str | None, Header(alias=TOKEN_HEADER)] = None,
) -> dict[str, Any]:
    """Answer a question a press asked - a reason, a URL, a view count.

    ``matched: false`` is the ordinary "that answers nothing of ours", exactly
    as it is on the phone, and it is not an error either: a question that has
    already been answered or has expired leaves the operator needing a
    sentence, not a status code.
    """
    user_id = _authorise(token)
    text = str(payload.get("text", "")).strip()
    if not text:
        raise HTTPException(status_code=400, detail="text must not be empty")
    try:
        chat_id = int(payload["chat_id"])
        message_id = int(payload["message_id"])
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="chat_id and message_id are required") from exc

    control, _ = board_control()
    try:
        outcome = control.reply(
            chat_id=chat_id, message_id=message_id, text=text, by_user_id=user_id
        )
    except UnauthorisedError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except CrosError as exc:
        return {"matched": True, "applied": False, "message": str(exc)}

    if outcome is None:
        return {
            "matched": False,
            "applied": False,
            "message": "That answers no question this board is waiting on.",
        }
    return {
        "matched": True,
        "applied": outcome.applied,
        "spent": outcome.spent,
        "message": outcome.message,
        "entity_type": outcome.entity_type,
        "entity_id": str(outcome.entity_id),
    }


@router.get("/board/pulse")
def pulse() -> dict[str, Any]:
    """Whether the board has changed since a tab drew it.

    **The endpoint that makes new campaigns appear without anybody asking.** An
    open board polls this, compares the fingerprint with the one it was rendered
    with, and reloads itself when they differ - so a campaign a sweep found at
    04:00 is on screen at 04:00 rather than the next time somebody happens to
    press F5.

    Deliberately not ``/board.json``: that is sixty rows, each carrying a spec
    lookup, a score lookup and an estimate priced on the spot, and asking it
    every twenty seconds to find out whether a sixty-first campaign arrived
    would price the whole board to answer a yes/no question. This is one
    group-by and two aggregates.

    A read, so no token: the same fence as ``/board.json``, which is the bind
    address. It exposes counts and two timestamps and nothing about any campaign.
    """
    with session_scope() as session:
        beat = board_store.pulse(session)
    return {
        "at": datetime.now(UTC).isoformat(),
        "fingerprint": beat.fingerprint,
        "counts": dict(beat.counts),
        "newest_discovery": (
            None if beat.newest_discovery is None else beat.newest_discovery.isoformat()
        ),
        "latest_change": (None if beat.latest_change is None else beat.latest_change.isoformat()),
    }


@router.post("/board/refresh")
def refresh(token: Annotated[str | None, Header(alias=TOKEN_HEADER)] = None) -> dict[str, Any]:
    """Go and look for campaigns now, on every source this deployment watches.

    **Why a button, when everything here already runs on a timer.** The site
    sweep and the listing sweep fire once a day, which is the right interval for
    a machine and the wrong one for a person who has just been told about a
    platform and wants to see it on the board. Until this existed the only way
    to bring a sweep forward was a shell - which is to say, somebody else's
    shell - and the operator asked for that to stop being a condition of finding
    work.

    It runs **what beat runs**, from beat's own table: :func:`discovery_runs` is
    the single list of sources, and a press dispatches the enabled ones. A
    source that is switched off is *reported* rather than quietly skipped,
    because "nothing new" and "nothing was looked at" are different answers and
    only one of them is worth pressing again.

    The sweep tick afterwards is what *reads* what the scrape found: discovery
    puts a campaign on the board unread, and the sweeper is what walks it into a
    rate and a verdict. It is brought forward here for the same reason the
    scrape is - nothing else about it changes, including the batch size, which
    is one campaign a tick because a walk against the local model is nineteen
    model calls at about a minute each.

    It decides nothing, which is why it is here at all: ingest, dedupe, parse,
    and stop where a human is owed a decision. No campaign is approved, rejected
    or released by any of it.
    """
    _authorise(token)
    from cros.infrastructure.workers.celery_app import celery_app, discovery_runs

    runs = discovery_runs(get_settings())
    looked: list[str] = []
    skipped = [{"what": run.label, "why": run.off_because} for run in runs if not run.enabled]
    try:
        for run in (run for run in runs if run.enabled):
            # By name, never by import: the API process has no reason to load
            # the discovery stack to ask for it to be run, and the names are
            # asserted against the registry by a test - an unregistered name is
            # a message the worker discards, which is the one failure this
            # project has paid for twice.
            celery_app.send_task(run.task)
            looked.append(run.label)
        # And the step that reads what was found. Queued last so a scrape that
        # ingests something is ahead of the sweep that would walk it, which
        # saves the campaign a full sweeper interval on a good day and costs
        # nothing on a bad one.
        celery_app.send_task("cros.default.sweep")
    except Exception as exc:  # pragma: no cover - broker down
        logger.warning("board.refresh_dispatch_failed", error=str(exc))
        return {
            "queued": [],
            "skipped": skipped,
            "swept": False,
            "message": f"The queue did not take it - the worker or Redis is not running. ({exc})",
        }

    logger.info("board.refresh", looked=looked, skipped=[item["what"] for item in skipped])
    return {
        "queued": looked,
        "skipped": skipped,
        "swept": True,
        "message": _refresh_message(looked, skipped),
    }


@router.post("/board/switch")
def switch(
    payload: Annotated[dict[str, Any], Body()],
    token: Annotated[str | None, Header(alias=TOKEN_HEADER)] = None,
) -> dict[str, Any]:
    """Throw the kill switch, or release it.

    **Why this route exists.** Until 2026-09-29 the only way to stop CROS was
    ``/kill`` on Telegram, so deleting that transport would have left the
    system with a switch it could read on ``/status`` and no way to throw -
    an emergency stop reachable only from a shell is not an emergency stop.
    The decision itself is unchanged and is not taken here: this calls
    :meth:`~cros.control.service.ControlPlane.kill`, the same method the phone
    called, which authorises the operator, writes the audit row and refuses
    exactly as it always did. A transport decides nothing.

    **A reason is required in both directions**, which is the rule the switch
    has always had. Releasing needs one for the same reason throwing does: the
    audit row answers "why is this running again", and "no reason given" is not
    an answer anybody can act on later.

    Not idempotent-by-silence: throwing a switch already thrown is reported as
    such rather than pretended into a fresh event, because two operators each
    believing they stopped it is exactly the confusion the audit log exists to
    settle.
    """
    user_id = _authorise(token)
    active = bool(payload.get("active"))
    reason = str(payload.get("reason", "")).strip()
    if not reason:
        raise HTTPException(
            status_code=400,
            detail="A reason is required, in both directions - it is what the audit row carries.",
        )

    control, _ = board_control()
    already = control.kill_switch_state()
    if already.active == active:
        return {
            "applied": False,
            "active": already.active,
            "message": (
                "The switch is already thrown - nothing changed."
                if active
                else "The switch is already released - nothing changed."
            ),
        }

    try:
        state = (
            control.kill(reason=reason, by_user_id=user_id)
            if active
            else control.resume(reason=reason, by_user_id=user_id)
        )
    except UnauthorisedError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except CrosError as exc:
        return {"applied": False, "active": already.active, "message": str(exc)}

    return {
        "applied": True,
        "active": state.active,
        "message": (
            "Stopped. Nothing critical will run until this is released."
            if state.active
            else "Released. Critical work may run again."
        ),
    }


def _refresh_message(looked: list[str], skipped: list[dict[str, str]]) -> str:
    """One sentence saying what is being read and what is not.

    Both halves, always. A refresh that looked at two sources out of three and
    said only "looking now" is how an operator ends up waiting all afternoon for
    a mailbox nobody is polling.
    """
    if not looked:
        off = "; ".join(f"{item['what']} ({item['why']})" for item in skipped)
        return f"Nothing is being watched, so nothing was looked at: {off}."
    reading = ", ".join(looked)
    sentence = f"Looking now at {reading}. New campaigns appear here by themselves."
    if skipped:
        off = "; ".join(f"{item['what']} ({item['why']})" for item in skipped)
        sentence += f" Not looked at: {off}."
    return sentence


# =============================================================================
# The page
#
# **A board, not a statement.** ``dashboard.py`` renders a ledger and borrows
# from a printed account: ruled lines, one large number, everything quiet. This
# is the other kind of page - a working surface somebody scans for the next
# thing to do - so it borrows from a job board: one card per campaign, the rate
# where the eye lands first, and the state as a pill you can pick out of forty
# without reading a word.
#
# The two share their palette and their typefaces on purpose. They are one
# system seen from two sides, and a second visual language would make them look
# like two products stitched together.
#
# Hand-written HTML and one inline script, no build step and no framework: the
# page is a list, a filter and a fetch, and every dependency this project does
# not take is one that cannot go stale in a container nobody rebuilds.
# =============================================================================


#: The four pages, in the order every page lists them.
#:
#: **One tuple because there was one nav per page and they disagreed.** The
#: clip queue offered "Campaigns / Money / JSON" - three links, its own names
#: for two of the pages and no way to reach Accounts at all - while the board
#: and the accounts page offered four and the ledger offered four somewhere
#: else on the screen. Pressing Clips therefore replaced the navigation rather
#: than moving within it, which is the one thing navigation must never do.
#:
#: Adding a page is adding a line here, and it appears on all of them at once.
NAV_PAGES: Final[tuple[tuple[str, str], ...]] = (
    ("/board", "Board"),
    # The simple way to a video (2026-11-27): one button per campaign, for a
    # friend on his own PC and for the boss. Montage stays for the detail.
    ("/make", "Make a video"),
    # In pipeline order, not alphabetical: a campaign is decided on the board,
    # its footage is carried to a clip on the montage page, and the clip is
    # watched on Clips. The bar reads as the job does.
    ("/montage", "Montage"),
    ("/clips", "Clips"),
    ("/dashboard", "Earnings"),
    ("/accounts", "Accounts"),
    # The PCs that make a maker's videos (2026-11-27), last: it is about the
    # machine, not the job.
    ("/account/agent", "PCs"),
)

#: The name the operator gave the board, drawn at the left of every bar. Here
#: rather than inline in ``_nav`` so the one place it is spelled is beside the
#: pages it names, already escaped.
_WORDMARK: Final[str] = "LILK&#39;S CLIPPING"

#: How long a campaign carries the "new" badge after CROS first found it. One
#: day, because the operator's question is "did this appear since I last
#: looked", and they look daily. The page re-checks it every minute in the
#: viewer's clock, so the badge drops on time on a tab nobody reloads.
_NEW_FOR: Final[timedelta] = timedelta(hours=24)
_NEW_FOR_MS: Final[int] = int(_NEW_FOR.total_seconds() * 1000)

#: What every page's navigation looks like. Lives beside ``_BASE_CSS`` and is
#: served by the same pages, so the bar cannot drift in style either.
_NAV_CSS = """  /* Wraps by whole items whenever a row is too narrow, at any width: the bar
     has seven pages since 2026-11-28, and a label squeezed onto three lines
     ("Make / a / video") was what a narrower sheet drew instead. */
  nav.cros{
    display:flex;flex-wrap:wrap;align-items:center;gap:.5rem 1.5rem;font-size:.9rem;
    padding-bottom:1rem;margin-bottom:1.4rem;border-bottom:1px solid rgba(255,255,255,0.06);
  }
  nav.cros .logo{
    font-size:1.4rem;font-family:Newsreader,Georgia,serif;font-weight:700;
    color:var(--ink);letter-spacing:0.05em;text-shadow:0 0 10px rgba(255,255,255,0.2);
  }
  nav.cros a, nav.cros .logo, nav.cros form.signout button{white-space:nowrap}
  nav.cros a{
    color:var(--soft);text-decoration:none;border-bottom:2px solid transparent;
    padding-bottom:0.2rem;transition:all 0.15s;font-weight:500;
  }
  nav.cros a:hover{color:var(--ink);border-color:rgba(255,255,255,0.2);}
  nav.cros a.on{
    color:var(--accent);border-color:var(--accent);
    text-shadow:0 0 8px rgba(56,189,248,0.4);
  }
  /* The raw endpoints, pushed to the far end and set in a monospace face so
     the eye can tell a page from a document before clicking, not after. */
  nav.cros a.raw{
    font-family:ui-monospace,"SF Mono",Menlo,monospace;font-size:.78rem;
    font-weight:400;opacity:.6;
  }
  nav.cros a:not(.raw) + a.raw{margin-left:auto}
  nav.cros form.signout{margin:0}
  nav.cros form.signout button{
    background:none;border:1px solid rgba(255,255,255,0.15);border-radius:2rem;
    color:var(--soft);font:inherit;font-size:.78rem;padding:.15rem .7rem;cursor:pointer;
  }
  nav.cros form.signout button:hover{color:var(--ink);border-color:rgba(255,255,255,0.35)}
  /* At phone width one row cannot hold the wordmark and five pages: measured
     2026-10-22 at 390px, Earnings, Accounts and Sign out were cut off and could
     not be reached. The wordmark takes its own line, the pages wrap, and the
     raw JSON links - a desktop tool - step aside. */
  @media (max-width:52rem){
    nav.cros{flex-wrap:wrap;gap:.5rem 1.1rem}
    nav.cros .logo{flex-basis:100%;font-size:1.2rem}
    nav.cros a.raw{display:none}
    nav.cros form.signout{margin-left:auto}
  }
"""


def _nav(current: str, *raw: tuple[str, str]) -> str:
    """The navigation bar, identical on every page that draws it.

    ``current`` is the path of the page drawing it, which is the only thing
    that differs between them - that, and the page's own JSON endpoint, which
    each one passes as ``raw`` because "the data behind *this* page" is the one
    link that cannot be the same everywhere.
    """
    links = "".join(
        '<a{on} href="{path}">{label}</a>'.format(
            on=' class="on"' if path == current else "", path=path, label=_e(label)
        )
        for path, label in NAV_PAGES
    )
    extra = "".join(f'<a class="raw" href="{_e(href)}">{_e(label)}</a>' for href, label in raw)
    # A form, not a link: signing out is a POST so that an <img> on some other
    # page cannot do it to you.
    signout = (
        '<form class="signout" method="post" action="/logout">'
        '<button type="submit">Sign out</button></form>'
    )
    return (
        f'<nav class="cros"><div class="logo">{_WORDMARK}</div>{links}'
        f'<a class="raw" href="/status">status.json</a>{extra}{signout}</nav>'
    )


#: The palette, the type and the page frame, shared by every operator-facing
#: page this module serves. One deliberate dark look, not a light one with a
#: dark fallback: the operator asked this to read like a trading-terminal
#: board (ClipRadar named as the reference), and that reference has no light
#: mode either - matching it is the point, not a compromise from it.
_BASE_CSS = """  :root {
    --bg: #09090b; 
    --panel: rgba(15, 15, 20, 0.65); 
    --row-hover: rgba(255, 255, 255, 0.04); 
    --field: rgba(24, 24, 27, 0.4);
    --ink: #f8fafc; 
    --soft: #94a3b8; 
    --faint: #475569;
    --rule: rgba(255, 255, 255, 0.12); 
    --hair: rgba(255, 255, 255, 0.06);
    --accent: #38bdf8; --accentbg: rgba(56, 189, 248, 0.15);
    --wait: #fbbf24; --waitbg: rgba(251, 191, 36, 0.15);
    --calm: #818cf8; --calmbg: rgba(129, 140, 248, 0.15);
    --dead: #64748b; --deadbg: rgba(100, 116, 139, 0.15);
    --run: #38bdf8; --runbg: rgba(56, 189, 248, 0.15);
    --bad: #fb7185; --badbg: rgba(251, 113, 133, 0.15);
  }
  *{box-sizing:border-box}
  body{
    margin:0;
    background:
      radial-gradient(circle at top right, #17132b, #09090b 50%),
      radial-gradient(circle at bottom left, #0d1b2a, #09090b 50%);
    background-color: var(--bg);
    background-attachment: fixed;
    color:var(--ink);
    font:400 15px/1.6 Archivo,"Segoe UI",system-ui,sans-serif;
    -webkit-font-smoothing:antialiased;
  }
"""


def _e(text: object) -> str:
    """Escape. Every string here came from somebody else's web page."""
    return html.escape(str(text), quote=True)


def _rate_cell(row: BoardRow) -> str:
    """What it pays, and the single most important absence on the board.

    A brief that quantified nothing gets the word, not a zero: "unread" and
    "pays nothing" are opposite facts and only one of them is a reason to skip
    a campaign.

    **A campaign that pays three different numbers is shown as a range.**
    ``row.rate`` is the *lowest* of the platform rates, by ``PayoutTerms``' own
    rule, and that rule is right where it is used: a gate must price the worst
    case. It is wrong as a headline. Measured on the campaigns on file
    2026-09-29: 118 carry more than one platform rate, **16 of those pay
    different amounts on different platforms, the widest by a factor of ten** -
    so a card read "0.10" for a campaign paying 1.00 on Instagram, in the
    largest type on the page, with the 1.00 in small grey text underneath. An
    operator scanning 135 campaigns skips that one, and skipping it is the
    decision this board exists to inform.

    The lowest figure still decides everything; it is only the *display* that
    stops claiming to be the rate when there is no single rate.
    """
    if row.rate is None:
        word = "not read yet" if not row.parsed else "no rate stated"
        return f'<div class="rate none">{word}</div>'

    unit = payout_unit_phrase(row.payout_model)
    extra = ""
    amount = f"{row.rate:,.2f}"
    if len(row.platform_rates) > 1:
        pairs = " &middot; ".join(
            f"{_e(platform)} {rate:,.2f}" for platform, rate in row.platform_rates
        )
        extra = f'<div class="rates">{pairs}</div>'
        rates = [rate for _platform, rate in row.platform_rates]
        low, high = min(rates), max(rates)
        if high > low:
            # An en dash, not a hyphen: this is a range, and "0.10-1.00" beside
            # a currency reads as arithmetic.
            amount = f"{low:,.2f}&ndash;{high:,.2f}"
    return (
        f'<div class="rate"><span class="amt">{amount}</span>'
        f'<span class="cur">{_e(row.currency)}</span>'
        f'<span class="unit">{_e(unit)}</span></div>{extra}'
    )


#: What the engine concluded, in the words the board prints it in, and the class
#: that colours it. Three verdicts, because ``ScoreVerdict`` has three and they
#: must not read alike: "not worth it" is a decision and "cannot say" is the
#: absence of one.
_VERDICT_WORDS: Final[Mapping[str, tuple[str, str]]] = {
    "VIABLE": ("worth doing", "good"),
    "NOT_WORTHWHILE": ("not worth it", "bad"),
    "UNSCOREABLE": ("cannot price it", "unsure"),
}


def _score_cell(row: BoardRow) -> str:
    """The verdict and the threshold behind it, or nothing at all.

    **An estimate says so on its face.** A campaign parked before the scoring
    gate is priced on the spot now rather than left blank - that was the whole
    of "not all of them have scores" - but a number computed while a campaign
    sits in review is not the gate's verdict on it, and a board that printed
    the two identically would be inviting exactly the wrong conclusion. Hence
    the marker, and hence ``score_is_estimate`` travelling on the view rather
    than being guessed here from the state.

    Empty for a campaign nobody has read: there is no spec to price, and the
    rate cell already says "not read yet" on the line above.
    """
    score = row.view.score
    if score is None:
        return ""

    word, look = _VERDICT_WORDS.get(str(score.verdict), (str(score.verdict).lower(), "unsure"))
    parts = [f'<span class="v {look}">{_e(word)}</span>']
    if score.required_views is not None:
        parts.append(f'<span class="be">{score.required_views:,} views to break even</span>')
    if row.view.score_is_estimate:
        parts.append(
            '<span class="est" title="Priced from the brief as it stands. The scoring '
            'gate has not run on this campaign.">estimate</span>'
        )
    return f'<div class="score">{"".join(parts)}</div>'


#: ``Recommendation`` -> the word the card prints and the class that colours it.
#: Not the enum's own spelling: ``REVIEW`` on a card already at
#: ``REVIEW_REQUIRED`` would read as the state repeated, and what the operator
#: needs to know is that it is *not* approvable yet and why.
_ADVICE_WORDS: Final[Mapping[str, tuple[str, str]]] = {
    "APPROVE": ("approvable", "good"),
    "REVIEW": ("not approvable yet", "unsure"),
    "REJECT": ("refuse it", "bad"),
}

#: What RULE COVERAGE's two values mean, in words beside the figure.
#:
#: **The percentage is kept and the words are added, rather than one replacing
#: the other.** The figure is what the dry run prints, what ``board.json``
#: carries and what the operator asked for by name, so removing it would make
#: the screen disagree with every other surface. But 0% and 100% are the only
#: two values it has - the engine is binary on purpose, because "two of three
#: documents read" is not two thirds of the rules when the unread one may be the
#: one that says *only creators located in Mexico* - and a bare percentage
#: invites exactly the reading that a third value exists.
_COVERAGE_WORDS: Final[Mapping[int, tuple[str, str]]] = {
    100: ("every governing document is read", "good"),
    0: ("a governing document has not been read", "bad"),
}


def _decision_cell(row: BoardRow) -> str:
    """SCORE, CONFIDENCE and RULE COVERAGE, and what stands between them and Approve.

    **Three figures, never one, and that is the whole reason this block is not a
    number beside the rate.** ``79 / 85 / 100%`` and ``73 / 73 / 0%`` are two
    different situations: the first is a campaign worth doing whose rules we have
    read, the second is a campaign whose economics look fine and whose rules
    nobody has opened. One number has to choose which question it answers and
    answers the other one wrongly - so the card prints all three, each labelled,
    and the operator asked for that distinction to be *extrêmement claire*.

    Empty for a campaign with no spec on file. There is nothing to judge, the
    rate cell says *nobody has read this brief yet* two lines above, and a block
    of anchored figures would read as a verdict on a brief nobody has opened.

    **The reason is printed, not just the recommendation.** "not approvable yet"
    with nothing after it is the shape of a dead button - the complaint that
    produced the walk line below this one - so the blocker that decides it is
    named, REJECT ahead of REVIEW because a veto outranks a wait. The rest are
    counted rather than listed: 179 campaigns carry ``SPEC_INCOMPLETE`` as well
    as everything else, and a card listing eight blockers is a card nobody reads.
    """
    card = row.decision
    if card is None:
        return ""

    advice, look = _ADVICE_WORDS.get(
        card.recommendation.value, (card.recommendation.value.lower(), "unsure")
    )
    cover_words, cover_look = _COVERAGE_WORDS.get(
        card.coverage, (f"coverage {card.coverage}%", "unsure")
    )

    figures = (
        f'<div class="fig"><span class="n">{card.score}</span>'
        f'<span class="of">/100</span><span class="lbl">score</span></div>'
        f'<div class="fig"><span class="n">{card.confidence}</span>'
        f'<span class="of">/100</span><span class="lbl">confidence</span></div>'
        f'<div class="fig {cover_look}"><span class="n">{card.coverage}</span>'
        f'<span class="of">%</span><span class="lbl">rule coverage</span></div>'
    )

    # REJECT first: a veto is not a longer wait, and if one exists it is the
    # only sentence worth the operator's attention.
    blockers = card.rejecting or tuple(b for b in card.blockers if b.kind is BlockerKind.REVIEW)
    reason = ""
    if blockers:
        rest = len(card.blockers) - 1
        more = f' <span class="more">+{rest} more</span>' if rest > 0 else ""
        reason = f'<p class="why">{_e(blockers[0].detail)}{more}</p>'

    return (
        f'<div class="decide" title="formula {_e(card.formula_version)}">'
        f'<div class="figs">{figures}</div>'
        f'<div class="verdict"><span class="advice {look}">{_e(advice)}</span>'
        f'<span class="cover {cover_look}">{_e(cover_words)}</span></div>'
        f"{reason}</div>"
    )


def _pill(row: BoardRow) -> str:
    if row.state in _WAITING_LOOK:
        look = "wait"
    elif row.state in _RUNNING_LOOK:
        look = "run"
    elif row.state in _DEAD_LOOK:
        look = "dead"
    else:
        look = "calm"
    word = STATE_WORDS.get(row.state, row.state.replace("_", " ").lower())
    return f'<span class="pill {look}" title="{_e(row.state)}">{_e(word)}</span>'


#: What the page says while a walk is running, in one sentence beside the step.
#: The second half is the half that was missing: ``buttons: []`` on a card that
#: looked exactly like a card whose buttons were broken is what the complaint
#: was about, and "nothing to press" is a different fact from "nothing works".
#: No figure in it on purpose - twenty-five minutes was one walk on one machine
#: and a number on the page would outlive the measurement. "Minutes, not
#: seconds" is the part that cannot go stale.
_WALK_NOTE = "Nothing to press until it finishes - a walk is minutes, not seconds."


def _walk(row: BoardRow) -> dict[str, str] | None:
    """The gate walk in flight on this campaign, or ``None``.

    The one place that answers "is work running on this campaign, which step,
    since when", and every reader goes through it: the card draws it, the JSON
    carries it, and the panel prints the sentence rather than composing one -
    the page has one renderer and the board is not where a second one starts.

    ``last_update`` is ``Campaign.state_changed_at``, so it is the moment this
    *step* began rather than the moment the operator pressed Approve. That is
    the more useful of the two while a walk is advancing, and the press is in
    the audit log either way.
    """
    step = _GATE_STEPS.get(row.state)
    if step is None:
        return None
    since = row.last_update or row.discovered_at
    return {
        "state": row.state,
        "step": step,
        "since": since.isoformat(),
        "says": f"{step[0].upper()}{step[1:]}. {_WALK_NOTE}",
    }


def _walk_cell(row: BoardRow) -> str:
    """The walk as a line in the card body, with a clock the viewer paints.

    ``class="updated"`` on the ``<time>`` is not decoration: ``paintUpdated``
    selects ``time.updated[datetime]`` and this inherits that painter, so the
    line says "4m ago" after four minutes on a tab nobody has touched. A walk
    is minutes long, which is exactly how long a baked-in timestamp stays true.
    """
    walk = _walk(row)
    if walk is None:
        return ""
    step = _e(walk["step"])
    since = _e(walk["since"])
    note = _e(_WALK_NOTE)
    return (
        '<p class="walk"><span class="spin" aria-hidden="true"></span>'
        f"<span><b>{step}</b>, started "
        f'<time class="updated" datetime="{since}" title="{since}"></time>. '
        f"{note}</span></p>"
    )


def _chips(row: BoardRow) -> str:
    chips = [f'<span class="chip">{_e(platform)}</span>' for platform in row.platforms]
    chips += [f'<span class="chip soft">{_e(niche)}</span>' for niche in row.niches[:3]]
    if row.minimum_views:
        chips.append(f'<span class="chip soft">min {row.minimum_views:,} views</span>')
    if row.pool_total:
        chips.append(f'<span class="chip soft">pool {row.pool_total:,.0f}</span>')
    return "".join(chips)


#: A small fixed colour per platform, sampled once and never touched by row
#: data - the dict is keyed on a lowercased platform name and the value is
#: always one of these constants, so there is no path from a hostile
#: ``row.platforms`` entry into the ``style=""`` attribute ``_dots`` writes.
_PLATFORM_DOT: dict[str, str] = {
    "youtube": "#ef5a55",
    "tiktok": "#2dd4bf",
    "instagram": "#c77dff",
    "x": "#e6e9ec",
    "twitter": "#4ba3e3",
    "facebook": "#5b8def",
    "discord": "#8b93ff",
    "whop": "#ff8a3d",
}
_DEFAULT_DOT = "#5b6169"


def _dots(row: BoardRow) -> str:
    """One small coloured dot per platform, the way a trading terminal marks
    which feed a row came from before you have read a word of it."""
    if not row.platforms:
        return ""
    spans = "".join(
        f'<span class="dot" style="background:{_PLATFORM_DOT.get(p.lower(), _DEFAULT_DOT)}"'
        f' title="{_e(p)}"></span>'
        for p in row.platforms[:3]
    )
    return f'<span class="dots">{spans}</span>'


def _listing(row: BoardRow) -> str:
    """What the site claimed, labelled as the site's word and nothing else.

    Kept on the board after a parse for the reason the phone card keeps it: a
    brief states its terms and does not state that 96% of the pool is already
    spent, and that is decisive for whether a campaign is worth a clip. Read by
    nothing that decides - here as much as anywhere.
    """
    if not row.listing_facts:
        return ""
    items = "".join(
        f"<li><span>{_e(label)}</span><b>{_e(value)}</b></li>" for label, value in row.listing_facts
    )
    return (
        f'<details class="listing"><summary>What the site said</summary><ul>{items}</ul></details>'
    )


def _materials(row: BoardRow) -> str:
    """Where the footage and the rules are, as links a person can open.

    Not behind a ``<details>`` like the listing's figures above: those are worth
    a glance and this is the thing without which the campaign cannot be started.
    A card that hides it has hidden the work.

    ``rel="noopener noreferrer"`` and ``target="_blank"`` because these
    addresses come off a page nobody here controls - the scheme is already
    restricted to http and https at extraction and again at read, and this is
    the rest of that same care.
    """
    if not row.materials:
        return ""
    items = "".join(
        f'<a class="mat" href="{_e(url)}" target="_blank" rel="noopener noreferrer">{_e(label)}</a>'
        for label, url in row.materials
    )
    return f'<p class="mats"><span>materials</span>{items}</p>'


def _card(row: BoardRow, now: datetime) -> str:
    days = row.view.days_left(now)
    if days is None:
        window = "no end date"
    elif days == 0:
        window = "closes today"
    else:
        window = f"{days}d left"

    # Not "the brief was not fully understood": the parser understood it fine
    # and mapped every field the schema has a place for - rate, platforms,
    # pool, minimum views. unparsed_clauses is the *rest*: brief-specific
    # obligations (a bio link, an overlay, a pinned comment) no generic schema
    # could anticipate, deliberately parked for a human rather than dropped
    # (SPEC 5.3/49 - see rules_spec.py). Saying "not understood" reads as a
    # parsing failure on nearly every real brief, which it is not.
    clause_count = len(row.view.unparsed_clauses)
    if clause_count:
        word = "clause" if clause_count == 1 else "clauses"
        review = f'<span class="flag">{clause_count} extra {word} to read</span>'
    elif row.needs_review:
        review = '<span class="flag">no rate stated in the brief</span>'
    else:
        review = ""
    summary = (
        f'<p class="sum">{_e(row.summary)}</p>'
        if row.summary
        else '<p class="sum none">Nobody has read this brief yet.</p>'
        if not row.parsed
        else ""
    )
    link = (
        f'<a class="src" href="{_e(row.view.url)}" target="_blank" rel="noreferrer noopener">'
        f"{_e(row.site_name)} &rarr;</a>"
        if row.view.url
        else f'<span class="src">{_e(row.site_name)}</span>'
    )
    updated = row.last_update or row.discovered_at
    # When CROS first saw it. No listing or brief on file states a launch date
    # (measured 2026-10-22: ``starts_at`` empty on all 226 campaigns). The
    # site and listing sweeps run once a day here
    # (``CROS_SITE_SCRAPE_INTERVAL_MINUTES=1440``), so this is the launch to
    # within a day at best. Labelled "found", not "launched", for that reason
    # and because for the first backfill it is not the launch at all. The text is UTC
    # until ``paintUpdated`` rewrites it in the viewer's own clock.
    found = row.discovered_at
    found_iso = found.isoformat()
    fresh = (
        f'<span class="new" data-found="{_e(found_iso)}">new</span>'
        if now - found < _NEW_FOR
        else ""
    )
    found_cell = (
        f'<span class="when">found <time class="found" datetime="{_e(found_iso)}">'
        f"{found.astimezone(UTC):%d %b %Y, %H:%M} UTC</time>{fresh}</span>"
    )
    platforms_attr = _e(" ".join(p.lower() for p in row.platforms))
    niches_attr = _e(" ".join(row.niches))

    return f"""<article class="card" data-id="{row.campaign_id}" data-state="{_e(row.state)}"
  data-platforms="{platforms_attr}" data-niches="{niches_attr}">
  <header>
    {_dots(row)}
    <div class="who">{link}<span class="when">{_e(window)}</span>{found_cell}</div>
    {_pill(row)}
  </header>
  <h2>{_e(row.title)}</h2>
  {_rate_cell(row)}
  {_score_cell(row)}
  {_decision_cell(row)}
  {_walk_cell(row)}
  <div class="chips">{_chips(row)}</div>
  {summary}
  {review}
  {_materials(row)}
  {_listing(row)}
  <footer>
    <button class="open" data-id="{row.campaign_id}">Decide</button>
    <span class="msg" role="status"></span>
    <time class="updated" datetime="{updated.isoformat()}" title="{_e(updated.isoformat())}"></time>
  </footer>
  <div class="panel" hidden></div>
</article>"""


def _platform_filters(page: BoardPage) -> str:
    """Toggle chips for every platform present on this page, derived from the
    rows themselves rather than a hardcoded list - a niche platform someone
    adds to a brief shows up here with no code change, same reasoning as
    ``_chips``.

    Client-side only: it shows or hides cards already on the page rather than
    re-querying, because platform is not a column a campaign carries - it is
    read out of the parsed spec, one per card, the same place the chips
    already came from. Filtering the loaded screenful is consistent with
    "a board is scrolled, not paged through" already being this page's rule.
    """
    seen: dict[str, None] = {}
    for row in page.rows:
        for platform in row.platforms:
            seen.setdefault(platform.lower(), None)
    if not seen:
        return ""
    chips = "".join(
        f'<button type="button" class="pf" data-platform="{_e(p)}">{_e(p)}</button>' for p in seen
    )
    return f'<div class="platforms" role="group" aria-label="Filter by platform">{chips}</div>'


def _tabs(page: BoardPage) -> str:
    out = []
    for key, label in BUCKETS:
        count = page.counts.get(key, 0)
        live = " on" if key == page.bucket else ""
        out.append(
            f'<a class="tab{live}" href="/board?bucket={key}">{_e(label)}<b>{count:,}</b></a>'
        )
    return "".join(out)


@router.get("/board", response_class=HTMLResponse)
def board(
    bucket: str = Query("open"),
    search: str | None = Query(None),
    limit: int = Query(60, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> HTMLResponse:
    """The page."""
    with session_scope() as session:
        page = board_store.page(session, bucket=bucket, search=search, limit=limit, offset=offset)
        # In the same session as the page, so the fingerprint the tab is given
        # describes the board it was actually shown. Read after the page, which
        # is the safe order: a campaign arriving between the two makes the
        # fingerprint newer than the rows and the tab reloads once for nothing.
        # The other order would hand the tab a fingerprint from before its own
        # rows and hide the next change behind it.
        beat = board_store.pulse(session)
    return HTMLResponse(_page(page, beat))


def _page(page: BoardPage, beat: BoardPulse) -> str:
    now = datetime.now(UTC)
    cards = "".join(_card(row, now) for row in page.rows) or (
        '<p class="empty">No campaign matches. Press Refresh to go and look now, '
        "or wait for the daily sweep.</p>"
    )
    waiting = page.counts.get("waiting", 0)
    headline = (
        f"{waiting:,} campaign{'' if waiting == 1 else 's'} waiting on you"
        if waiting
        else "Nothing is waiting on you"
    )
    more = (
        f'<a class="more" href="/board?bucket={_e(page.bucket)}&amp;offset={page.next_offset}">'
        f"Next {min(len(page.rows), page.total - (page.next_offset or 0)):,} &rarr;</a>"
        if page.next_offset is not None
        else ""
    )

    return f"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>CROS &mdash; campaigns</title>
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
    position:sticky;top:0;z-index:5;margin:0 -3rem;padding:1.6rem 3rem 1rem;
    background:color-mix(in srgb, rgba(15,15,20,0.85) 90%, transparent);
    backdrop-filter:blur(16px);-webkit-backdrop-filter:blur(16px);
    border-bottom:1px solid var(--hair);
  }}
  header.top h1{{margin:0;font-size:1.8rem;font-weight:600;letter-spacing:-.02em;color:var(--ink);}}
  /* The bar itself is in `_NAV_CSS`, with the other pages'. What is here is
     only how this page's own sticky header sits under it. */
  nav.cros{{padding-top:1.4rem}}

  /* Refresh, and whatever it has to say, at the far end of the headline. The
     one control on this page that is not about a single campaign, so it sits
     with the headline rather than in the card column. */
  .live{{margin-left:auto;display:flex;align-items:center;gap:.7rem;flex-wrap:wrap}}
  button.look{{
    padding:.4rem .95rem;border:1px solid var(--accent);border-radius:.4rem;
    background:var(--accentbg);color:var(--accent);font:inherit;font-size:.85rem;
    cursor:pointer;transition:filter .12s;white-space:nowrap;
  }}
  button.look:hover{{filter:brightness(1.12)}}
  button.look[disabled]{{opacity:.55;cursor:default;filter:none}}
  .live .msg{{max-width:34rem}}

  .tabs{{display:flex;flex-wrap:wrap;gap:.5rem;margin:1.4rem 0 1.2rem}}
  .tab{{
    display:inline-flex;gap:.45rem;align-items:baseline;padding:.4rem .9rem;
    border:1px solid rgba(255,255,255,0.12);border-radius:2rem;color:var(--soft);
    text-decoration:none;font-size:.85rem;background:rgba(255,255,255,0.03);transition:all .15s;
  }}
  .tab:hover{{border-color:rgba(255,255,255,0.25);color:var(--ink);transform:translateY(-1px);}}
  .tab b{{font-weight:500;color:var(--faint);font-variant-numeric:tabular-nums;margin-left:0.3rem;}}
  .tab.on{{
    background:var(--accentbg);color:var(--accent);border-color:var(--accent);
    box-shadow:0 0 12px rgba(56,189,248,0.2);
  }}
  .tab.on b{{color:var(--accent);opacity:.8}}
  
  form.find{{margin:.6rem 0 .7rem;display:flex;gap:.5rem}}
  form.find input{{
    flex:1 1 auto;max-width:24rem;padding:.5rem .8rem;border:1px solid rgba(255,255,255,0.12);
    border-radius:.5rem;background:rgba(255,255,255,0.03);color:var(--ink);font:inherit;
    transition:border-color 0.2s,box-shadow 0.2s;
  }}
  form.find input:focus{{
    outline:none;border-color:var(--accent);box-shadow:0 0 0 2px var(--accentbg);
  }}
  form.find input::placeholder{{color:var(--faint)}}
  form.find button{{
    padding:.5rem 1rem;border:1px solid rgba(255,255,255,0.12);border-radius:.5rem;
    background:rgba(255,255,255,0.03);color:var(--ink);font:inherit;cursor:pointer;
    transition:all .15s;
  }}
  form.find button:hover{{
    border-color:rgba(255,255,255,0.25);transform:translateY(-1px);
    box-shadow:0 4px 12px rgba(0,0,0,0.1);
  }}

  .platforms{{display:flex;flex-wrap:wrap;gap:.5rem;margin:0 0 1.8rem}}
  .pf{{
    padding:.35rem .85rem;border:1px solid rgba(255,255,255,0.12);border-radius:2rem;
    background:rgba(255,255,255,0.03);color:var(--soft);font:inherit;font-size:.8rem;
    cursor:pointer;text-transform:capitalize;transition:all .15s;
  }}
  .pf:hover{{border-color:rgba(255,255,255,0.25);color:var(--ink);transform:translateY(-1px);}}
  .pf.active{{
    background:var(--accentbg);border-color:var(--accent);color:var(--accent);
    box-shadow:0 0 12px rgba(56,189,248,0.2);
  }}


  /* One bordered panel holding every row, hairline-separated - not a grid of
     independent boxes sitting side by side. */
  .grid{{
    display:flex;flex-direction:column;
    border:1px solid rgba(255,255,255,0.06);border-radius:1rem;overflow:hidden;
    background:rgba(10,10,15,0.4);box-shadow:0 10px 30px -10px rgba(0,0,0,0.5);
  }}
  .card{{
    background:transparent;border:0;border-bottom:1px solid rgba(255,255,255,0.05);
    border-radius:0;padding:1.25rem 1.5rem;
    display:grid;grid-template-columns:1fr auto;column-gap:1.5rem;row-gap:.5rem;
    align-items:start;transition:background .2s;
  }}
  .card:last-of-type{{border-bottom:0}}
  .card:hover{{background:rgba(255,255,255,0.03)}}
  .card[data-hide]{{display:none}}
  .card>header{{
    grid-column:1/-1;display:flex;align-items:center;gap:.55rem;
  }}
  .dots{{display:inline-flex;gap:.3rem;flex:0 0 auto}}
  .dot{{width:.5rem;height:.5rem;border-radius:50%;display:inline-block}}
  .who{{display:flex;flex-direction:column;gap:.1rem;min-width:0}}
  .src{{color:var(--soft);text-decoration:none;font-size:.8rem;white-space:nowrap;
    overflow:hidden;text-overflow:ellipsis}}
  a.src:hover{{color:var(--ink)}}
  .when{{color:var(--faint);font-size:.74rem}}
  .new{{margin-left:.4rem;padding:0 .4rem;border-radius:2rem;font-size:.66rem;
    font-weight:600;background:var(--accent);color:#04121c}}
  .new[hidden]{{display:none}}
  .pill{{
    margin-left:auto;padding:.2rem .6rem .2rem .5rem;border-radius:2rem;font-size:.72rem;
    white-space:nowrap;background:var(--calmbg);color:var(--calm);
    display:inline-flex;align-items:center;gap:.35rem;
  }}
  .pill::before{{content:"";width:.4rem;height:.4rem;border-radius:50%;background:currentColor;opacity:.6}}
  .pill.wait{{background:var(--waitbg);color:var(--wait);font-weight:500}}
  .pill.wait::before{{
    opacity:1;box-shadow:0 0 0 3px color-mix(in srgb, var(--wait) 25%, transparent);
  }}
  .pill.dead{{background:var(--deadbg);color:var(--dead)}}
  /* A walk in flight, picked out of forty rows without reading a word. The
     dot breathes rather than spins: one moving thing per card, and the card
     body already has the spinner. */
  .pill.run{{background:var(--runbg);color:var(--run);font-weight:500}}
  .pill.run::before{{opacity:1;animation:breathe 1.8s ease-in-out infinite}}
  @keyframes breathe{{
    0%,100%{{opacity:.35;transform:scale(.8)}}
    50%{{opacity:1;transform:scale(1.15)}}
  }}

  /* What is running, which step, since when. Full width and above the
     materials, because while it is true it is the only thing on the card that
     has changed since the operator last looked. */
  .card>.walk{{grid-column:1/-1}}
  .walk{{
    display:flex;gap:.5rem;align-items:baseline;margin:.1rem 0 0;
    padding:.45rem .7rem;border-radius:.5rem;font-size:.78rem;
    background:var(--runbg);border:1px solid color-mix(in srgb,var(--run) 35%,transparent);
    color:var(--soft);
  }}
  .walk b{{color:var(--run);font-weight:600}}
  .walk .updated{{color:var(--run);margin-left:0;font-size:inherit}}
  .spin{{
    flex:0 0 auto;width:.7rem;height:.7rem;border-radius:50%;
    border:2px solid color-mix(in srgb,var(--run) 30%,transparent);
    border-top-color:var(--run);animation:turn .9s linear infinite;
    align-self:center;
  }}
  @keyframes turn{{to{{transform:rotate(360deg)}}}}
  /* A laptop set to reduce motion gets the same two facts and no movement. */
  @media (prefers-reduced-motion:reduce){{
    .spin,.pill.run::before{{animation:none}}
  }}
  .card>h2{{
    grid-column:1;align-self:center;
    margin:0;font-size:1rem;font-weight:600;line-height:1.3;color:var(--ink);
    display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;
  }}
  .card>.rate{{grid-column:2;grid-row:2;justify-self:end;align-self:center}}
  .rate{{
    font-variant-numeric:tabular-nums lining-nums;
    display:flex;align-items:baseline;gap:.3rem;
  }}
  .rate .amt{{
    font-size:1.5rem;font-weight:700;line-height:1;letter-spacing:-.01em;
    color:var(--accent);text-shadow:0 2px 12px rgba(56,189,248,0.25);
  }}
  .rate .cur,.rate .unit{{font-size:.76rem;color:var(--faint)}}
  .rate.none{{font-size:.85rem;color:var(--faint);font-style:italic}}
  .rate.none .amt{{display:none}}
  .card>.rates{{grid-column:1/-1;text-align:right}}
  .rates{{font-size:.76rem;color:var(--soft)}}
  /* The verdict, right-aligned under the rate it was computed from, because
     the money column is where the eye already is. One line: the arithmetic
     behind it is on the campaign's own panel. */
  .card>.score{{grid-column:1/-1;justify-self:end}}
  .score{{display:flex;flex-wrap:wrap;align-items:baseline;gap:.45rem;margin:.05rem 0 .1rem}}
  .score .v{{font-size:.78rem;font-weight:500}}
  .score .v.good{{color:var(--accent)}}
  .score .v.bad{{color:var(--debit)}}
  .score .v.unsure{{color:var(--stated)}}
  .score .be{{font-size:.74rem;color:var(--faint);font-variant-numeric:tabular-nums}}
  /* Deliberately quiet and deliberately present. An estimate is worth reading
     and is not the scoring gate's verdict, and both halves of that have to
     survive a glance. */
  .score .est{{
    font-size:.64rem;text-transform:uppercase;letter-spacing:.08em;color:var(--faint);
    border:1px solid var(--rule);border-radius:.2rem;padding:.02rem .25rem;cursor:help;
  }}
  /* The 0-100 decision. Full width and above the materials link, because it is
     the thing being decided and the link is the evidence for it. The three
     figures are given equal weight on purpose: a layout that made SCORE large
     and the other two small would be the single-number card this block exists
     to replace. */
  .card>.decide{{grid-column:1/-1}}
  .decide{{
    margin:.35rem 0 .1rem;padding:.55rem .7rem;
    background:var(--field);border:1px solid var(--hair);border-radius:.5rem;
  }}
  .decide .figs{{display:flex;flex-wrap:wrap;gap:1.1rem}}
  .decide .fig{{display:flex;align-items:baseline;gap:.12rem;flex-wrap:wrap}}
  .decide .n{{
    font-size:1.25rem;font-weight:700;line-height:1;letter-spacing:-.01em;
    font-variant-numeric:tabular-nums lining-nums;color:var(--ink);
  }}
  .decide .of{{font-size:.72rem;color:var(--faint)}}
  .decide .lbl{{
    flex-basis:100%;font-size:.62rem;text-transform:uppercase;letter-spacing:.09em;
    color:var(--faint);
  }}
  .decide .fig.good .n{{color:var(--accent)}}
  .decide .fig.bad .n{{color:var(--bad)}}
  .decide .verdict{{
    display:flex;flex-wrap:wrap;align-items:baseline;gap:.5rem;margin-top:.45rem;
    padding-top:.4rem;border-top:1px solid var(--hair);
  }}
  .decide .advice{{font-size:.82rem;font-weight:600}}
  .decide .advice.good{{color:var(--accent)}}
  .decide .advice.bad{{color:var(--bad)}}
  .decide .advice.unsure{{color:var(--wait)}}
  .decide .cover{{font-size:.74rem;color:var(--soft)}}
  .decide .cover.bad{{color:var(--bad)}}
  /* The blocker's own sentence, not a code: a recommendation with nothing after
     it is the shape of a dead button. The wording itself is in _ADVICE_WORDS and
     deliberately not repeated here - a phrase that appears twice on this page
     makes a grep over the served markup count one card too many. */
  .decide .why{{margin:.3rem 0 0;font-size:.76rem;color:var(--soft)}}
  .decide .more{{color:var(--faint)}}
  .card>.chips{{grid-column:1/-1}}
  .chips{{display:flex;flex-wrap:wrap;gap:.35rem}}
  .chip{{
    font-size:.72rem;padding:.15rem .5rem;border-radius:.4rem;
    background:var(--field);border:1px solid var(--rule);color:var(--soft);
  }}
  .chip.soft{{background:transparent;border-color:var(--hair);color:var(--faint)}}
  .card>.sum{{grid-column:1/-1}}
  .sum{{margin:0;font-size:.85rem;color:var(--soft);
    display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}}
  .sum.none{{font-style:italic;color:var(--faint)}}
  .card>.flag{{grid-column:1/-1}}
  .flag{{font-size:.76rem;color:var(--wait)}}
  .card>.listing{{grid-column:1/-1}}
  .mats{{display:flex;flex-wrap:wrap;gap:.4rem;align-items:center;margin:.5rem 0 0}}
  .mats>span{{font-size:.72rem;letter-spacing:.04em;text-transform:uppercase;color:var(--faint)}}
  .mat{{font-size:.78rem;padding:.2rem .55rem;border:1px solid var(--line);border-radius:999px;
    color:var(--ink);text-decoration:none;max-width:22rem;overflow:hidden;text-overflow:ellipsis;
    white-space:nowrap}}
  .mat:hover{{border-color:var(--accent);color:var(--accent)}}
  .listing summary{{font-size:.78rem;color:var(--faint);cursor:pointer}}
  .listing ul{{list-style:none;margin:.4rem 0 0;padding:0;font-size:.78rem}}
  .listing li{{display:flex;justify-content:space-between;gap:1rem;padding:.12rem 0;
    border-bottom:1px solid var(--hair)}}
  .listing li span{{color:var(--faint)}}
  .card>footer{{grid-column:1/-1;display:flex;align-items:center;gap:.6rem;padding-top:.15rem}}
  button.open,.panel button{{
    border:1px solid var(--rule);border-radius:.5rem;background:var(--field);
    color:var(--ink);font:inherit;font-size:.85rem;padding:.4rem .85rem;
    cursor:pointer;transition:all .15s;
  }}
  button.open:hover,.panel button:hover{{
    border-color:var(--soft);transform:translateY(-1px);
    box-shadow:0 4px 12px rgba(0,0,0,0.15);
  }}
  .panel button.go{{
    background:var(--accent);color:#04140e;border-color:var(--accent);font-weight:600;
  }}
  .panel button.go:hover{{filter:brightness(1.08);border-color:var(--accent)}}
  .panel button.go.no{{background:transparent;color:var(--bad);border-color:var(--bad)}}
  .panel button.go.no:hover{{background:var(--badbg);border-color:var(--bad)}}
  .msg{{font-size:.78rem;color:var(--soft)}}
  .card>footer .updated{{margin-left:auto}}
  .updated{{font-size:.72rem;color:var(--faint);white-space:nowrap}}
  .card>.panel{{grid-column:1/-1}}
  .panel{{border-top:1px solid var(--hair);padding-top:.6rem;display:flex;
    flex-direction:column;gap:.5rem}}
  .panel pre{{
    margin:0;white-space:pre-wrap;font:400 .8rem/1.45 Archivo,sans-serif;color:var(--soft);
    max-height:16rem;overflow:auto;
  }}
  .panel .acts{{display:flex;flex-wrap:wrap;gap:.35rem}}
  .panel input{{
    padding:.35rem .6rem;border:1px solid var(--rule);border-radius:.4rem;
    background:var(--bg);color:var(--ink);font:inherit;font-size:.82rem;
  }}
  .empty{{color:var(--faint);padding:2rem 0}}
  .more{{display:inline-block;margin:1.5rem 0 0;color:var(--soft)}}
  .foot{{margin-top:3rem;padding-top:1rem;border-top:1px solid var(--hair);
    color:var(--faint);font-size:.78rem}}
</style>
</head><body>
<div class="sheet">
  {_nav("/board", (f"/board.json?bucket={_e(page.bucket)}", "board.json"))}
  <header class="top">
    <h1>{_e(headline)}</h1>
    <div class="live">
      <button type="button" class="look" id="look">Refresh</button>
      <span class="msg" id="pulse"></span>
    </div>
  </header>

  <div class="tabs">{_tabs(page)}</div>
  <form class="find" method="get" action="/board">
    <input type="hidden" name="bucket" value="{_e(page.bucket)}">
    <input name="search" value="{_e(page.search or "")}" placeholder="title or advertiser">
    <button type="submit">Find</button>
  </form>
  {_platform_filters(page)}

  <div class="grid">{cards}</div>
  {more}

  <p class="foot">
    {page.total:,} campaign(s) in this view &middot; every decision here is the one the
    phone makes, through the same gates and the same audit trail &middot; CROS {_e(__version__)}
  </p>
</div>
<script>
const TOKEN = {json.dumps(board_token())};
// What the board looked like when this tab was served. Compared against
// /board/pulse below; when they differ, this page is out of date.
const SEEN = {json.dumps(beat.fingerprint)};

async function call(url, body) {{
  const opts = body === undefined
    ? {{}}
    : {{method:'POST', headers:{{'Content-Type':'application/json','{TOKEN_HEADER}':TOKEN}},
        body: JSON.stringify(body)}};
  const res = await fetch(url, opts);
  const data = await res.json().catch(() => ({{}}));
  if (!res.ok) throw new Error(data.detail || res.statusText);
  return data;
}}

function say(card, text) {{ card.querySelector('.msg').textContent = text || ''; }}

// ===========================================================================
// An open card redraws itself while a gate walk is running
//
// `busy()` below refuses to reload the board while a panel is open - one of
// those panels can hold a half-typed clearance reason, which is the only
// record of why a flag was released. That refusal is right and it is also
// exactly the position the operator is in after pressing Approve: panel open,
// twenty-five minutes of gates running, and a page that has promised not to
// reload. So the open card re-asks for itself instead, and the step and its
// clock advance under the cursor.
//
// Only while `row.running` is set, so a card parked at REVIEW_REQUIRED costs
// one request when it is opened and none after. Cleared on every path that
// replaces the panel's contents - `ask()` above all, which is the one with
// something typed in it.
// ===========================================================================
const WALK_MS = 20000;
const walkTimers = new Map();

function stopWalk(card) {{
  const t = walkTimers.get(card);
  if (t !== undefined) {{ clearTimeout(t); walkTimers.delete(card); }}
}}

async function draw(card) {{
  const id = card.dataset.id;
  const panel = card.querySelector('.panel');
  stopWalk(card);
  panel.hidden = false;
  panel.innerHTML = '<p class="msg">Reading…</p>';
  try {{
    const data = await call('/board/campaign/' + id);
    render(card, panel, data);
  }} catch (err) {{
    panel.innerHTML = '';
    say(card, String(err.message || err));
  }}
}}

function render(card, panel, data) {{
  panel.innerHTML = '';
  const pre = document.createElement('pre');
  pre.textContent = [...(data.notes || []), data.card || ''].join('\\n\\n');
  panel.appendChild(pre);

  // The walk, when one is running: the server's own sentence, not one composed
  // here. `data.row.running.says` names the step and says that there is
  // nothing to press - which is the difference between this card and a card
  // whose buttons are broken, and that difference is the complaint this
  // answers. The clock is painted by `relTime`, like the card's.
  const run = (data.row || {{}}).running;
  if (run) {{
    const walk = document.createElement('p');
    walk.className = 'walk';
    walk.setAttribute('role', 'status');
    const spin = document.createElement('span');
    spin.className = 'spin';
    spin.setAttribute('aria-hidden', 'true');
    const text = document.createElement('span');
    text.textContent = run.says + ' Started ' + relTime(run.since) + '.';
    walk.append(spin, text);
    panel.appendChild(walk);
    // Not over a closed panel. `draw` un-hides the panel at the top, so a
    // timer armed by a fetch that resolved *after* the operator pressed Close
    // would reopen the card on its own, twenty seconds later, with the button
    // still reading "Decide". The close handler clears the timers that exist;
    // this is the one it cannot reach.
    if (!panel.hidden) {{
      walkTimers.set(card, setTimeout(() => draw(card), WALK_MS));
    }}
  }}

  const acts = document.createElement('div');
  acts.className = 'acts';
  // Whatever the control plane offers, and nothing this page invents. At
  // REVIEW_REQUIRED and RECOMMENDED that is Approve and Reject. The card also
  // held a third button, "Read the brief", which dispatched a parse; it was
  // removed on 2026-09-29 because the operator asked for two buttons on
  // 2026-09-25 and it was still there. Nothing is stranded by its going: the
  // sweeper reads briefs on a timer, which is how the campaigns left unread by
  // the twelve-hour outage cleared without anybody pressing anything.
  //
  // The materials are not repeated here either. `_materials` already prints
  // them in the card body, above "What the site said", where they can be read
  // without opening anything - drawing them again over the buttons put the
  // same link on screen twice.
  for (const b of data.buttons || []) {{
    const btn = document.createElement('button');
    btn.textContent = b.label;
    // Colour only: a refusal must not look like the approval beside it. The
    // control plane sends a label and nothing else, so the label decides.
    btn.className = /^(✗|reject)/i.test(b.label.trim()) ? 'go no' : 'go';
    btn.onclick = () => press(card, panel, b.action_id);
    acts.appendChild(btn);
  }}
  panel.appendChild(acts);
}}

async function press(card, panel, actionId) {{
  panel.querySelectorAll('button').forEach(b => b.disabled = true);
  try {{
    const out = await call('/board/press', {{action_id: actionId}});
    say(card, out.message);
    if (out.question) {{ ask(card, panel, out.question); return; }}
    // An applied press is the start of a gate walk, and a walk is ~25 minutes
    // of local llama3.1. Poll eagerly for long enough to cover one, so the
    // board redraws the moment it ends rather than up to fifteen seconds
    // later - this is the one press on the page that takes that long.
    if (out.applied) {{ eagerUntil = Date.now() + 1800000; setTimeout(() => draw(card), 400); }}
    else {{ draw(card); }}
  }} catch (err) {{
    say(card, String(err.message || err));
    draw(card);
  }}
}}

function ask(card, panel, question) {{
  stopWalk(card);
  panel.innerHTML = '';
  const p = document.createElement('pre');
  p.textContent = question.text;
  const input = document.createElement('input');
  input.placeholder = question.placeholder || 'your answer';
  // Prefilled where the question has a sensible default, selected so typing
  // replaces it. The clearance is the case: `clear_findings` refuses an empty
  // reason on purpose - in six months the sentence is the only record of what
  // was checked - and the operator asked for Approve to be one press. A
  // sentence they can see and edit before sending is theirs; one invented
  // behind a button would not be.
  if (question.prefill) {{ input.value = question.prefill; }}
  const send = document.createElement('button');
  send.className = 'go';
  send.textContent = 'Answer';
  send.onclick = async () => {{
    send.disabled = true;
    try {{
      const out = await call('/board/answer', {{
        chat_id: question.chat_id, message_id: question.message_id, text: input.value
      }});
      say(card, out.message);
      draw(card);
    }} catch (err) {{ send.disabled = false; say(card, String(err.message || err)); }}
  }};
  input.onkeydown = (e) => {{ if (e.key === 'Enter') send.click(); }};
  panel.append(p, input, send);
  input.focus();
  input.select();
}}

document.querySelectorAll('button.open').forEach(btn => {{
  btn.onclick = () => {{
    const card = btn.closest('.card');
    const panel = card.querySelector('.panel');
    if (!panel.hidden) {{
      stopWalk(card);
      panel.hidden = true; panel.innerHTML = ''; btn.textContent = 'Decide'; return;
    }}
    btn.textContent = 'Close';
    draw(card);
  }};
}});

// Last update, in the viewer's own clock rather than baked in at render time -
// a board tab left open for a day should say "1d ago" at the end of it, not
// repeat whatever was true when the page loaded.
function relTime(iso) {{
  const s = Math.max(0, (Date.now() - new Date(iso).getTime()) / 1000);
  if (s < 60) return 'just now';
  const m = Math.floor(s / 60); if (m < 60) return m + 'm ago';
  const h = Math.floor(m / 60); if (h < 24) return h + 'h ago';
  const d = Math.floor(h / 24); if (d < 30) return d + 'd ago';
  const mo = Math.floor(d / 30); if (mo < 12) return mo + 'mo ago';
  return Math.floor(mo / 12) + 'y ago';
}}
// The day a campaign was found, in local time, and "new" only while it is: a
// tab left open overnight must not keep calling yesterday's campaigns new.
const FOUND_FORMAT = {{day: '2-digit', month: 'short', year: 'numeric',
  hour: '2-digit', minute: '2-digit'}};
function paintUpdated() {{
  document.querySelectorAll('time.updated[datetime]').forEach(el => {{
    el.textContent = relTime(el.getAttribute('datetime'));
  }});
  document.querySelectorAll('time.found[datetime]').forEach(el => {{
    const iso = el.getAttribute('datetime');
    el.textContent = new Date(iso).toLocaleString(undefined, FOUND_FORMAT);
    el.title = relTime(iso);
  }});
  document.querySelectorAll('.new[data-found]').forEach(el => {{
    el.hidden = Date.now() - new Date(el.dataset.found).getTime() >= {_NEW_FOR_MS};
  }});
}}
paintUpdated();
setInterval(paintUpdated, 60000);

// ===========================================================================
// New campaigns, appearing without anybody pressing anything
//
// Two halves of one behaviour, and the operator asked for both. **Refresh**
// tells the worker to go and look now: the site sweep and the listing sweep
// are on a 24-hour timer, which is the right interval for a machine and the
// wrong one for a person who has just heard about a platform. **The poll** is
// what then makes the result show up - the tab compares a fingerprint of the
// board against the one it was served with and reloads itself when they
// differ, so a campaign a sweep found at 04:00 is on screen at 04:00 instead
// of whenever somebody next presses F5.
//
// It reloads rather than patching rows in, deliberately. Every row here is
// rendered on the server - the rate and its unit, the pill, the estimate
// caveat, the buttons a state allows - and a client that re-derived any of
// that would be a second renderer, which is the one thing this page has
// never had.
// ===========================================================================
const PULSE_IDLE_MS = 15000;
// Faster for a while after a press: that is the one moment somebody is
// actually sitting watching the header.
const PULSE_EAGER_MS = 4000;
let eagerUntil = 0;

function note(text) {{ document.getElementById('pulse').textContent = text || ''; }}

// An open card, or something half-typed, is work in progress - and one of
// those inputs is a clearance reason, which is the only record of why a flag
// was released. Reloading out from under it would throw away a sentence
// somebody is in the middle of writing, so the board says so and waits.
function busy() {{
  if (document.querySelector('.card > .panel:not([hidden])')) return true;
  const el = document.activeElement;
  return !!el && (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA');
}}

async function watch() {{
  try {{
    const beat = await call('/board/pulse');
    if (beat.fingerprint !== SEEN) {{
      if (!busy()) {{ location.reload(); return; }}
      note('The board has changed — it redraws when you close the open card.');
    }}
  }} catch (err) {{
    // The API restarting, or a laptop that slept. Nothing to say about it:
    // the next tick either works or runs this line again.
  }}
  setTimeout(watch, Date.now() < eagerUntil ? PULSE_EAGER_MS : PULSE_IDLE_MS);
}}
setTimeout(watch, PULSE_IDLE_MS);

const look = document.getElementById('look');
look.onclick = async () => {{
  look.disabled = true;
  note('Looking…');
  try {{
    const out = await call('/board/refresh', {{}});
    note(out.message);
    // A scrape is a page fetch per site and an ingest per campaign - tens of
    // seconds, and then a walk per campaign that is minutes. Poll eagerly for
    // ten minutes, which covers a slow sweep of three platforms.
    eagerUntil = Date.now() + 600000;
  }} catch (err) {{
    note(String(err.message || err));
  }}
  // Pressing again while the same three tasks are already queued only queues
  // them behind themselves. Long enough to mean it, short enough that a
  // refusal can be retried once it has been read.
  setTimeout(() => {{ look.disabled = false; }}, 20000);
}};

// Platform filter: client-side show/hide over whatever is already on the
// page, since platform is not a queryable column - see _platform_filters.
// Multiple active chips is an OR: any campaign on any of the checked
// platforms, which is how a person scanning "youtube or tiktok" reads it.
(function () {{
  const active = new Set();
  const cards = [...document.querySelectorAll('.card')];
  document.querySelectorAll('.pf').forEach(btn => {{
    btn.onclick = () => {{
      const p = btn.dataset.platform;
      if (active.has(p)) {{ active.delete(p); btn.classList.remove('active'); }}
      else {{ active.add(p); btn.classList.add('active'); }}
      cards.forEach(card => {{
        const platforms = (card.dataset.platforms || '').split(' ');
        const show = active.size === 0 || [...active].some(p => platforms.includes(p));
        if (show) card.removeAttribute('data-hide'); else card.setAttribute('data-hide', '');
      }});
    }};
  }});
}})();
</script>
</body></html>"""
