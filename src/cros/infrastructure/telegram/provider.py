"""Telegram as an implementation of the notification port (SPEC 4, SPEC 23).

The port says: present a message with a set of one-shot actions. This turns
that into an inline keyboard, and it is where the port's central rule becomes
concrete - **callback data carries an action id and nothing else.**

Telegram callback data is unsigned, replayable and limited to 64 bytes. A UUID
is 36 characters, so the id fits with room to spare and nothing else needs to.
Anything more - a campaign id, a target state, a verdict - would be both
forgeable by whoever holds the chat and truncated by the limit, and the
truncation would be the *lucky* failure.

Buttons are laid out one per row. A row of two puts "Approve" and "Reject"
under the same thumb on a phone, and the difference between them is a campaign.
"""

from __future__ import annotations

import json
from typing import Any

from cros.core.errors import ProviderError
from cros.core.logging import get_logger
from cros.core.ports.notification import DeliveredMessage, OutboundMessage
from cros.infrastructure.telegram.client import BotApi

logger = get_logger(__name__)

#: Telegram's own ceiling. Longer text is refused by the API, so it is cut here
#: with a marker rather than lost to a 400 the operator never sees.
MAX_TEXT = 4096
_TRUNCATION_NOTE = "\n[…truncated]"

#: Telegram's ceiling on ``input_field_placeholder``.
MAX_PLACEHOLDER = 64


def _as_form(value: Any) -> str:
    """One Bot API argument, encoded for a multipart request.

    Telegram reads multipart fields as strings, so a nested value - a keyboard,
    a force_reply - has to arrive as serialised JSON rather than as an object.
    Getting this wrong does not error: the field is simply ignored, and the
    card arrives with the video and no buttons.
    """
    return value if isinstance(value, str) else json.dumps(value)


class TelegramNotificationProvider:
    """Delivers operator messages to one chat."""

    #: Telegram's own servers fetch a media URL, and on a deployment whose
    #: object store listens on loopback that fetch resolves for nobody - so a
    #: clip card uploads the bytes instead. See ``NotificationProvider``.
    fetches_media_urls: bool = False

    def __init__(self, api: BotApi, *, chat_id: int) -> None:
        self._api = api
        self._chat_id = chat_id

    @property
    def chat_id(self) -> int:
        return self._chat_id

    def send(self, message: OutboundMessage) -> DeliveredMessage:
        """Deliver a message, with its keyboard if it has one.

        Raises ``ProviderUnavailableError`` when delivery fails, and the
        caller's contract is to treat an undelivered approval request as *not
        approved*. Nothing here swallows that.
        """
        if message.media_bytes is not None or message.media_key is not None:
            return self._send_media(message)

        result = self._api.call(
            "sendMessage",
            {
                "chat_id": self._chat_id,
                "text": _fit(message.text),
                **self._optional(message),
            },
        )
        return self._delivered(result)

    def edit(self, delivered: DeliveredMessage, message: OutboundMessage) -> DeliveredMessage:
        """Rewrite a message in place - normally to take its buttons away.

        An edit that changes nothing is an error in the Bot API
        (``message is not modified``), which is why a consumed card is rewritten
        to the outcome text rather than merely stripped: the new text differs,
        so the edit always lands.
        """
        self._api.call(
            "editMessageText",
            {
                "chat_id": delivered.chat_id,
                "message_id": delivered.message_id,
                "text": _fit(message.text),
                **self._optional(message),
            },
        )
        return delivered

    def answer_callback(self, callback_query_id: str, text: str = "") -> None:
        """Clear the spinner on a pressed button.

        Best effort by design: the press has already been decided and
        committed by the time this runs, and a failure to dismiss a spinner
        must not be reported as a failure to approve.
        """
        try:
            self._api.call(
                "answerCallbackQuery",
                {"callback_query_id": callback_query_id, "text": text[:200]},
            )
        except ProviderError as exc:
            logger.warning("telegram.answer_callback_failed", error=str(exc))

    # --- Internals ----------------------------------------------------------

    def _send_media(self, message: OutboundMessage) -> DeliveredMessage:
        """A video with its caption - M6's video review, wired up now.

        Two ways, and the first is preferred.

                **The bytes, uploaded.** Telegram accepts the file itself on a
                multipart request, which works no matter where the object store lives.
                This is the path that matters on a self-hosted deployment: the bucket
                is on loopback, so a presigned URL is one Telegram's servers cannot
                resolve - and the operator was handed a card with no video and nothing
                saying why. Bot uploads are capped at 50 MB, which every clip this
                system cuts is far below.

                **A URL, fetched by Telegram.** Kept for a deployment whose object
                store *is* publicly reachable, where handing off the fetch avoids
                pushing the bytes through this process twice. Nothing here makes a
                bucket public to earn that.
        """
        if message.media_bytes is not None:
            result = self._api.upload(
                "sendVideo",
                data={
                    "chat_id": str(self._chat_id),
                    "caption": _fit(message.media_caption or message.text, limit=1024),
                    **{k: _as_form(v) for k, v in self._optional(message).items()},
                },
                files={"video": (message.media_filename, message.media_bytes, "video/mp4")},
            )
            return self._delivered(result)

        result = self._api.call(
            "sendVideo",
            {
                "chat_id": self._chat_id,
                "video": message.media_key,
                "caption": _fit(message.media_caption or message.text, limit=1024),
                **self._optional(message),
            },
        )
        return self._delivered(result)

    def _optional(self, message: OutboundMessage) -> dict[str, Any]:
        """The ``reply_markup``, of which a message may have exactly one.

        Buttons or a question, never both - the port refuses the combination in
        its own constructor, so the ``elif`` here is a consequence of that rule
        rather than a silent preference for one over the other.

        ``force_reply`` is what makes a typed answer routable. The operator's
        keyboard opens already aimed at the question, Telegram puts
        ``reply_to_message`` on what they send back, and the control plane looks
        the pending prompt up by the message id it is attached to. Without it the
        answer would arrive as a bare line of text with nothing tying it to the
        post it is about, and the only way back would be to remember somewhere
        what CROS last asked this chat - which is a conversation state, and a
        conversation state is a thing to get wrong at 2am.
        """
        payload: dict[str, Any] = {}
        if message.buttons:
            payload["reply_markup"] = {
                "inline_keyboard": [
                    # One button per row, and the id is the entire payload.
                    [{"text": button.label, "callback_data": str(button.action_id)}]
                    for button in message.buttons
                ]
            }
        elif message.force_reply:
            markup: dict[str, Any] = {"force_reply": True}
            if message.input_placeholder:
                # 64 is the documented ceiling. Probing the live API shows it is
                # not enforced at validation time today, which is exactly why it
                # is cut here rather than trusted: an undocumented tolerance is
                # not a promise, and the day it tightens the failure would be a
                # 400 on the question - a card stripped of its buttons with
                # nothing on screen to answer.
                markup["input_field_placeholder"] = message.input_placeholder[:MAX_PLACEHOLDER]
            payload["reply_markup"] = markup
        if message.parse_mode:
            payload["parse_mode"] = message.parse_mode
        return payload

    @staticmethod
    def _delivered(result: Any) -> DeliveredMessage:
        if not isinstance(result, dict):
            raise ProviderError("Telegram returned no message", got=type(result).__name__)
        chat = result.get("chat") or {}
        return DeliveredMessage(
            chat_id=int(chat.get("id", 0)),
            message_id=int(result.get("message_id", 0)),
        )


def _fit(text: str, limit: int = MAX_TEXT) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - len(_TRUNCATION_NOTE)] + _TRUNCATION_NOTE
