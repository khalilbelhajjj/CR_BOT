"""Make a video: the simple page, for a friend and for the boss.

The Montage page shows every step of every source as its own button, which is
right for the operator chasing one asset and too much for making a video. This
page is one line per campaign that can have one - approved, or already with
footage - and **one button**. A sentence on the line says where the video is:
not started, on whose PC and at which step, waiting for a PC that is off, or
ready, playing right there.

Who presses what:

- a **maker** sees the campaigns nobody has taken and his own. Pressing takes
  the campaign - its videos are made on his PC - and queues the work;
- the **boss** sees every campaign and chooses who makes it: a maker, or this
  machine;
- a **member** reads.

The press queues the pipeline by task name, like every press on the dashboard
(``celery_app.send_task``); nothing runs in the request. With a link, the link
is the footage: a Drive link goes to the Drive ingest, any other https link is
registered and walked. Without one, footage already attached is walked, and an
approved campaign with none is produced from its materials.

The finished video plays **through the dashboard** (``/make/video/{clip}``),
not from a link to the object store: a friend reaches the dashboard through
the tunnel and nothing else.
"""

from __future__ import annotations

import html
import secrets
import uuid
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from functools import lru_cache
from typing import Annotated, Any, Final

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from cros.api.board import _BASE_CSS, _NAV_CSS, TOKEN_HEADER, _nav, board_token
from cros.core.errors import CrosError
from cros.core.logging import get_logger
from cros.core.ports.storage import StorageProvider
from cros.infrastructure.postgres import agents, users
from cros.infrastructure.postgres.models import Asset, Campaign, Clip, GateClearance, User
from cros.infrastructure.postgres.session import session_scope

logger = get_logger(__name__)

router = APIRouter(tags=["make"])

PAGE_PATH: Final = "/make"
_APPROVED: Final = frozenset({"MANUAL_JOIN_REQUIRED", "ACTIVE"})
_WALKABLE: Final = frozenset({"REGISTERED", "STORED", "TRANSCRIBED", "INDEXED"})
#: A clip with a file someone can watch.
_WATCHABLE: Final = frozenset(
    {
        "CLIP_GENERATED",
        "QC_PENDING",
        "VIDEO_REVIEW_REQUIRED",
        "HUMAN_APPROVED",
        "PUBLISH_PENDING",
        "PUBLISHED",
    }
)
#: What an asset or clip in each state is waiting for, in words.
_ASSET_STEP: Final = {
    "REGISTERED": "downloading the footage",
    "DOWNLOADING": "downloading the footage",
    "STORED": "transcribing the footage",
    "TRANSCRIBED": "finding the strong moments",
}
_CLIP_STEP: Final = {
    "ASSET_INGESTED": "rendering the video",
    "TRANSCRIBED": "rendering the video",
    "MOMENT_DETECTED": "rendering the video",
}
_DRIVE_HOSTS: Final = ("drive.google.com", "docs.google.com")
_CHUNK: Final = 1024 * 1024


@lru_cache(maxsize=1)
def _storage() -> StorageProvider:
    from cros.core.config import get_settings
    from cros.infrastructure.storage.s3_storage import S3Storage

    return S3Storage(get_settings())


def _send(name: str, **kwargs: Any) -> None:
    """Hand one task to the worker, by name. Replaced in tests."""
    from cros.infrastructure.workers.celery_app import celery_app

    celery_app.send_task(name, **kwargs)


# =============================================================================
# The lines
# =============================================================================


@dataclass(frozen=True, slots=True)
class MakeRow:
    campaign_id: uuid.UUID
    title: str
    approved: bool
    maker_id: uuid.UUID | None
    maker_name: str | None
    has_footage: bool
    in_flight: bool
    look: str
    says: str
    clips: tuple[uuid.UUID, ...]


def _viewer(request: Request) -> users.SignedIn:
    viewer = getattr(request.state, "user", None)
    if not isinstance(viewer, users.SignedIn):
        raise HTTPException(status_code=401, detail="Sign in first.")
    return viewer


