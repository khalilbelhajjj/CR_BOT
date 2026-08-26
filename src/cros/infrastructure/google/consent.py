"""The one-time browser consent that turns a Google client into a grant.

Two adapters need this and they need exactly the same thing: YouTube, to be
allowed to upload to a channel, and Drive, to be allowed to read the footage a
campaign hands out. Only the scopes and the wording differ, so only the scopes
and the wording are arguments.

**The loopback flow, not a paste-the-code one.** Google retired the
out-of-band redirect in 2022; the supported flow for a desktop client is a
redirect to ``127.0.0.1`` on a port the client picks. So this opens a browser,
listens on one local port for exactly one request, takes the code out of it and
shuts the listener down. Nothing stays open and nothing is reachable from
outside the machine.

**Why it cannot be unattended.** The consent has to happen in a browser, signed
in as the account that owns the thing being granted. There is no way to derive
a refresh token from a password. So it is a command an operator runs once, with
their hands on the keyboard, and everything after that is unattended.
"""

from __future__ import annotations

import http.server
import secrets
import socket
import threading
import urllib.parse
import webbrowser
from collections.abc import Sequence
from typing import Any, Final

import httpx

from cros.core.errors import ProviderError
from cros.infrastructure.google.oauth import REFRESH_URL

AUTH_URL: Final[str] = "https://accounts.google.com/o/oauth2/v2/auth"

#: How long the browser half of this is allowed to take before we stop waiting.
CONSENT_TIMEOUT_S: Final[int] = 300


def grant(
    *,
    client_id: str,
    client_secret: str,
    scopes: Sequence[str],
    sign_in_as: str,
) -> str:
    """Run the consent and return the refresh token, or refuse saying why.

    ``sign_in_as`` is printed above the browser opening. It is the only part of
    this an operator can get wrong in a way that is expensive and silent -
    granting from the wrong Google account produces a token that works and
    points at somebody else's channel or somebody else's Drive.
    """
    port = _free_port()
    redirect_uri = f"http://127.0.0.1:{port}"
    # Bound to the request and checked on the way back: without it, anything
    # that can reach the loopback port could feed this process a code.
    state = secrets.token_urlsafe(24)

    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(scopes),
        # Together these are what produce a *refresh* token rather than only an
        # access token. Without `prompt=consent`, Google declines to issue a new
        # refresh token to a client the account has already approved - which is
        # the single most confusing failure of this flow.
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
    }
    url = f"{AUTH_URL}?{urllib.parse.urlencode(params)}"

    print("Opening your browser to grant access.")
    print(f"{sign_in_as}\n")
    # Flushed, because this is read while the process is still blocked below.
    # Python buffers stdout when it is not a terminal, and an unflushed
    # "if nothing opens, paste this" arrives only once the wait has expired -
    # precisely when it is no longer of any use.
    print(f"If nothing opens, paste this into a browser:\n\n{url}\n", flush=True)

    catcher = _CodeCatcher(state=state)
    server = http.server.HTTPServer(("127.0.0.1", port), catcher.handler())
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    webbrowser.open(url)

    catcher.done.wait(timeout=CONSENT_TIMEOUT_S)
    server.shutdown()

    if catcher.error:
        raise ProviderError("Google refused the consent", detail=catcher.error)
    if not catcher.code:
        raise ProviderError(
            "No authorisation code arrived",
            remediation=f"the consent has to finish within {CONSENT_TIMEOUT_S // 60} minutes",
        )

    tokens = exchange(catcher.code, client_id, client_secret, redirect_uri)
    refresh = tokens.get("refresh_token")
    if not refresh:
        raise ProviderError(
            "Google returned no refresh token",
            remediation=(
                "revoke CROS's access at myaccount.google.com/permissions and run "
                "--authorize again; Google only issues a refresh token on a fresh consent"
            ),
        )
    return str(refresh)


def announce(variable: str, refresh: str) -> None:
    """Print the token the way it has to be pasted, and what it is."""
    print("\n" + "=" * 70)
    print("Add this line to .env, then run --check:\n")
    print(f"{variable}={refresh}")
    print("=" * 70)
    print("\nIt is a credential. It does not expire on a schedule, but it is")
    print("revoked by changing the account password or from")
    print("myaccount.google.com/permissions.")


def exchange(code: str, client_id: str, client_secret: str, redirect_uri: str) -> dict[str, Any]:
    """The authorisation code, for a refresh token."""
    response = httpx.post(
        REFRESH_URL,
        data={
            "code": code,
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        },
        timeout=30.0,
    )
    if response.status_code >= 400:
        # Not ``response.text``: the request body carried the client secret and
        # Google echoes parts of the request in some errors.
        raise ProviderError(
            "Google refused to exchange the authorisation code",
            status=response.status_code,
        )
    body = response.json()
    return body if isinstance(body, dict) else {}


class _CodeCatcher:
    """Receives exactly one redirect and remembers what was in it."""

    def __init__(self, *, state: str) -> None:
        self._state = state
        self.code: str | None = None
        self.error: str | None = None
        self.done = threading.Event()

    def handler(self) -> type[http.server.BaseHTTPRequestHandler]:
        catcher = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                if query.get("state", [""])[0] != catcher._state:
                    catcher.error = "the state did not match the one we sent"
                else:
                    catcher.code = query.get("code", [""])[0] or None
                    catcher.error = query.get("error", [""])[0] or catcher.error

                message = (
                    "CROS has the grant. You can close this tab."
                    if catcher.code
                    else f"Something went wrong: {catcher.error}"
                )
                body = f"<html><body style='font:16px sans-serif'>{message}</body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(body.encode())
                catcher.done.set()

            def log_message(self, *_: object) -> None:
                """Silence. The default handler prints the full request line,
                and the full request line contains the authorisation code."""

        return Handler


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])
