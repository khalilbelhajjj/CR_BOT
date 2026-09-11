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

#: What an *upload* gets instead, and it is a different kind of wait.
#:
#: A JSON call that has not answered in a minute is a control plane hanging on
#: a socket, which is the thing :data:`DEFAULT_TIMEOUT` exists to prevent. A
#: video upload is not waiting on Telegram at all - it is pushing thirty-odd
#: megabytes up a domestic connection, and how long that takes is a fact about
#: the uplink rather than a symptom of anything.
#:
#: Sharing the sixty seconds is what produced ``WriteTimeout`` on ``sendVideo``
#: for a 38MB clip: the request body had not finished leaving the machine. The
#: operator saw "Refused: Telegram upload failed" and a clip they could not
#: watch, with nothing to say the file was fine and the pipe was slow.
#:
#: Ten minutes covers Telegram's own 50MB ceiling for bots at about 700kbit/s
#: up, which is slower than anything this is likely to run on.
UPLOAD_TIMEOUT: Final[float] = 600.0


class BotApi:
    """One bot's connection to Telegram."""

    def __init__(
        self,
        token: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = DEFAULT_TIMEOUT,
        upload_timeout: float = UPLOAD_TIMEOUT,
        client: httpx.Client | None = None,
    ) -> None:
        if not token:
            raise ProviderError("Telegram bot token is empty; refusing to start")
        self._token = token
        self._base_url = base_url.rstrip("/")
        # Injectable so the contract tests can drive a MockTransport. Nothing
        # in the tests is allowed to reach the network.
        self._timeout = timeout
        self._upload_timeout = upload_timeout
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
            # Its own timeout, not the client's. See ``UPLOAD_TIMEOUT``: the
            # connect budget stays short because a Telegram that will not
            # accept a connection is still a fault, and only the reading and
            # writing of the body get the long window.
            response = self._client.post(
                url,
                data=data,
                files=files,
                timeout=httpx.Timeout(self._upload_timeout, connect=min(self._timeout, 30.0)),
            )
        except httpx.HTTPError as exc:
            raise ProviderUnavailableError(
                "Telegram upload failed",
                method=method,
                error_type=type(exc).__name__,
            ) from None

        return self._unwrap(method, response)

    def download_file(self, file_id: str) -> bytes:
        """Fetch a file the operator sent, by its Telegram file id.

        Two calls, because that is the shape of the Bot API: ``getFile``
        resolves the id to a temporary path, and the bytes come from a
        different host to the JSON API. The path is valid for about an hour and
        the id is not a URL, so there is nothing to store and re-fetch later.

        **The 20 MB ceiling is Telegram's, not ours**, and it applies to what a
        bot may *download* rather than to what a person may send - so an
        operator can be shown a 40 MB video in the chat that this cannot pull.
        The refusal names the number, because "it failed" would send somebody
        looking at their network.
        """
        info = self.call("getFile", {"file_id": file_id})
        path = str((info or {}).get("file_path") or "")
        if not path:
            raise ProviderError(
                "Telegram returned no path for that file",
                remediation="Send the video again; a file id is only good for about an hour.",
            )

        url = f"{self._base_url}/file/bot{self._token}/{path}"
        try:
            response = self._client.get(url)
        except httpx.HTTPError as exc:
            # Not ``str(exc)``: httpx puts the URL in its message, token included.
            raise ProviderUnavailableError(
                "Telegram file download failed",
                error_type=type(exc).__name__,
            ) from None

        if response.status_code >= 400:
            raise ProviderUnavailableError(
                "Telegram refused the file download",
                status_code=response.status_code,
            )
        return response.content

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