def _row(
    campaign: Campaign,
    assets: list[Asset],
    clips: list[Clip],
    *,
    names: dict[uuid.UUID, str],
    online: set[uuid.UUID],
    pressed: frozenset[uuid.UUID] = frozenset(),
) -> MakeRow:
    watchable = tuple(c.id for c in clips if c.storage_key and c.state in _WATCHABLE)
    steps = [_ASSET_STEP[a.state] for a in assets if a.state in _ASSET_STEP]
    steps += [_CLIP_STEP[c.state] for c in clips if c.state in _CLIP_STEP]
    in_flight = bool(steps)
    maker = campaign.maker_id
    who = names.get(maker) if maker is not None else None

    if watchable:
        look = "good"
        count = len(watchable)
        says = "Ready - watch" + (f" ({count} videos)" if count > 1 else "")
        if in_flight:
            says += f"; still {Counter(steps).most_common(1)[0][0]}"
    elif in_flight:
        step = Counter(steps).most_common(1)[0][0]
        if maker is None:
            look, says = "run", f"Being made here: {step}"
        elif maker in online:
            look, says = "run", f"On {who}'s PC: {step}"
        else:
            look, says = "wait", f"Waiting: {who}'s PC is offline"
    elif assets and all(a.state == "FAILED" for a in assets):
        reason = next((a.state_reason for a in assets if a.state_reason), None)
        look, says = "bad", "Stopped" + (f": {reason}" if reason else "")
    elif any(a.state == "INDEXED" for a in assets):
        look, says = "idle", "Footage ready - no video made from it yet"
    elif (campaign.state_reason or "").startswith("Approved. No video"):
        # Approved and nothing to download: the sentence says where the link is.
        look, says = "wait", str(campaign.state_reason).removeprefix("Approved. ")
    else:
        look, says = "idle", "Not started"

    return MakeRow(
        campaign_id=campaign.id,
        title=campaign.title or "Untitled campaign",
        approved=campaign.state in _APPROVED or campaign.id in pressed,
        maker_id=maker,
        maker_name=who,
        has_footage=bool(assets),
        in_flight=in_flight,
        look=look,
        says=says,
        clips=watchable,
    )


def _pressed(session: Session) -> frozenset[uuid.UUID]:
    """Campaigns a person pressed Approve on, for the brief as it now reads.

    Parked ones included: the press starts the video without waiting for the
    posting gates (``production_tasks``), so the line has to be here for the
    operator to watch it - or to paste the link a locked brief did not show.
    """
    from cros.infrastructure.workers.production_tasks import APPROVAL_SCOPE, NEVER_PRODUCED

    found = session.execute(
        select(GateClearance.campaign_id)
        .join(Campaign, Campaign.id == GateClearance.campaign_id)
        .where(
            GateClearance.policy_version == APPROVAL_SCOPE,
            GateClearance.content_hash == Campaign.content_hash,
            GateClearance.cleared_by.like("HUMAN:%"),
            Campaign.state.not_in([state.value for state in NEVER_PRODUCED]),
        )
    )
    return frozenset(uuid.UUID(str(cid)) for (cid,) in found)


