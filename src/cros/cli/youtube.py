"""Grant CROS the right to upload to your channel, and check what it got.

    python -m cros.cli.youtube --authorize   # one-time: consent, and print the token
    python -m cros.cli.youtube --check       # which channel, what quota, what privacy

**Why this exists as a command.** The OAuth consent has to happen in a browser,
signed in as the channel's owner, and it produces a refresh token that then has
to live in ``.env``. There is no way to derive it from a password and no way to
do it non-interactively the first time. So it is a command the operator runs
once, and everything after that is unattended.

**The loopback flow, not a paste-the-code one.** Google retired the
out-of-band redirect in 2022; the supported flow for a desktop client is a
redirect to ``127.0.0.1`` on a port the client picks. So this opens a browser,
listens on one local port for exactly one request, takes the code out of it, and
shuts the listener down. Nothing stays open and nothing is reachable from
outside the machine.

**Two scopes, and the second one is not decoration.** ``youtube.upload`` is what
publishing needs. ``youtube.readonly`` is added so that ``--check`` can say
*which channel* the grant belongs to before anything is ever uploaded to it -
posting to the wrong channel is the failure that is expensive and silent, and
confirming the identity of a channel is worth read access to it. It also means
the subscriber count CROS records comes from YouTube rather than from somebody
typing it, which is the difference between a measurement and a claim.
"""

from __future__ import annotations

import argparse
import http.server
import secrets
import socket
import sys
import threading
import urllib.parse
import webbrowser
from collections.abc import Sequence
from typing import Any, Final

import httpx

from cros.core.config import get_settings
from cros.core.errors import ConfigurationError, CrosError, ProviderError
from cros.infrastructure.google import REFRESH_URL
from cros.infrastructure.publishing.youtube import (
    API_URL,
    DEFAULT_DAILY_QUOTA,
    SCOPE,
    UPLOAD_QUOTA_UNITS,
)

AUTH_URL: Final[str] = "https://accounts.google.com/o/oauth2/v2/auth"
READONLY_SCOPE: Final[str] = "https://www.googleapis.com/auth/youtube.readonly"

#: How long the browser half of this is allowed to take before we stop waiting.
CONSENT_TIMEOUT_S: Final[int] = 300


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.authorize:
            return _authorize()
        return _check()
    except CrosError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m cros.cli.youtube",
        description="Grant and inspect CROS's permission to upload to your channel.",
    )
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument(
        "--authorize", action="store_true", help="consent in a browser, print the refresh token"
    )
    action.add_argument(
        "--check", action="store_true", help="which channel, what quota, what privacy"
    )
    return parser


# =============================================================================
# --authorize
# =============================================================================


def _authorize() -> int:
    settings = get_settings()
    client_id = settings.youtube_client_id
    client_secret = settings.youtube_client_secret.get_secret_value()
    if not (client_id and client_secret):
        raise ConfigurationError(
            "The YouTube OAuth client is not configured",
            remediation=(
                "create a Google Cloud project, enable the YouTube Data API v3, "
                "create an OAuth client of type 'Desktop app', and set "
                "CROS_YOUTUBE_CLIENT_ID and CROS_YOUTUBE_CLIENT_SECRET"
            ),
        )

    port = _free_port()
    redirect_uri = f"http://127.0.0.1:{port}"
    # Bound to the request and checked on the way back: without it, anything
    # that can reach the loopback port could feed this process a code.
    state = secrets.token_urlsafe(24)

    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": f"{SCOPE} {READONLY_SCOPE}",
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
    print("Sign in as the account that OWNS the channel you want to publish to.\n")
    print(f"If nothing opens, paste this into a browser:\n\n{url}\n")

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

    tokens = _exchange(catcher.code, client_id, client_secret, redirect_uri)
    refresh = tokens.get("refresh_token")
    if not refresh:
        raise ProviderError(
            "Google returned no refresh token",
            remediation=(
                "revoke CROS's access at myaccount.google.com/permissions and run "
                "--authorize again; Google only issues a refresh token on a fresh consent"
            ),
        )

    print("\n" + "=" * 70)
    print("Add this line to .env, then run --check:\n")
    print(f"CROS_YOUTUBE_REFRESH_TOKEN={refresh}")
    print("=" * 70)
    print("\nIt is a credential. It does not expire on a schedule, but it is")
    print("revoked by changing the account password or from")
    print("myaccount.google.com/permissions.")
    return 0


