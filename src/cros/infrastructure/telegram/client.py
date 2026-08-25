"""A small, synchronous Telegram Bot API client (SPEC 4, SPEC 39).

Six methods are used - ``sendMessage``, ``editMessageText``, ``sendVideo``,
``answerCallbackQuery``, ``getUpdates`` and ``getMe`` - which is why this is
sixty lines of ``httpx`` rather than a framework. The Bot API is JSON over
HTTPS; the interesting part is not calling it, it is what CROS refuses to put
into it.

**The token never appears in a log line, an exception or an audit event.** It
lives in the URL path, which is where the Bot API puts it and where every HTTP
library helpfully includes it in error messages. So no ``httpx`` exception is
ever re-raised or formatted here: failures are caught and replaced with the
exception's *type* plus a redacted URL. ``cros.core.redaction`` already
recognises the token format as a second line of defence, and this is the first.

**Every call has a timeout.** A control plane that hangs on a socket is a
control plane that cannot be used in the emergency it exists for.

**Nothing retries.** An unanswered ``sendMessage`` for an approval request must
surface as "not delivered", because the caller's rule is that an undelivered
approval request is not an approval. Retrying a ``getUpdates`` that timed out
is the poll loop's job, and it already loops.
"""

from __future__ import annotations

from typing import Any, Final

import httpx

from cros.core.errors import ProviderError, ProviderUnavailableError
from cros.core.logging import get_logger

logger = get_logger(__name__)

DEFAULT_BASE_URL: Final[str] = "https://api.telegram.org"

#: Generous, because ``getUpdates`` holds the connection open for its own
#: long-poll window and the client must outlast it.
DEFAULT_TIMEOUT: Final[float] = 60.0


class BotApi:
    """One bot's connection to Telegram."""

    def __init__(
        self,
        token: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = DEFAULT_TIMEOUT,
        client: httpx.Client | None = None,
    ) -> None:
        if not token:
            raise ProviderError("Telegram bot token is empty; refusing to start")
        self._token = token
        self._base_url = base_url.rstrip("/")
        # Injectable so the contract tests can drive a MockTransport. Nothing
        # in the tests is allowed to reach the network.
        self._client = client or httpx.Client(timeout=timeout)

    def call(self, method: str, payload: dict[str, Any] | None = None) -> Any:
        """Invoke one Bot API method and return its ``result``.

        Raises:
            ProviderUnavailableError: the transport failed, or Telegram is
                rate-limiting or unavailable. Retryable in principle.
            ProviderError: Telegram answered and refused. Not retryable - the
                request was wrong, and sending it again produces the same
                refusal.
        """
        url = f"{self._base_url}/bot{self._token}/{method}"
        try:
            response = self._client.post(url, json=payload or {})
        except httpx.HTTPError as exc:
            # Deliberately not ``str(exc)``: httpx puts the request URL in its
            # message, and the URL contains the bot token.
            raise ProviderUnavailableError(
                "Telegram request failed",
                method=method,
                error_type=type(exc).__name__,
            ) from None

        return self._unwrap(method, response)

    def upload(
        self,
        method: str,
        *,
        data: dict[str, str],
        files: dict[str, tuple[str, bytes, str]],
    ) -> Any:
        """Invoke one Bot API method with a file attached, as multipart.

        Separate from :meth:`call` rather than folded into it, because the two
        encode their arguments differently and mixing them silently breaks the
        one that loses: Telegram reads a multipart request's fields as strings,
        so a keyboard has to arrive as *serialised* JSON in a form field, not as
        a nested object. A single method taking both shapes would make that a
        runtime surprise instead of a signature.

        The same error handling as ``call``, for the same reason - the URL
        carries the bot token, so the transport error is reported without it.
        """
        url = f"{self._base_url}/bot{self._token}/{method}"
        try:
            response = self._client.post(url, data=data, files=files)
        except httpx.HTTPError as exc:
            raise ProviderUnavailableError(
                "Telegram upload failed",
                method=method,
                error_type=type(exc).__name__,
            ) from None

        return self._unwrap(method, response)

    @staticmethod
    def _unwrap(method: str, response: httpx.Response) -> Any:
        try:
            body = response.json()
        except ValueError:
            raise ProviderUnavailableError(
                "Telegram returned a non-JSON body",
                method=method,
                status=response.status_code,
            ) from None

        if body.get("ok"):
            return body.get("result")

        description = str(body.get("description", "no description"))
        parameters = body.get("parameters") or {}

        # 429 and 5xx are the transport having a bad day; everything else is
        # this process having sent something wrong, and the difference decides
        # whether a caller should ever try again.
        if response.status_code == 429 or response.status_code >= 500:
            raise ProviderUnavailableError(
                "Telegram is unavailable",
                method=method,
                status=response.status_code,
                description=description,
                retry_after=parameters.get("retry_after"),
            )
        raise ProviderError(
            "Telegram refused the request",
            method=method,
            status=response.status_code,
            description=description,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> BotApi:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()
