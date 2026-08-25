"""How a clip's video actually reaches the operator.

The bug these cover was found the only way it could be: by asking why no video
had ever arrived. The card handed Telegram a **presigned URL** and let
Telegram's servers fetch it — elegant, and unworkable on a self-hosted
deployment, where the object store listens on loopback. The link resolved for
every process in the system and for nobody at Telegram, so the operator was
asked to approve a clip they had not been shown.

Uploading the bytes works regardless of where the bucket lives. The URL path
stays for a deployment whose store is publicly reachable, which is the only
case where handing off the fetch is worth pushing nothing through this process.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest

from cros.core.ports.notification import ActionButton, OutboundMessage
from cros.infrastructure.telegram.provider import TelegramNotificationProvider

pytestmark = pytest.mark.unit

CHAT = 4242


class RecordingApi:
    """A Bot API that records rather than sends."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.uploads: list[tuple[str, dict[str, str], dict[str, Any]]] = []

    def call(self, method: str, payload: dict[str, Any] | None = None) -> Any:
        self.calls.append((method, payload or {}))
        return {"message_id": 1, "chat": {"id": CHAT}}

    def upload(
        self,
        method: str,
        *,
        data: dict[str, str],
        files: dict[str, tuple[str, bytes, str]],
    ) -> Any:
        self.uploads.append((method, data, files))
        return {"message_id": 2, "chat": {"id": CHAT}}


def _provider(api: RecordingApi) -> TelegramNotificationProvider:
    return TelegramNotificationProvider(api, chat_id=CHAT)  # type: ignore[arg-type]


class TestSendingTheVideo:
    def test_bytes_are_uploaded_rather_than_linked(self) -> None:
        api = RecordingApi()

        _provider(api).send(
            OutboundMessage(text="watch this", media_bytes=b"\x00\x01mp4", media_filename="c.mp4")
        )

        assert api.calls == []
        method, _data, files = api.uploads[0]
        assert method == "sendVideo"
        assert files["video"] == ("c.mp4", b"\x00\x01mp4", "video/mp4")

    def test_bytes_win_over_a_url_when_both_are_present(self) -> None:
        """The fallback must not shadow the path that works everywhere."""
        api = RecordingApi()

        _provider(api).send(
            OutboundMessage(text="t", media_key="https://example.invalid/x.mp4", media_bytes=b"x")
        )

        assert api.uploads and not api.calls

    def test_a_url_is_still_sent_where_that_is_all_there_is(self) -> None:
        api = RecordingApi()

        _provider(api).send(OutboundMessage(text="t", media_key="https://example.invalid/x.mp4"))

        method, payload = api.calls[0]
        assert method == "sendVideo"
        assert payload["video"] == "https://example.invalid/x.mp4"

    def test_a_message_with_no_media_is_still_an_ordinary_message(self) -> None:
        api = RecordingApi()

        _provider(api).send(OutboundMessage(text="just words"))

        assert api.calls[0][0] == "sendMessage"
        assert api.uploads == []


class TestTheKeyboardSurvivesTheUpload:
    """The failure this exists for is silent.

    Telegram reads multipart fields as strings, so a keyboard sent as a nested
    object is not rejected — it is *ignored*. The operator gets the video and no
    buttons, and nothing anywhere says why.
    """

    def test_buttons_are_serialised_as_json_in_the_form(self) -> None:
        api = RecordingApi()
        button = ActionButton(action_id=uuid.uuid4(), label="Approve")

        _provider(api).send(
            OutboundMessage(text="t", media_bytes=b"x", buttons=(button,))
        )

        _method, data, _files = api.uploads[0]
        markup = json.loads(data["reply_markup"])
        assert markup["inline_keyboard"][0][0]["text"] == "Approve"

    def test_every_form_field_is_a_string(self) -> None:
        """httpx encodes a multipart form from strings; a stray dict or int is
        the kind of thing that works in one library version and not the next."""
        api = RecordingApi()
        button = ActionButton(action_id=uuid.uuid4(), label="Approve")

        _provider(api).send(OutboundMessage(text="t", media_bytes=b"x", buttons=(button,)))

        _method, data, _files = api.uploads[0]
        assert all(isinstance(value, str) for value in data.values())