def _exchange(code: str, client_id: str, client_secret: str, redirect_uri: str) -> dict[str, Any]:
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


# =============================================================================
# --check
# =============================================================================


def _check() -> int:
    """Prove the grant works, and say what it is pointed at.

    Deliberately reports the channel's own numbers. They are what
    ``cros.cli.accounts --add`` needs, and a subscriber count read from YouTube
    is a measurement where a typed one is a claim - which is the difference the
    whole project is built on.
    """
    settings = get_settings()
    grant = settings.youtube_grant()
    if grant is None:
        raise ConfigurationError(
            "No YouTube grant is configured, so YouTube stays assisted",
            remediation="run --authorize, then set CROS_YOUTUBE_REFRESH_TOKEN",
        )

    client_id, client_secret, refresh_token = grant
    token = _access_token(client_id, client_secret, refresh_token)

    response = httpx.get(
        f"{API_URL}/channels",
        params={"part": "snippet,statistics", "mine": "true"},
        headers={"Authorization": f"Bearer {token}"},
        timeout=30.0,
    )
    if response.status_code >= 400:
        raise ProviderError(
            "YouTube refused to describe the channel",
            status=response.status_code,
            detail=str(response.json().get("error", {}).get("message", ""))[:200],
        )

    items = response.json().get("items") or []
    if not items:
        raise ProviderError(
            "The grant works but the account has no channel",
            remediation="create a channel on that account, then run --check again",
        )

    channel = items[0]
    snippet = channel.get("snippet", {})
    stats = channel.get("statistics", {})

    print(f"Channel      {snippet.get('title', '(untitled)')}")
    print(f"Handle       {snippet.get('customUrl', '(none)')}")
    print(f"Channel id   {channel.get('id', '')}")
    print(f"Created      {snippet.get('publishedAt', '')[:10]}")
    print(f"Country      {snippet.get('country', '(not set)')}")
    print(f"Subscribers  {_number(stats, 'subscriberCount')}")
    print(f"Videos       {_number(stats, 'videoCount')}")
    print(f"Views        {_number(stats, 'viewCount')}")
    print()
    print(f"Privacy      {settings.youtube_privacy_status}", end="")
    if settings.youtube_privacy_status == "private":
        # The default, and the one that silently earns nothing.
        print("   <- a private video gets no views, so no campaign pays for it")
    else:
        print()
    print(
        f"Quota        {UPLOAD_QUOTA_UNITS} units per upload against "
        f"{DEFAULT_DAILY_QUOTA}/day by default"
    )
    print(
        f"             = about {DEFAULT_DAILY_QUOTA // UPLOAD_QUOTA_UNITS} automatic "
        "uploads a day, resetting at midnight Pacific"
    )
    print()
    print("Link it to CROS with the numbers above:")
    print(
        "  python -m cros.cli.accounts --add --platform youtube "
        f"--handle {snippet.get('customUrl') or '@yourhandle'} "
        f"--followers {stats.get('subscriberCount', 0)} "
        f"--created {snippet.get('publishedAt', '')[:7]} --niche <yours>"
    )
    return 0


def _access_token(client_id: str, client_secret: str, refresh_token: str) -> str:
    response = httpx.post(
        REFRESH_URL,
        data={
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        },
        timeout=30.0,
    )
    if response.status_code >= 400:
        raise ProviderError(
            "Google refused the YouTube refresh token",
            status=response.status_code,
            remediation="run --authorize again; a grant can be revoked from the account",
        )
    token = response.json().get("access_token")
    if not token:
        raise ProviderError("Google returned no access token")
    return str(token)


def _number(stats: dict[str, Any], key: str) -> str:
    """A count, or the honest reason there isn't one.

    A channel can hide its subscriber count, and YouTube then omits the field.
    That is *unknown*, not zero - and writing zero into an eligibility decision
    is exactly the invented number the project forbids.
    """
    raw = stats.get(key)
    if raw is None:
        return "(hidden by the channel - not zero, unknown)"
    return f"{int(raw):,}"


if __name__ == "__main__":  # pragma: no cover - exercised as a subprocess
    raise SystemExit(main())
