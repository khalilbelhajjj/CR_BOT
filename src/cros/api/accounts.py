"""The connected-accounts page: every publishing account CROS knows about,
and what it currently believes about each one's health.

**A status page, not a connect flow.** CROS has no self-serve OAuth linking -
an account is added by an operator through ``python -m cros.cli.accounts
--add`` (SPEC 29), and its health is asserted by a human the same way, never
inferred here (see ``AccountStore``'s own docstring on why). A page offering
"Connect YouTube" buttons that call nothing real would be decoration over an
absence, which is the shape of defect this codebase keeps a whole README
section about avoiding. So this page reads ``AccountStore.all`` and shows
what is true; it does not pretend to add an account for you.

**Reads stay open**, for the same reason ``board.py`` and ``dashboard.py``
leave theirs open: the fence is the bind address, and this is one more page
behind it. See ``board.py``'s own module docstring for the fuller argument.
"""

from __future__ import annotations

import html
from typing import Any

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

from cros import __version__
from cros.api.board import _BASE_CSS, _DEFAULT_DOT, _PLATFORM_DOT
from cros.core.domain.enums import AccountHealth
from cros.infrastructure.postgres.accounts import AccountStore
from cros.infrastructure.postgres.models import Account
from cros.infrastructure.postgres.session import session_scope

router = APIRouter(tags=["accounts"])

_store = AccountStore()

#: How a health value reads to a person scanning, and which pill colour it
#: takes - three looks, the same "mine to answer / running / over" reduction
#: the board's own state pills use, plus a fourth for the specific case the
#: whole health column exists to catch: an account CROS cannot vouch for.
_HEALTH_WORD: dict[str, str] = {
    "HEALTHY": "healthy",
    "WATCH": "watch",
    "QUARANTINE": "quarantine",
    "DISABLED": "disabled",
    "UNKNOWN": "unknown",
}
_HEALTH_LOOK: dict[str, str] = {
    "HEALTHY": "good",
    "WATCH": "wait",
    "QUARANTINE": "bad",
    "DISABLED": "dead",
    "UNKNOWN": "dead",
}


def _e(text: object) -> str:
    return html.escape(str(text), quote=True)


def _row_json(row: Account) -> dict[str, Any]:
    return {
        "account_id": str(row.id),
        "platform": row.platform,
        "handle": row.handle,
        "display_name": row.display_name,
        "health": row.health,
        "health_reason": row.health_reason,
        "health_changed_at": row.health_changed_at.isoformat() if row.health_changed_at else None,
        "followers": row.followers,
        "niches": row.niches or [],
        "allows_allocation": AccountHealth(row.health).allows_allocation,
        "allows_publication": AccountHealth(row.health).allows_publication,
    }


@router.get("/accounts.json")
def accounts_json() -> dict[str, Any]:
    """Every linked account, as data."""
    with session_scope() as session:
        rows = _store.all(session)
    return {"version": __version__, "total": len(rows), "rows": [_row_json(row) for row in rows]}


def _dot(platform: str) -> str:
    color = _PLATFORM_DOT.get(platform.lower(), _DEFAULT_DOT)
    return f'<span class="dot" style="background:{color}"></span>'


def _health_pill(row: Account) -> str:
    look = _HEALTH_LOOK.get(row.health, "dead")
    word = _HEALTH_WORD.get(row.health, row.health.lower())
    title = f' title="{_e(row.health_reason)}"' if row.health_reason else ""
    return f'<span class="pill {look}"{title}>{_e(word)}</span>'


def _account_row(row: Account) -> str:
    niches = ", ".join(row.niches) if row.niches else ""
    followers = f"{row.followers:,} followers" if row.followers is not None else "followers unknown"
    name = row.display_name or row.handle

    return f"""<article class="card">
  <header>
    {_dot(row.platform)}
    <div class="who">
      <span class="src">{_e(row.platform)}</span>
      <span class="when">{_e(row.handle)}</span>
    </div>
    {_health_pill(row)}
  </header>
  <h2>{_e(name)}</h2>
  <div class="rate none">{_e(followers)}</div>
  <div class="chips">
    {f'<span class="chip soft">{_e(niches)}</span>' if niches else ""}
    {
        '<span class="chip soft">can allocate</span>'
        if AccountHealth(row.health).allows_allocation
        else '<span class="chip soft">cannot allocate</span>'
    }
  </div>
</article>"""


@router.get("/accounts", response_class=HTMLResponse)
def accounts_page() -> HTMLResponse:
    with session_scope() as session:
        rows = _store.all(session)
    return HTMLResponse(_page(rows))


def _page(rows: list[Account]) -> str:
    cards = "".join(_account_row(row) for row in rows) or (
        '<p class="empty">No account is linked yet. Add one with '
        "<code>python -m cros.cli.accounts --add</code>.</p>"
    )
    healthy = sum(1 for row in rows if row.health == "HEALTHY")

    return f"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>CROS &mdash; accounts</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Archivo:wght@400;500;600&amp;family=Newsreader:opsz,wght@6..72,300;6..72,400&amp;display=swap">
