"""A maker's PC: make its key, see whether it is connected, take it away.

A maker's videos are made on his own PC by the CROS-Agent program, which proves
itself with a PC key on every call (``agent_api``). This page is where that key
comes from. It is shown **once**, in the answer to the press that made it, and
never again: the server keeps only its SHA-256 (``agents``), so a lost key is
replaced by a new one, not recovered.

Who sees what:

- a ``maker`` sees his own PCs, may make a key and revoke his own;
- an ``admin`` sees every PC with its owner, may revoke any, and may make a key
  for his own PC - the boss can make videos on his machine the same way;
- a ``member`` reads the page and presses nothing (the gate refuses).

The presses carry the board's page token, like every other press on the
dashboard, so another site cannot make or revoke a key in a signed-in tab.
"""

from __future__ import annotations

import html
import os
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field

from cros.api.board import _BASE_CSS, _NAV_CSS, TOKEN_HEADER, _nav, board_token
from cros.core.errors import CrosError
from cros.infrastructure.postgres import agents, users
from cros.infrastructure.postgres.models import Agent
from cros.infrastructure.postgres.session import session_scope

router = APIRouter(tags=["account"])

PAGE_PATH = "/account/agent"
NOT_BUILT = (
    "CROS-Agent has not been built yet. The operator builds it once on his PC with "
    "scripts\\build_agent.ps1, and the download appears here."
)


def agent_zip() -> Path:
    """Where the built program is: ``CROS_AGENT_ZIP``, else ``dist`` under the
    working folder - the repository on the host, ``/app`` in the container,
    which mounts the host's ``dist`` read-only."""
    configured = os.environ.get("CROS_AGENT_ZIP")
    return Path(configured) if configured else Path.cwd() / "dist" / "CROS-Agent.zip"


class KeyRequest(BaseModel):
    name: str = Field(default="", max_length=200)


class RevokeRequest(BaseModel):
    agent_id: uuid.UUID


@dataclass(frozen=True, slots=True)
class PcView:
    """One PC as the page draws it, read out of the session before it closes."""

    agent_id: uuid.UUID
    name: str
    owner: str
    owner_id: uuid.UUID
    last_seen_at: datetime | None
    revoked_at: datetime | None
    online: bool
    capabilities: dict[str, Any]


def _view(agent: Agent, owner: str, *, now: datetime) -> PcView:
    return PcView(
        agent_id=agent.id,
        name=agent.name,
        owner=owner,
        owner_id=agent.user_id,
        last_seen_at=agent.last_seen_at,
        revoked_at=agent.revoked_at,
        online=agents.is_online(agent, now=now),
        capabilities=dict(agent.capabilities or {}),
    )


def _viewer(request: Request) -> users.SignedIn:
    viewer = getattr(request.state, "user", None)
    if not isinstance(viewer, users.SignedIn):
        raise HTTPException(status_code=401, detail="Sign in first.")
    return viewer


def _check_token(token: str | None) -> None:
    if not token or not secrets.compare_digest(token, board_token()):
        raise HTTPException(status_code=403, detail="This request did not come from the page.")


# =============================================================================
# Routes
# =============================================================================


@router.get(PAGE_PATH, response_class=HTMLResponse)
def agent_page(request: Request) -> HTMLResponse:
    viewer = _viewer(request)
    now = datetime.now(UTC)
    with session_scope() as session:
        rows = agents.listing(session, user_id=None if viewer.is_admin else viewer.user_id)
        views = [_view(agent, owner, now=now) for agent, owner in rows]
    return HTMLResponse(_page(views, viewer=viewer, now=now))


@router.get(f"{PAGE_PATH}/download")
def download(request: Request) -> FileResponse:
    """The program a maker runs on his PC, as the zip the build script made."""
    _viewer(request)
    built = agent_zip()
    if not built.is_file():
        raise HTTPException(status_code=404, detail=NOT_BUILT)
    return FileResponse(built, media_type="application/zip", filename="CROS-Agent.zip")