def _rows(session: Session, viewer: users.SignedIn) -> list[MakeRow]:
    with_footage = select(Asset.campaign_id).where(Asset.campaign_id.is_not(None)).distinct()
    pressed = _pressed(session)
    query = select(Campaign).where(
        or_(
            Campaign.state.in_(_APPROVED),
            Campaign.id.in_(with_footage),
            Campaign.id.in_(pressed),
        )
    )
    if not viewer.is_admin:
        query = query.where(or_(Campaign.maker_id.is_(None), Campaign.maker_id == viewer.user_id))
    campaigns = list(session.scalars(query.order_by(Campaign.title)))
    ids = [c.id for c in campaigns]
    assets: dict[uuid.UUID, list[Asset]] = {i: [] for i in ids}
    clips: dict[uuid.UUID, list[Clip]] = {i: [] for i in ids}
    if ids:
        for asset in session.scalars(select(Asset).where(Asset.campaign_id.in_(ids))):
            assets[asset.campaign_id].append(asset)  # type: ignore[index]
        for clip in session.scalars(select(Clip).where(Clip.campaign_id.in_(ids))):
            clips[clip.campaign_id].append(clip)  # type: ignore[index]
    makers = {c.maker_id for c in campaigns if c.maker_id is not None}
    names: dict[uuid.UUID, str] = {}
    if makers:
        found = session.execute(select(User.id, User.display_name).where(User.id.in_(makers)))
        names = {uid: str(name) for uid, name in found}
    online = {m for m in makers if agents.online_for(session, m) is not None}
    rows = [
        _row(c, assets[c.id], clips[c.id], names=names, online=online, pressed=pressed)
        for c in campaigns
    ]
    # Mine first, then what is moving, then the rest: the line a maker is
    # looking for is the one he pressed.
    return sorted(
        rows,
        key=lambda r: (r.maker_id != viewer.user_id, not r.in_flight, r.title.lower()),
    )


def _makers(session: Session) -> list[tuple[uuid.UUID, str, bool]]:
    found = session.execute(
        select(User.id, User.display_name)
        .where(User.role == users.MAKER, User.disabled_at.is_(None))
        .order_by(User.display_name)
    ).all()
    return [(uid, str(name), agents.online_for(session, uid) is not None) for uid, name in found]


def _row_json(row: MakeRow) -> dict[str, Any]:
    return {
        "campaign_id": str(row.campaign_id),
        "title": row.title,
        "approved": row.approved,
        "maker_id": str(row.maker_id) if row.maker_id else None,
        "maker": row.maker_name,
        "has_footage": row.has_footage,
        "in_flight": row.in_flight,
        "look": row.look,
        "says": row.says,
        "clips": [str(c) for c in row.clips],
    }


@router.get("/make.json")
def make_json(request: Request) -> dict[str, Any]:
    viewer = _viewer(request)
    with session_scope() as session:
        rows = _rows(session, viewer)
    return {"rows": [_row_json(row) for row in rows]}


@router.get(PAGE_PATH, response_class=HTMLResponse)
def make_page(request: Request) -> HTMLResponse:
    viewer = _viewer(request)
    with session_scope() as session:
        rows = _rows(session, viewer)
        makers = _makers(session) if viewer.is_admin else []
        own_pc = agents.online_for(session, viewer.user_id) is not None if viewer.is_maker else None
    return HTMLResponse(_page(rows, viewer=viewer, makers=makers, own_pc_online=own_pc))


@router.get("/make/video/{clip_id}")
def video(clip_id: uuid.UUID, request: Request) -> StreamingResponse:
    """A finished clip, streamed through the dashboard."""
    _viewer(request)
    with session_scope() as session:
        clip = session.get(Clip, clip_id)
        key = clip.storage_key if clip is not None else None
    if not key:
        raise HTTPException(status_code=404, detail="This clip has no video.")
    storage = _storage()
    try:
        stored = storage.stat(key)
        body = storage.get(key)
    except CrosError as error:
        raise HTTPException(status_code=404, detail=error.message) from error

    def chunks() -> Iterator[bytes]:
        try:
            while block := body.read(_CHUNK):
                yield block
        finally:
            body.close()

    return StreamingResponse(
        chunks(),
        media_type=stored.content_type or "video/mp4",
        headers={"Content-Length": str(stored.size_bytes), "Cache-Control": "private"},
    )


# =============================================================================
# The button
# =============================================================================


class StartRequest(BaseModel):
    campaign_id: uuid.UUID
    link: str | None = Field(default=None, max_length=2000)
    #: The boss's choice. Absent or null: made here, on this machine.
    maker_id: uuid.UUID | None = None


def _check_token(token: str | None) -> None:
    if not token or not secrets.compare_digest(token, board_token()):
        raise HTTPException(status_code=403, detail="This request did not come from the page.")