<style>
{_BASE_CSS}
  .sheet{{max-width:82rem;margin:0 auto;padding:0 1.25rem 5rem}}
  header.top{{
    display:flex;flex-wrap:wrap;gap:.6rem 1.5rem;align-items:baseline;
    position:sticky;top:0;z-index:5;margin:0 -1.25rem;padding:1.6rem 1.25rem 1rem;
    background:color-mix(in srgb, var(--bg) 90%, transparent);
    backdrop-filter:blur(10px);-webkit-backdrop-filter:blur(10px);
    border-bottom:1px solid var(--hair);
  }}
  header.top h1{{
    font-family:Newsreader,Georgia,serif;font-weight:300;letter-spacing:-.02em;
    font-size:clamp(1.7rem,4.5vw,2.6rem);margin:0;color:var(--ink);
  }}
  header.top nav{{margin-left:auto;display:flex;gap:1.1rem;font-size:.85rem}}
  header.top nav a{{color:var(--soft);text-decoration:none;border-bottom:1px solid transparent}}
  header.top nav a:hover{{color:var(--ink);border-color:var(--rule)}}
  header.top nav a.on{{color:var(--accent)}}
  .cli{{margin:1.1rem 0 1.6rem;font-size:.82rem;color:var(--faint)}}
  .cli code{{
    background:var(--field);border:1px solid var(--rule);border-radius:.3rem;
    padding:.1rem .4rem;color:var(--soft);
  }}
  .grid{{
    display:flex;flex-direction:column;
    border:1px solid var(--hair);border-radius:.75rem;overflow:hidden;background:var(--panel);
  }}
  .card{{
    background:transparent;border:0;border-bottom:1px solid var(--hair);
    padding:.95rem 1.1rem;
    display:grid;grid-template-columns:1fr auto;column-gap:1rem;row-gap:.4rem;align-items:start;
    transition:background .1s;
  }}
  .card:last-of-type{{border-bottom:0}}
  .card:hover{{background:var(--row-hover)}}
  .card>header{{grid-column:1/-1;display:flex;align-items:center;gap:.55rem}}
  .dot{{width:.5rem;height:.5rem;border-radius:50%;display:inline-block;flex:0 0 auto}}
  .who{{display:flex;flex-direction:column;gap:.1rem;min-width:0}}
  .src{{color:var(--soft);font-size:.8rem;text-transform:capitalize}}
  .when{{color:var(--faint);font-size:.74rem}}
  .pill{{
    margin-left:auto;padding:.2rem .6rem .2rem .5rem;border-radius:2rem;font-size:.72rem;
    white-space:nowrap;background:var(--calmbg);color:var(--calm);
    display:inline-flex;align-items:center;gap:.35rem;text-transform:capitalize;
  }}
  .pill::before{{content:"";width:.4rem;height:.4rem;border-radius:50%;background:currentColor;opacity:.6}}
  .pill.good{{background:var(--accentbg);color:var(--accent);font-weight:500}}
  .pill.good::before{{opacity:1}}
  .pill.wait{{background:var(--waitbg);color:var(--wait);font-weight:500}}
  .pill.wait::before{{opacity:1}}
  .pill.bad{{background:var(--badbg);color:var(--bad);font-weight:500}}
  .pill.bad::before{{opacity:1}}
  .pill.dead{{background:var(--deadbg);color:var(--dead)}}
  .card>h2{{
    grid-column:1;align-self:center;margin:0;font-size:1rem;font-weight:600;color:var(--ink);
  }}
  .card>.rate{{grid-column:2;grid-row:2;justify-self:end;align-self:center}}
  .rate.none{{font-size:.85rem;color:var(--faint)}}
  .card>.chips{{grid-column:1/-1}}
  .chips{{display:flex;flex-wrap:wrap;gap:.35rem}}
  .chip.soft{{
    font-size:.72rem;padding:.15rem .5rem;border-radius:.4rem;
    background:transparent;border:1px solid var(--hair);color:var(--faint);
  }}
  .empty{{color:var(--faint);padding:2rem 0}}
  .foot{{margin-top:3rem;padding-top:1rem;border-top:1px solid var(--hair);
    color:var(--faint);font-size:.78rem}}
</style>
</head><body>
<div class="sheet">
  <header class="top">
    <h1>{healthy} of {len(rows)} account{"" if len(rows) == 1 else "s"} healthy</h1>
    <nav>
      <a href="/board">Board</a>
      <a href="/clips">Clips</a>
      <a href="/dashboard">Earnings</a>
      <a class="on" href="/accounts">Accounts</a>
      <a href="/status">Status</a>
      <a href="/accounts.json">JSON</a>
    </nav>
  </header>

  <p class="cli">Linking and health are set from the CLI, not this page -
    <code>python -m cros.cli.accounts --add</code> and
    <code>--set-health</code>. This is a read of what is on file.</p>

  <div class="grid">{cards}</div>

  <p class="foot">
    {len(rows)} account(s) on file &middot; only a HEALTHY account may be allocated work
    (SPEC 49) &middot; CROS {_e(__version__)}
  </p>
</div>
</body></html>"""