@router.post(f"{PAGE_PATH}/key")
def make_key(
    body: KeyRequest,
    request: Request,
    token: Annotated[str | None, Header(alias=TOKEN_HEADER)] = None,
) -> dict[str, str]:
    """A new PC and its key. The key is in this answer and nowhere else, ever."""
    _check_token(token)
    viewer = _viewer(request)
    if not (viewer.is_maker or viewer.is_admin):
        raise HTTPException(status_code=403, detail="Only a maker account connects a PC.")
    with session_scope() as session:
        agent, key = agents.create(session, user_id=viewer.user_id, name=body.name)
        made = {"agent_id": str(agent.id), "name": agent.name, "key": key}
    return made


@router.post(f"{PAGE_PATH}/revoke")
def revoke_key(
    body: RevokeRequest,
    request: Request,
    token: Annotated[str | None, Header(alias=TOKEN_HEADER)] = None,
) -> dict[str, Any]:
    """Take a PC's key away; the work it was holding fails now, not at its lease."""
    _check_token(token)
    viewer = _viewer(request)
    try:
        with session_scope() as session:
            agents.revoke(
                session, body.agent_id, by_user_id=viewer.user_id, is_admin=viewer.is_admin
            )
    except CrosError as error:
        raise HTTPException(status_code=403, detail=str(error)) from error
    return {"revoked": True, "agent_id": str(body.agent_id)}


# =============================================================================
# The page
# =============================================================================


def _e(text: object) -> str:
    return html.escape(str(text), quote=True)


def _ago(moment: datetime, now: datetime) -> str:
    seconds = max(0, int((now - moment).total_seconds()))
    if seconds < 60:
        return f"{seconds} s ago"
    if seconds < 3600:
        return f"{seconds // 60} min ago"
    if seconds < 48 * 3600:
        return f"{seconds // 3600} h ago"
    return moment.strftime("%d %b %Y")


def _state(view: PcView, now: datetime) -> tuple[str, str, str]:
    """(pill look, pill word, the sentence under it)."""
    if view.revoked_at is not None:
        return "dead", "revoked", f"Key revoked {_ago(view.revoked_at, now)}."
    if view.online:
        assert view.last_seen_at is not None
        return "good", "online", f"Connected - last heard {_ago(view.last_seen_at, now)}."
    if view.last_seen_at is None:
        return "wait", "offline", "Never connected yet. Start CROS-Agent on it with this key."
    return "wait", "offline", f"Last heard {_ago(view.last_seen_at, now)}."


def _row(view: PcView, *, viewer: users.SignedIn, now: datetime) -> str:
    look, word, sentence = _state(view, now)
    owner = f'<span class="owner">{_e(view.owner)}</span>' if viewer.is_admin else ""
    can_revoke = view.revoked_at is None and (viewer.is_admin or view.owner_id == viewer.user_id)
    button = (
        f'<button type="button" class="revoke" data-agent="{_e(view.agent_id)}">Revoke</button>'
        if can_revoke
        else ""
    )
    return f"""<li class="pc">
  <div class="what">
    <span class="name">{_e(view.name)}</span>{owner}
    <span class="said">{_e(sentence)}</span>
  </div>
  <span class="pill {look}">{_e(word)}</span>
  {button}
</li>"""


def _maker_steps() -> str:
    return """<ol class="steps">
  <li>Make a key below and copy it - it is shown once.</li>
  <li>Download CROS-Agent (below), unzip it and start <code>CROS-Agent.exe</code>.</li>
  <li>Paste the dashboard link and the key when it asks. The window then says it is connected,
    and this page shows the PC <em>online</em>.</li>
</ol>"""


def _download() -> str:
    built = agent_zip()
    if not built.is_file():
        return f'<p class="build">{_e(NOT_BUILT)}</p>'
    size = built.stat().st_size / 1024**2
    return (
        '<p class="download"><a class="button" href="/account/agent/download" '
        f"download>Download CROS-Agent</a> <span>zip, {size:.0f} MB, for Windows</span></p>"
    )


def _key_form() -> str:
    return """<form class="make" id="make">
  <label for="pc-name">Name of this PC</label>
  <div class="line">
    <input id="pc-name" name="name" maxlength="80" value="My PC" autocomplete="off">
    <button type="submit">Make a key</button>
  </div>
  <p class="msg" id="msg" role="status"></p>
</form>
<section class="made" id="made" hidden>
  <p><strong>Copy this key now.</strong> It is shown once; if you lose it, make a new one.</p>
  <div class="copyline"><code id="made-key"></code>
    <button type="button" data-copy="made-key">Copy</button></div>
  <p>Dashboard link to paste with it:</p>
  <div class="copyline"><code id="made-link"></code>
    <button type="button" data-copy="made-link">Copy</button></div>
  <button type="button" class="done" id="done">I copied it</button>
</section>"""


