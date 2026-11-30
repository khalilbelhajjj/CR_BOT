"""Sign-in for the dashboard, and the gate every other page sits behind.

**Why this exists.** Until 2026-10-22 the fence was the bind address: the API
listened on 127.0.0.1, and ``/board`` served the token that authorises every
press to whoever opened it. The operator wants the dashboard on the internet,
used by friends with their own accounts and by the operator as admin. On a
public host that page would hand the keys to anybody, so every page now wants
a signed-in user first.

**No exception for loopback, on purpose.** Behind the HTTPS proxy a server
needs, every request arrives from 127.0.0.1, so "local requests are trusted"
would be "every request is trusted".

What each role may do:

- ``admin`` - everything, exactly as before. The board's own token and
  ``CROS_CONTROL_OPERATOR_IDS`` still apply on top: signing in is who you are,
  the control plane still decides what a press may do.
- ``member`` - every page, read-only. Any request that is not a read is
  refused here, before it reaches a route.
- ``maker`` - a friend whose PC makes videos (2026-11-27): every page to
  read, and presses on two only - the Make-a-video page and his own PC's
  connection. Everything else he presses is refused here, like a member.

``/agent/*`` is not behind the cookie at all. Those routes are called by the
program on a maker's PC, which proves itself with its PC key on every request
(``agent_api``); a cookie would be the wrong credential for a program.
"""

from __future__ import annotations

import html
import secrets
import time
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable
from functools import lru_cache
from typing import Final
from urllib.parse import parse_qs, quote

from fastapi import APIRouter, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from cros.core.config import get_settings
from cros.core.logging import get_logger
from cros.infrastructure.postgres import users
from cros.infrastructure.postgres.session import session_scope
from cros.infrastructure.security.sessions import issue_session, read_session

logger = get_logger(__name__)

router = APIRouter(tags=["auth"])

COOKIE: Final = "cros_session"

#: Reachable signed out. Health checks are polled by Docker and by the proxy;
#: the sign-in page is the way in. Nothing else.
_OPEN_PATHS: Final = frozenset({"/health", "/ready", "/login", "/favicon.ico"})
#: The one write a member may make.
_MEMBER_WRITES: Final = frozenset({"/logout"})
#: Where a maker may press, as path prefixes: the Make-a-video page and his PC.
_MAKER_WRITE_PREFIXES: Final = ("/make/", "/account/agent/")
#: Called by the agent with its PC key, never with a cookie.
_AGENT_PREFIX: Final = "/agent/"
_READS: Final = frozenset({"GET", "HEAD", "OPTIONS"})

#: Ten wrong passwords for one address from one client in fifteen minutes, and
#: that pair waits. In memory: one API process, and a restart forgetting the
#: count is fine.
_MAX_FAILURES: Final = 10
_FAILURE_WINDOW_S: Final = 15 * 60
_failures: defaultdict[str, deque[float]] = defaultdict(deque)


@lru_cache(maxsize=1)
def _secret() -> bytes:
    configured = get_settings().session_secret.get_secret_value().strip()
    if not configured:
        logger.warning("auth.session_secret_unset", detail="minted per process")
    return (configured or secrets.token_urlsafe(48)).encode("utf-8")


def _max_age_seconds() -> int:
    return get_settings().session_max_age_hours * 3600


def _safe_next(target: str | None) -> str:
    """Back to where the person was going, and only ever to this site."""
    if not target or not target.startswith("/") or target.startswith("//") or "\\" in target:
        return "/board"
    return target


def _wants_json(request: Request) -> bool:
    path = request.url.path
    return (
        path.endswith(".json")
        or request.method not in _READS
        or "application/json" in request.headers.get("accept", "")
    )


def _came_over_https(request: Request) -> bool:
    """The visitor's leg was HTTPS, though the tunnel talks HTTP to the API.

    Trusting the header is safe in this direction only: a forged one can make
    the cookie stricter, never looser.
    """
    return request.headers.get("x-forwarded-proto", "").split(",")[0].strip() == "https"


def _too_many(key: str, now: float) -> bool:
    attempts = _failures[key]
    while attempts and now - attempts[0] > _FAILURE_WINDOW_S:
        attempts.popleft()
    return len(attempts) >= _MAX_FAILURES


