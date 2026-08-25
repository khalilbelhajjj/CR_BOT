"""One Google OAuth grant, exchanged for access tokens (SPEC 39).

Written for Drive and extracted when YouTube needed the same four lines. It is
the same exchange either way - a refresh token, a client id and a client secret
go up, an access token comes back - and the only thing that differs between the
two is the scope the operator consented to, which is not this class's business.

**A refresh token, never a service account.** A service account is a *different
identity*: on Drive it would own every file shared with it, which makes "who put
this here" unanswerable; on YouTube it has no channel at all and simply cannot
upload. Acting as the operator is the only arrangement where either adapter
means anything.

**Nothing here carries a credential into an error.** This is the one request in
the system whose *body* holds the client secret, so no ``httpx`` message from it
is ever repeated - failures are reported as the exception's type and a status
code. ``cros.core.redaction`` knows the ``ya29.`` and ``1//`` shapes as a second
line of defence.

**The margin on expiry matters more than it looks.** Without it a token checked
as valid can lapse in the milliseconds before the request that used it arrives,
and the symptom is an intermittent 401 against a configuration that is fine.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Final

import httpx

from cros.core.clock import Clock, SystemClock
from cros.core.errors import ProviderError, ProviderUnavailableError

#: Google's token endpoint. One for every product they sell.
REFRESH_URL: Final[str] = "https://oauth2.googleapis.com/token"

#: Refreshed this long before it actually expires.
EXPIRY_MARGIN: Final[timedelta] = timedelta(seconds=60)

#: What a grant is worth if Google declines to say. Their tokens are an hour;
#: assuming less costs an extra refresh, assuming more costs a 401.
DEFAULT_LIFETIME_S: Final[int] = 3600


class GoogleOAuth:
    """Holds one operator's grant and hands out valid access tokens.

    Not a client for anything. It has no notion of Drive or of YouTube, which is
    what lets one instance serve both if they ever share a grant - and, more
    usefully, what keeps the credential handling in one place to audit.
    """

    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str,
        refresh_token: str,
        client: httpx.Client,
        clock: Clock | None = None,
        grant_name: str = "Google",
        remediation: str = "re-issue the grant",
    ) -> None:
        self._client_id = client_id
        #: Held as plain strings because an HTTP body needs them. They arrive
        #: from ``Settings`` as ``SecretStr``, and are never logged, never put
        #: in an exception message, and never returned.
        self._client_secret = client_secret
        self._refresh_token = refresh_token
        self._client = client
        self._clock = clock or SystemClock()
        #: Only ever used to say *which* grant failed. Never a credential.
        self._grant_name = grant_name
        self._remediation = remediation
        self._access_token: str | None = None
        self._expires_at: datetime | None = None

    def token(self) -> str:
        """A valid access token, refreshing only when the held one is stale."""
        now = self._clock.now()
        if self._access_token and self._expires_at and now + EXPIRY_MARGIN < self._expires_at:
            return self._access_token

        try:
            response = self._client.post(
                REFRESH_URL,
                data={
                    "client_id": self._client_id,
                    "client_secret": self._client_secret,
                    "refresh_token": self._refresh_token,
                    "grant_type": "refresh_token",
                },
            )
        except httpx.HTTPError as exc:
            # Deliberately not ``str(exc)``: the body of this request carries
            # the client secret.
            raise ProviderUnavailableError(
                f"Could not reach Google to refresh the {self._grant_name} token",
                error_type=type(exc).__name__,
            ) from None

        if response.status_code >= 400:
            # A revoked or expired grant answers 400, not 401, and it is not
            # retryable: it is fixed by re-consenting, not by waiting.
            raise ProviderError(
                f"Google refused the {self._grant_name} refresh token",
                status=response.status_code,
                remediation=self._remediation,
            )

        payload = response.json()
        token = payload.get("access_token")
        if not token:
            raise ProviderError(f"Google returned no access token for the {self._grant_name} grant")
        self._access_token = str(token)
        self._expires_at = now + timedelta(
            seconds=int(payload.get("expires_in", DEFAULT_LIFETIME_S))
        )
        return self._access_token

    def authorization(self) -> dict[str, str]:
        """The header every Google REST call needs, and the only way out of here.

        Returning the header rather than the token is a small thing that pays:
        no caller ever holds the string, so no caller can accidentally log it or
        interpolate it into a URL.
        """
        return {"Authorization": f"Bearer {self.token()}"}