_PAGE_CSS = """
  .sheet{max-width:86rem;margin:2.5rem auto;padding:2rem 2.5rem 3rem;
    background:var(--panel);border:1px solid var(--hair);border-radius:24px;
    backdrop-filter:blur(24px);-webkit-backdrop-filter:blur(24px)}
  nav.cros{padding-top:.4rem;margin-bottom:1.6rem}
  h1{margin:0 0 .4rem;font-size:1.7rem;font-weight:600;letter-spacing:-.02em}
  .lede{margin:0 0 1.4rem;color:var(--soft)}
  .steps{margin:0 0 1.6rem;padding-left:1.3rem;color:var(--soft)}
  .steps li{margin:.25rem 0}
  code{font-family:ui-monospace,"SF Mono",Menlo,monospace;font-size:.85rem;
    background:var(--field);border:1px solid var(--rule);border-radius:.3rem;padding:.1rem .4rem;
    color:var(--ink);overflow-wrap:anywhere}
  .download{margin:0 0 1.6rem;display:flex;flex-wrap:wrap;gap:.6rem 1rem;align-items:center}
  .download span{color:var(--soft);font-size:.85rem}
  a.button{display:inline-block;font-weight:500;border-radius:.6rem;padding:.55rem 1rem;
    border:1px solid var(--accent);background:var(--accentbg);color:var(--accent);
    text-decoration:none}
  .build{margin:0 0 1.6rem;color:var(--wait);font-size:.9rem}
  form.make{margin:0 0 1.4rem}
  form.make label{display:block;font-size:.8rem;color:var(--soft);margin-bottom:.3rem}
  .line{display:flex;gap:.6rem;flex-wrap:wrap}
  .line input{flex:1 1 12rem;min-width:0;font:inherit;color:var(--ink);background:var(--field);
    border:1px solid var(--rule);border-radius:.6rem;padding:.55rem .8rem}
  button{font:inherit;font-weight:500;cursor:pointer;border-radius:.6rem;padding:.55rem 1rem;
    border:1px solid var(--accent);background:var(--accentbg);color:var(--accent)}
  button:hover{background:rgba(56,189,248,.25)}
  button:disabled{opacity:.5;cursor:default}
  .msg{min-height:1.2rem;margin:.5rem 0 0;font-size:.85rem;color:var(--bad)}
  .made{margin:0 0 1.6rem;padding:1rem 1.2rem;border:1px solid var(--accent);
    border-radius:.8rem;background:rgba(56,189,248,.06)}
  .made p{margin:.2rem 0 .5rem}
  .copyline{display:flex;gap:.6rem;align-items:center;margin-bottom:.8rem}
  .copyline code{flex:1 1 auto;min-width:0;padding:.45rem .6rem}
  .copyline button{flex:0 0 auto;padding:.35rem .8rem;font-size:.85rem}
  h2{font-size:1rem;font-weight:600;margin:1.6rem 0 .6rem}
  ul.pcs{list-style:none;margin:0;padding:0;border:1px solid var(--hair);border-radius:.9rem;
    overflow:hidden}
  li.pc{display:grid;grid-template-columns:1fr auto auto;gap:.4rem 1rem;align-items:center;
    padding:.9rem 1.1rem;border-bottom:1px solid var(--hair)}
  li.pc:last-child{border-bottom:0}
  .what{display:flex;flex-direction:column;gap:.1rem;min-width:0}
  .name{font-weight:500;overflow-wrap:anywhere}
  .owner{font-size:.8rem;color:var(--soft)}
  .said{font-size:.82rem;color:var(--faint)}
  .pill{padding:.2rem .65rem;border-radius:2rem;font-size:.75rem;white-space:nowrap;
    justify-self:start;
    background:var(--deadbg);color:var(--dead)}
  .pill.good{background:var(--accentbg);color:var(--accent);font-weight:500}
  .pill.wait{background:var(--waitbg);color:var(--wait);font-weight:500}
  button.revoke{border-color:var(--rule);background:none;color:var(--soft);padding:.35rem .8rem;
    font-size:.82rem}
  button.revoke.armed{border-color:var(--bad);color:var(--bad);background:var(--badbg)}
  .empty{color:var(--soft);padding:1rem 1.1rem;margin:0}
  @media (max-width:40rem){
    .sheet{margin:0;border-radius:0;border:0;padding:1rem 1rem 2.5rem}
    li.pc{grid-template-columns:1fr auto}
    li.pc .what{grid-column:1/-1}
  }
"""