async def gate(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
    """Let through a signed-in user; send everybody else to sign in."""
    path = request.url.path
    if path in _OPEN_PATHS or path.startswith(_AGENT_PREFIX):
        return await call_next(request)

    user = None
    token = request.cookies.get(COOKIE)
    if token:
        claim = read_session(token, secret=_secret(), now=int(time.time()))
        if claim is not None:

            def lookup() -> users.SignedIn | None:
                with session_scope() as session:
                    return users.signed_in(session, claim.user_id, claim.epoch)

            user = await run_in_threadpool(lookup)

    if user is None:
        if _wants_json(request):
            return JSONResponse({"detail": "Sign in first."}, status_code=401)
        target = path + (f"?{request.url.query}" if request.url.query else "")
        return RedirectResponse(f"/login?next={quote(target)}", status_code=303)

    if request.method not in _READS and not _may_write(user, path):
        return JSONResponse({"detail": "Your account can look but not change anything."}, 403)

    request.state.user = user
    return await call_next(request)


def _page(*, error: str | None, next_path: str, email: str = "") -> str:
    message = f'<p class="err" role="alert">{html.escape(error)}</p>' if error else ""
    return f"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>CROS &mdash; sign in</title>
<style>
  :root{{--bg:#0b0b10;--sheet:#15151c;--ink:#f2f2f5;--soft:#a3a3ad;--line:#2a2a35;
    --accent:#38bdf8;--err:#f87171}}
  @media (prefers-color-scheme: light){{
    :root{{--bg:#f4f4f7;--sheet:#fff;--ink:#16161d;--soft:#55555f;--line:#dcdce3;
      --accent:#0369a1;--err:#b91c1c}}
  }}
  *{{box-sizing:border-box}}
  body{{margin:0;min-height:100vh;display:grid;place-items:center;padding:1rem;
    background:var(--bg);color:var(--ink);font:16px/1.5 system-ui,sans-serif}}
  form{{width:100%;max-width:22rem;background:var(--sheet);border:1px solid var(--line);
    border-radius:16px;padding:2rem}}
  h1{{font-size:1.1rem;letter-spacing:.08em;margin:0 0 1.5rem}}
  label{{display:block;font-size:.85rem;color:var(--soft);margin:1rem 0 .3rem}}
  input{{width:100%;padding:.65rem .75rem;border-radius:8px;border:1px solid var(--line);
    background:transparent;color:var(--ink);font:inherit}}
  input:focus{{outline:2px solid var(--accent);outline-offset:1px}}
  button{{margin-top:1.5rem;width:100%;padding:.7rem;border:0;border-radius:8px;
    background:var(--accent);color:#04121c;font:600 1rem system-ui,sans-serif;cursor:pointer}}
  .err{{color:var(--err);font-size:.9rem;margin:0 0 .5rem}}
</style>
</head><body>
<form method="post" action="/login">
  <h1>LILK&#39;S CLIPPING</h1>
  {message}
  <input type="hidden" name="next" value="{html.escape(next_path)}">
  <label for="email">E-mail</label>
  <input id="email" name="email" type="email" autocomplete="username" required
    value="{html.escape(email)}" autofocus>
  <label for="password">Password</label>
  <input id="password" name="password" type="password" autocomplete="current-password" required>
  <button type="submit">Sign in</button>
</form>
</body></html>"""


@router.get("/", include_in_schema=False)
def home() -> RedirectResponse:
    """The bare address is the board, so a sign-in started there lands on a page."""
    return RedirectResponse("/board", status_code=303)


@router.get("/login", response_class=HTMLResponse)
def login_page(next: str | None = None) -> HTMLResponse:
    return HTMLResponse(_page(error=None, next_path=_safe_next(next)))


@router.post("/login")
async def login(request: Request) -> Response:
    form = parse_qs((await request.body()).decode("utf-8", "replace"))
    email = (form.get("email") or [""])[0].strip()
    password = (form.get("password") or [""])[0]
    next_path = _safe_next((form.get("next") or [""])[0])

    client = request.client.host if request.client else "unknown"
    key = f"{client}|{email.lower()}"
    now = time.monotonic()
    if _too_many(key, now):
        logger.warning("auth.login_throttled", client=client)
        return HTMLResponse(
            _page(error="Too many attempts. Wait fifteen minutes.", next_path=next_path),
            status_code=429,
        )

    def check() -> tuple[users.SignedIn, int] | None:
        with session_scope() as session:
            return users.authenticate(session, email=email, password=password)

    result = await run_in_threadpool(check)
    if result is None:
        _failures[key].append(now)
        logger.info("auth.login_refused", client=client)
        return HTMLResponse(
            _page(error="Wrong e-mail or password.", next_path=next_path, email=email),
            status_code=401,
        )

    _failures.pop(key, None)
    user, epoch = result
    logger.info("auth.login", user_id=str(user.user_id), role=user.role)
    response = RedirectResponse(next_path, status_code=303)
    response.set_cookie(
        COOKIE,
        issue_session(
            user.user_id,
            epoch,
            secret=_secret(),
            now=int(time.time()),
            max_age_seconds=_max_age_seconds(),
        ),
        max_age=_max_age_seconds(),
        httponly=True,
        samesite="lax",
        secure=get_settings().is_production or _came_over_https(request),
        path="/",
    )
    return response


@router.post("/logout")
def logout() -> Response:
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(COOKIE, path="/")
    return response


def _may_write(user: users.SignedIn, path: str) -> bool:
    if user.is_admin or path in _MEMBER_WRITES:
        return True
    return user.is_maker and path.startswith(_MAKER_WRITE_PREFIXES)