def _is_drive(link: str) -> bool:
    from urllib.parse import urlsplit

    return urlsplit(link).netloc.lower().removeprefix("www.") in _DRIVE_HOSTS


@router.post("/make/start")
def start(
    body: StartRequest,
    request: Request,
    token: Annotated[str | None, Header(alias=TOKEN_HEADER)] = None,
) -> dict[str, Any]:
    _check_token(token)
    viewer = _viewer(request)
    link = (body.link or "").strip()
    if link and not link.lower().startswith("https://"):
        raise HTTPException(status_code=400, detail="A video link must start with https://.")

    with session_scope() as session:
        campaign = session.get(Campaign, body.campaign_id)
        if campaign is None:
            raise HTTPException(status_code=404, detail="No such campaign.")
        if viewer.is_admin:
            maker_id = body.maker_id
            if maker_id is not None:
                person = session.get(User, maker_id)
                if person is None or person.role != users.MAKER:
                    raise HTTPException(status_code=400, detail="That person is not a maker.")
        elif viewer.is_maker:
            if campaign.maker_id not in (None, viewer.user_id):
                owner = session.get(User, campaign.maker_id)
                raise HTTPException(
                    status_code=403,
                    detail=f"{owner.display_name if owner else 'Another maker'} makes this one.",
                )
            maker_id = viewer.user_id
        else:
            raise HTTPException(status_code=403, detail="Your account can look but not make.")

        who = "here"
        if maker_id is not None:
            person = session.get(User, maker_id)
            name = person.display_name if person is not None else "The maker"
            if agents.online_for(session, maker_id) is None:
                whose = "Your PC" if maker_id == viewer.user_id else f"{name}'s PC"
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"{whose} is offline. Start CROS-Agent on it, wait for it to say it "
                        "is connected, then press again."
                    ),
                )
            who = "your PC" if maker_id == viewer.user_id else f"{name}'s PC"

        walkable = [
            a.id
            for a in session.scalars(select(Asset).where(Asset.campaign_id == campaign.id))
            if a.state in _WALKABLE
        ]
        from cros.infrastructure.workers.production_tasks import (
            approved_on_the_card,
            may_produce,
        )

        approved = may_produce(session, campaign)
        if not link and not walkable and not approved:
            if approved_on_the_card(session, campaign):
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "Approved: the gates are reading the brief again, and the video starts "
                        "by itself when they finish. Or paste a video link to start now."
                    ),
                )
            raise HTTPException(
                status_code=409,
                detail=(
                    "Nothing to make yet: this campaign has no footage and is not approved. "
                    "Paste a video link."
                ),
            )
        campaign.maker_id = maker_id
        campaign_id = campaign.id

    jobs: list[tuple[str, dict[str, Any]]]
    if link and _is_drive(link):
        jobs = [
            (
                "cros.critical.ingest_from_drive",
                {"kwargs": {"link": link, "campaign_id": str(campaign_id), "note": "Make a video"}},
            )
        ]
    elif link:
        from cros.infrastructure.workers.asset_tasks import register_asset

        asset_id = register_asset(
            media_type="video/mp4", source_url=link, campaign_id=campaign_id, note="Make a video"
        )
        jobs = [("cros.critical.advance_asset", {"args": [str(asset_id)]})]
    elif walkable:
        jobs = [("cros.critical.advance_asset", {"args": [str(a)]}) for a in walkable]
    else:
        assert approved
        jobs = [("cros.critical.produce_campaign", {"args": [str(campaign_id)]})]

    try:
        for name, kwargs in jobs:
            _send(name, **kwargs)
    except Exception as exc:  # broker down: the choice of maker stands
        logger.warning("make.dispatch_failed", campaign_id=str(campaign_id), error=str(exc))
        return {
            "queued": False,
            "message": f"Saved, but the queue did not take it - is the worker running? ({exc})",
        }
    logger.info("make.started", campaign_id=str(campaign_id), on=who, jobs=len(jobs))
    where = "here" if who == "here" else f"on {who}"
    return {
        "queued": True,
        "message": f"Started {where}. The video appears on this line when it is ready.",
    }


