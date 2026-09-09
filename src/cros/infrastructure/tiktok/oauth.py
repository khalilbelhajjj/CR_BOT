"""Holding a TikTok grant, and surviving the one thing that kills it.

Modelled on :mod:`cros.infrastructure.google.oauth`, and it would be a copy of
it but for one difference that matters more than everything they share:
**TikTok rotates the refresh token.** Every refresh may answer with a new one,
and its documentation is explicit - "you must use the newly-returned token if
the value is different than the previous one".

That makes a grant held only in ``.env`` a grant with a half-life. The first
refresh works, TikTok issues a new refresh token, CROS keeps using the old one,
and some hours later every call fails with a message about an invalid grant. It
looks exactly like a revoked authorisation and it is not; it is the client
having thrown away the credential it was handed. This is the family of failure
that has already cost this project a Drive token, so the rotation is handled
rather than noted.

**Handled means: told to somebody who can write it down.** This class does not
know about the database - it takes an ``on_rotate`` callback and calls it with
the new value. The composition root decides whether that persists to the
credential store, prints a line, or does nothing, and a caller that supplies
nothing gets the old behaviour with a warning in the log rather than a silent
loss.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Final

import httpx

from cros.core.clock import Clock, SystemClock
from cros.core.errors import ProviderError, ProviderUnavailableError
from cros.core.logging import get_logger

logger = get_logger(__name__)

TOKEN_URL: Final[str] = (
    "https://open.tiktokapis.com/v2/oauth/token/"  # noqa: S105 - an endpoint, not a secret
)

#: TikTok access tokens last 24 hours. Refreshed a minute early, like Google's,
#: so a call started just before expiry does not race the clock.
EXPIRY_MARGIN: Final[timedelta] = timedelta(seconds=60)
DEFAULT_LIFETIME_S: Final[int] = 86_400


class TikTokOAuth:
    """Holds one creator's grant and hands out valid access tokens."""

    def __init__(
        self,
        *,
        client_key: str,
        client_secret: str,
        refresh_token: str,
        client: httpx.Client,
        clock: Clock | None = None,
        on_rotate: Callable[[str], None] | None = None,
        remediation: str = (
            "re-issue the grant with the video.list scope and set CROS_TIKTOK_REFRESH_TOKEN"
        ),
    ) -> None:
        self._client_key = client_key
        #: Held as plain strings because an HTTP body needs them. They arrive
        #: from ``Settings`` as ``SecretStr``, and are never logged, never put
        #: in an exception message, and never returned.
        self._client_secret = client_secret
        self._refresh_token = refresh_token
        self._client = client
        self._clock = clock or SystemClock()
        self._on_rotate = on_rotate
        self._remediation = remediation
        self._access_token: str | None = None
        self._expires_at: datetime | None = None

    @property
    def refresh_token(self) -> str:
        """The current refresh token, which is not necessarily the one given.

        Exposed so a caller that could not supply ``on_rotate`` - a one-shot
        CLI, a check command - can still read the rotated value out and write
        it down itself.
        """
        return self._refresh_token

    def token(self) -> str:
        """A valid access token, refreshing only when the held one is stale."""
        now = self._clock.now()
        if self._access_token and self._expires_at and now + EXPIRY_MARGIN < self._expires_at:
            return self._access_token

        try:
            response = self._client.post(
                TOKEN_URL,
                data={
                    "client_key": self._client_key,
                    "client_secret": self._client_secret,
                    "grant_type": "refresh_token",
                    "refresh_token": self._refresh_token,
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
        except httpx.HTTPError as exc:
            # Deliberately not ``str(exc)``: the body of this request carries
            # the client secret.
            raise ProviderUnavailableError(
                "Could not reach TikTok to refresh the access token",
                error_type=type(exc).__name__,
            ) from None

        if response.status_code >= 400:
            # A revoked or expired grant is fixed by re-consenting, not by
            # waiting, so it is an error rather than an unavailability.
            raise ProviderError(
                "TikTok refused the refresh token",
                status=response.status_code,
                remediation=self._remediation,
            )

        payload = response.json()
        # TikTok reports failure in a 200 body as readily as in a status code.
        error = payload.get("error")
        if error and error != "ok":
            raise ProviderError(
                f"TikTok refused the refresh token: {payload.get('error_description') or error}",
                error=str(error),
                remediation=self._remediation,
            )

        token = payload.get("access_token")
        if not token:
            raise ProviderError("TikTok returned no access token")

        self._rotate(payload.get("refresh_token"))
        self._access_token = str(token)
        self._expires_at = now + timedelta(
            seconds=int(payload.get("expires_in", DEFAULT_LIFETIME_S))
        )
        return self._access_token

    def _rotate(self, issued: object) -> None:
        """Keep the refresh token TikTok just issued, and say it changed.

        The whole reason this class exists rather than a second use of
        ``GoogleOAuth``. Losing this value costs the grant, silently, hours
        later, in a way that reads as a revoked authorisation.
        """
        if not isinstance(issued, str) or not issued or issued == self._refresh_token:
            return

        self._refresh_token = issued
        if self._on_rotate is None:
            logger.warning(
                "tiktok.refresh_token_rotated",
                consequence=(
                    "TikTok issued a new refresh token and nothing here can write it "
                    "down; the grant in the environment is now stale and will stop "
                    "working when this process restarts"
                ),
                remediation="wire on_rotate, or re-issue the grant after a restart",
            )
            return

        try:
            self._on_rotate(issued)
        except Exception as exc:
            # Never let bookkeeping break the call that triggered it: the token
            # in hand is valid and the work should proceed. The warning is the
            # record that the *next* process start will need a new grant.
            logger.error(
                "tiktok.refresh_token_not_saved",
                error=str(exc),
                error_type=type(exc).__name__,
                consequence="the rotated refresh token was not persisted",
            )
        else:
            logger.info("tiktok.refresh_token_rotated", saved=True)

    def authorization(self) -> dict[str, str]:
        """The header every TikTok call needs, and the only way out of here.

        Returning the header rather than the token is a small thing that pays:
        no caller ever holds the string, so no caller can accidentally log it
        or interpolate it into a URL.
        """
        return {"Authorization": f"Bearer {self.token()}"}


__all__ = ["EXPIRY_MARGIN", "TOKEN_URL", "TikTokOAuth"]
