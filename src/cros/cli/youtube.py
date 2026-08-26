"""Grant CROS the right to upload to your channel, and check what it got.

    python -m cros.cli.youtube --authorize   # one-time: consent, and print the token
    python -m cros.cli.youtube --check       # which channel, what quota, what privacy

**Why this exists as a command.** The OAuth consent has to happen in a browser,
signed in as the channel's owner, and it produces a refresh token that then has
to live in ``.env``. There is no way to derive it from a password and no way to
do it non-interactively the first time. So it is a command the operator runs
once, and everything after that is unattended.

The consent itself is :mod:`cros.infrastructure.google.consent`, shared with
Drive - the loopback dance is identical and only the scopes differ.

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
import sys
from collections.abc import Sequence
from typing import Any, Final

import httpx

from cros.core.config import get_settings
from cros.core.errors import ConfigurationError, CrosError, ProviderError
from cros.infrastructure.google import REFRESH_URL
from cros.infrastructure.google.consent import announce, grant
from cros.infrastructure.publishing.youtube import (
    API_URL,
    DEFAULT_DAILY_QUOTA,
    SCOPE,
    UPLOAD_QUOTA_UNITS,
)

READONLY_SCOPE: Final[str] = "https://www.googleapis.com/auth/youtube.readonly"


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

    refresh = grant(
        client_id=client_id,
        client_secret=client_secret,
        scopes=(SCOPE, READONLY_SCOPE),
        sign_in_as="Sign in as the account that OWNS the channel you want to publish to.",
    )
    announce("CROS_YOUTUBE_REFRESH_TOKEN", refresh)
    return 0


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