# =============================================================================
# The page
# =============================================================================


def _e(text: object) -> str:
    return html.escape(str(text), quote=True)


def _choice(row: MakeRow, makers: list[tuple[uuid.UUID, str, bool]]) -> str:
    options = ['<option value="">This machine</option>']
    for uid, name, on in makers:
        selected = " selected" if row.maker_id == uid else ""
        state = "online" if on else "offline"
        options.append(f'<option value="{_e(uid)}"{selected}>{_e(name)} ({state})</option>')
    return f'<label class="who">Made on <select name="maker">{"".join(options)}</select></label>'


def _line(
    row: MakeRow, *, viewer: users.SignedIn, makers: list[tuple[uuid.UUID, str, bool]]
) -> str:
    videos = "".join(
        f'<video controls preload="metadata" playsinline src="/make/video/{_e(c)}"></video>'
        for c in row.clips[:3]
    )
    may_press = viewer.is_admin or viewer.is_maker
    controls = ""
    if may_press and not row.in_flight:
        link = (
            ""
            if row.has_footage
            else '<input name="link" type="url" inputmode="url" autocomplete="off" '
            'placeholder="Video link (https or Google Drive)">'
        )
        choice = _choice(row, makers) if viewer.is_admin else ""
        label = "Make another video" if row.clips else "Make the video"
        controls = (
            f'<form class="go" data-campaign="{_e(row.campaign_id)}">{link}{choice}'
            f'<button type="submit">{_e(label)}</button>'
            '<p class="msg" role="status"></p></form>'
        )
    return f"""<li class="line">
  <div class="head">
    <h2>{_e(row.title)}</h2>
    <span class="pill {row.look}">{_e(row.says)}</span>
  </div>
  {f'<div class="videos">{videos}</div>' if videos else ""}
  {controls}
</li>"""


_PAGE_CSS = """
  .sheet{max-width:86rem;margin:2.5rem auto;padding:2rem 2.5rem 3rem;
    background:var(--panel);border:1px solid var(--hair);border-radius:24px;
    backdrop-filter:blur(24px);-webkit-backdrop-filter:blur(24px)}
  nav.cros{padding-top:.4rem;margin-bottom:1.6rem}
  h1{margin:0 0 .3rem;font-size:1.7rem;font-weight:600;letter-spacing:-.02em}
  .lede{margin:0 0 1.4rem;color:var(--soft)}
  .lede a{color:var(--accent)}
  ul.lines{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:.8rem}
  li.line{border:1px solid var(--hair);border-radius:1rem;padding:1rem 1.2rem;
    background:rgba(10,10,15,.35)}
  .head{display:flex;flex-wrap:wrap;gap:.4rem 1rem;align-items:baseline;
    justify-content:space-between}
  .head h2{margin:0;font-size:1.05rem;font-weight:600;overflow-wrap:anywhere}
  .pill{padding:.2rem .7rem;border-radius:2rem;font-size:.78rem;background:var(--deadbg);
    color:var(--soft);max-width:100%;overflow-wrap:anywhere}
  .pill.good{background:var(--accentbg);color:var(--accent);font-weight:500}
  .pill.run{background:var(--calmbg);color:var(--calm);font-weight:500}
  .pill.wait{background:var(--waitbg);color:var(--wait);font-weight:500}
  .pill.bad{background:var(--badbg);color:var(--bad);font-weight:500}
  .videos{display:flex;flex-wrap:wrap;gap:.8rem;margin-top:.9rem}
  .videos video{width:min(15rem,100%);aspect-ratio:9/16;background:#000;border-radius:.7rem}
  form.go{display:flex;flex-wrap:wrap;gap:.6rem;align-items:center;margin-top:.9rem}
  form.go input{flex:1 1 16rem;min-width:0;font:inherit;color:var(--ink);background:var(--field);
    border:1px solid var(--rule);border-radius:.6rem;padding:.55rem .8rem}
  label.who{font-size:.85rem;color:var(--soft);display:flex;gap:.4rem;align-items:center}
  label.who select{font:inherit;color:var(--ink);background:var(--field);
    border:1px solid var(--rule);border-radius:.6rem;padding:.45rem .6rem}
  form.go button{font:inherit;font-weight:500;cursor:pointer;border-radius:.6rem;
    padding:.55rem 1.1rem;border:1px solid var(--accent);background:var(--accentbg);
    color:var(--accent)}
  form.go button:disabled{opacity:.5;cursor:default}
  .msg{flex-basis:100%;margin:0;font-size:.85rem;color:var(--soft);min-height:1rem}
  .msg.err{color:var(--bad)}
  .empty{color:var(--soft)}
  @media (max-width:40rem){
    .sheet{margin:0;border-radius:0;border:0;padding:1rem 1rem 2.5rem}
    .videos video{width:calc(50% - .4rem)}
  }
"""