_SCRIPT = """
const TOKEN = document.body.dataset.token;
async function post(path, body) {
  const response = await fetch(path, {
    method: 'POST',
    headers: {'Content-Type': 'application/json', '__HEADER__': TOKEN},
    body: JSON.stringify(body),
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.detail || ('The server answered ' + response.status));
  return data;
}
const form = document.getElementById('make');
if (form) {
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    const button = form.querySelector('button');
    const msg = document.getElementById('msg');
    button.disabled = true; msg.textContent = '';
    try {
      const made = await post('__PATH__/key', {name: document.getElementById('pc-name').value});
      document.getElementById('made-key').textContent = made.key;
      document.getElementById('made-link').textContent = location.origin;
      document.getElementById('made').hidden = false;
      form.hidden = true;
    } catch (error) {
      msg.textContent = error.message;
      button.disabled = false;
    }
  });
}
document.querySelectorAll('[data-copy]').forEach((button) => {
  button.addEventListener('click', async () => {
    const text = document.getElementById(button.dataset.copy).textContent;
    try { await navigator.clipboard.writeText(text); button.textContent = 'Copied'; }
    catch (error) {
      const range = document.createRange();
      range.selectNodeContents(document.getElementById(button.dataset.copy));
      const selection = getSelection(); selection.removeAllRanges(); selection.addRange(range);
      button.textContent = 'Press Ctrl+C';
    }
  });
});
const done = document.getElementById('done');
if (done) done.addEventListener('click', () => location.reload());
document.querySelectorAll('button.revoke').forEach((button) => {
  let timer = null;
  button.addEventListener('click', async () => {
    if (!button.classList.contains('armed')) {
      button.classList.add('armed'); button.textContent = 'Press again to revoke';
      timer = setTimeout(() => {
        button.classList.remove('armed'); button.textContent = 'Revoke';
      }, 4000);
      return;
    }
    clearTimeout(timer); button.disabled = true; button.textContent = 'Revoking...';
    try { await post('__PATH__/revoke', {agent_id: button.dataset.agent}); location.reload(); }
    catch (error) { button.disabled = false; button.textContent = error.message; }
  });
});
""".replace("__HEADER__", TOKEN_HEADER).replace("__PATH__", PAGE_PATH)


def _page(views: list[PcView], *, viewer: users.SignedIn, now: datetime) -> str:
    may_make = viewer.is_maker or viewer.is_admin
    if viewer.is_admin:
        title = "PCs"
        lede = (
            "Every PC connected to CROS, with its owner. A maker's videos are made on his PC; "
            "you can connect your own the same way, and revoke any key."
        )
    elif viewer.is_maker:
        title = "Your PC"
        lede = "The videos of the campaigns you make are made on your PC, by CROS-Agent."
    else:
        title = "PCs"
        lede = "Your account reads only. A PC is connected from a maker account."

    rows = "".join(_row(view, viewer=viewer, now=now) for view in views)
    listing = f'<ul class="pcs">{rows}</ul>' if rows else '<p class="empty">No PC yet.</p>'
    online = sum(1 for view in views if view.online)
    heading = f"{len(views)} PC{'s' if len(views) != 1 else ''}, {online} online"

    return f"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>CROS &mdash; {_e(title)}</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Archivo:wght@400;500;600&amp;display=swap">
<style>
{_BASE_CSS}{_NAV_CSS}{_PAGE_CSS}
</style>
</head>
<body data-token="{_e(board_token())}">
<main class="sheet">
{_nav(PAGE_PATH)}
<h1>{_e(title)}</h1>
<p class="lede">{_e(lede)}</p>
{_maker_steps() if viewer.is_maker else ""}
{_download() if may_make else ""}
{_key_form() if may_make else ""}
<h2>{_e(heading)}</h2>
{listing}
</main>
<script>{_SCRIPT}</script>
</body></html>"""