_SCRIPT = """
const TOKEN = document.body.dataset.token;
document.querySelectorAll('form.go').forEach((form) => {
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    const button = form.querySelector('button');
    const msg = form.querySelector('.msg');
    const body = {campaign_id: form.dataset.campaign};
    const link = form.querySelector('input[name=link]');
    if (link && link.value.trim()) body.link = link.value.trim();
    const maker = form.querySelector('select[name=maker]');
    if (maker) body.maker_id = maker.value || null;
    button.disabled = true; msg.className = 'msg'; msg.textContent = 'Starting...';
    try {
      const response = await fetch('/make/start', {
        method: 'POST',
        headers: {'Content-Type': 'application/json', '__HEADER__': TOKEN},
        body: JSON.stringify(body),
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(data.detail || ('The server answered ' + response.status));
      msg.textContent = data.message;
      setTimeout(() => location.reload(), 2500);
    } catch (error) {
      msg.className = 'msg err'; msg.textContent = error.message; button.disabled = false;
    }
  });
});
// A line that is moving re-reads the page every 20 s, unless a form is being filled.
if (document.querySelector('.pill.run, .pill.wait')) {
  setInterval(() => {
    const typing = [...document.querySelectorAll('form.go input')].some((i) => i.value);
    if (!typing && document.visibilityState === 'visible') location.reload();
  }, 20000);
}
""".replace("__HEADER__", TOKEN_HEADER)


def _page(
    rows: list[MakeRow],
    *,
    viewer: users.SignedIn,
    makers: list[tuple[uuid.UUID, str, bool]],
    own_pc_online: bool | None,
) -> str:
    lines = "".join(_line(row, viewer=viewer, makers=makers) for row in rows)
    listing = (
        f'<ul class="lines">{lines}</ul>'
        if lines
        else '<p class="empty">No campaign is ready for a video yet.</p>'
    )
    if own_pc_online is False:
        lede = (
            "Your PC is not connected. Start CROS-Agent on it "
            '(see <a href="/account/agent">PCs</a>), '
            "then press <em>Make the video</em> on a line."
        )
    elif viewer.is_maker:
        lede = "Press <em>Make the video</em> on a line. It is made on your PC and plays here."
    elif viewer.is_admin:
        lede = (
            "Choose who makes each video - a friend's PC, or this machine - and press the button."
        )
    else:
        lede = "Your account reads only."
    return f"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>CROS &mdash; make a video</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Archivo:wght@400;500;600&amp;display=swap">
<style>
{_BASE_CSS}{_NAV_CSS}{_PAGE_CSS}
</style>
</head>
<body data-token="{_e(board_token())}">
<main class="sheet">
{_nav(PAGE_PATH, ("/make.json", "make.json"))}
<h1>Make a video</h1>
<p class="lede">{lede}</p>
{listing}
</main>
<script>{_SCRIPT}</script>
</body></html>"""
