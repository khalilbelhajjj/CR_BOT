"""Uploading to YouTube, against a transport that never leaves the process.

The first automatic publication path in CROS, so these tests are about the two
things that are easy to get wrong and silent when you do:

* **what is actually sent.** A privacy status nobody checked is how an operator
  discovers, a week later, that six videos went out public - or that six went
  out private and earned nothing. A tag truncated instead of dropped posts a
  different word than the brief asked for.
* **which failures are worth retrying.** YouTube answers 403 both for an
  exhausted daily quota, which is fixed by waiting, and for a missing scope,
  which is not. Retrying the second forever is a loop.

The M4/M6 lesson stands and is not repealed by any of this: an adapter over an
external system is not verified by its unit tests. These pin the shape of the
request and the reading of the reply; the first real upload is what finds the
rest.
"""

from __future__ import annotations

import io
import json
from typing import Any
from uuid import uuid4

import httpx
import pytest

from cros.core.domain.enums import PostVisibility, PublishMode
from cros.core.errors import ProviderError, ProviderUnavailableError
from cros.core.ports.publisher import Publisher, PublishRequest
from cros.infrastructure.fakes.storage import InMemoryStorage
from cros.infrastructure.publishing.youtube import (
    MAX_TAGS_CHARS,
    MAX_TITLE_CHARS,
    UPLOAD_QUOTA_UNITS,
    YouTubePublisher,
)

pytestmark = pytest.mark.unit

MEDIA_KEY = "clips/abc.mp4"
MEDIA = b"\x00\x01video-bytes" * 64
SESSION_URL = "https://www.googleapis.com/upload/youtube/v3/videos?upload_id=xyz"


class Recorder:
    """Answers YouTube, and remembers exactly what it was asked."""

    def __init__(
        self,
        *,
        begin: httpx.Response | None = None,
        send: httpx.Response | None = None,
    ) -> None:
        self._begin = begin
        self._send = send
        self.requests: list[httpx.Request] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(
                200, json={"access_token": "ya29.a-fresh-token", "expires_in": 3600}
            )
        if request.method == "POST":
            return self._begin or httpx.Response(200, headers={"Location": SESSION_URL})
        return self._send or httpx.Response(200, json={"id": "vid_123"})

    @property
    def metadata(self) -> dict[str, Any]:
        """The body of the request that registered the video."""
        post = next(
            r for r in self.requests if r.method == "POST" and r.url.host == "www.googleapis.com"
        )
        return json.loads(post.content)

    @property
    def uploads(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == "PUT"]


def _storage() -> InMemoryStorage:
    storage = InMemoryStorage()
    storage.put(MEDIA_KEY, io.BytesIO(MEDIA), content_type="video/mp4")
    return storage


def _publisher(recorder: Recorder, **kwargs: Any) -> YouTubePublisher:
    defaults: dict[str, Any] = {
        "storage": _storage(),
        "client_id": "client-id.apps.googleusercontent.com",
        "client_secret": "client-secret",
        "refresh_token": "1//0grefresh",
        "client": httpx.Client(transport=httpx.MockTransport(recorder.handle)),
    }
    defaults.update(kwargs)
    return YouTubePublisher(**defaults)


def _request(**kwargs: Any) -> PublishRequest:
    defaults: dict[str, Any] = {
        "clip_id": uuid4(),
        "account_id": uuid4(),
        "platform": "youtube",
        "media_key": MEDIA_KEY,
        "caption": "Three minutes that changed how I budget\n\nFull episode linked.",
        "hashtags": ("#ad", "#finance"),
        "idempotency_key": "key-1",
    }
    defaults.update(kwargs)
    return PublishRequest(**defaults)


# =============================================================================
# The upload itself
# =============================================================================


class TestTheUpload:
    def test_it_registers_metadata_then_sends_the_bytes(self) -> None:
        """Two requests, which is what resumable means.

        Registering first is what makes a rejected title cost no upload.
        """
        recorder = Recorder()
        _publisher(recorder).publish(_request())

        calls = [r for r in recorder.requests if r.url.host == "www.googleapis.com"]
        assert [r.method for r in calls] == ["POST", "PUT"]
        assert calls[1].url == httpx.URL(SESSION_URL)
        assert calls[1].content == MEDIA

    def test_it_returns_where_the_video_landed(self) -> None:
        result = _publisher(Recorder()).publish(_request()).result

        assert result.external_post_id == "vid_123"
        assert result.url == "https://www.youtube.com/shorts/vid_123"
        assert result.published is True
        assert result.mode is PublishMode.OFFICIAL_API

    def test_it_announces_the_size_before_sending_it(self) -> None:
        """``X-Upload-Content-Length`` is how YouTube rejects an oversized file
        before the bytes are on the wire rather than after."""
        recorder = Recorder()
        _publisher(recorder).publish(_request())

        post = next(r for r in recorder.requests if r.method == "POST" and "upload" in str(r.url))
        assert post.headers["x-upload-content-length"] == str(len(MEDIA))

    def test_a_missing_session_url_is_refused_rather_than_guessed(self) -> None:
        recorder = Recorder(begin=httpx.Response(200))
        with pytest.raises(ProviderError, match="session URL"):
            _publisher(recorder).publish(_request())

    def test_an_accepted_upload_with_no_id_is_refused(self) -> None:
        """A publication CROS cannot name is not a publication it can measure."""
        recorder = Recorder(send=httpx.Response(200, json={}))
        with pytest.raises(ProviderError, match="no video id"):
            _publisher(recorder).publish(_request())


class TestWhatItCosts:
    def test_the_quota_is_recorded_as_a_unit_not_as_money(self) -> None:
        """The API is free. What runs out is quota, so quota is what is counted."""
        usage = _publisher(Recorder()).publish(_request()).usage

        assert usage.cost.amount == 0
        assert usage.units["quota_units"] == UPLOAD_QUOTA_UNITS
        assert usage.units["bytes"] == len(MEDIA)

    def test_the_video_id_is_the_provider_request_id(self) -> None:
        usage = _publisher(Recorder()).publish(_request()).usage
        assert usage.provider_request_id == "vid_123"


# =============================================================================
# Declarations: the two fields nobody should be surprised by
# =============================================================================


class TestDeclarations:
    def test_privacy_defaults_to_private(self) -> None:
        """An accidentally public video cannot be made un-seen."""
        recorder = Recorder()
        _publisher(recorder).publish(_request())
        assert recorder.metadata["status"]["privacyStatus"] == "private"

    def test_privacy_is_sent_exactly_as_configured(self) -> None:
        recorder = Recorder()
        _publisher(recorder, privacy_status="public").publish(_request())
        assert recorder.metadata["status"]["privacyStatus"] == "public"

    def test_made_for_kids_is_declared_not_omitted(self) -> None:
        """YouTube requires it, and it is a legal declaration (COPPA).

        Sent verbatim from configuration: CROS cannot look at a video and know
        the answer, so it does not decide this one.
        """
        recorder = Recorder()
        _publisher(recorder).publish(_request())
        assert recorder.metadata["status"]["selfDeclaredMadeForKids"] is False

        recorder = Recorder()
        _publisher(recorder, made_for_kids=True).publish(_request())
        assert recorder.metadata["status"]["selfDeclaredMadeForKids"] is True


# =============================================================================
# Fitting a caption into YouTube's fields
# =============================================================================


class TestTitle:
    def test_it_uses_the_caption_s_first_line(self) -> None:
        recorder = Recorder()
        _publisher(recorder).publish(_request())
        assert recorder.metadata["snippet"]["title"] == ("Three minutes that changed how I budget")

    def test_an_explicit_title_wins(self) -> None:
        recorder = Recorder()
        _publisher(recorder).publish(_request(metadata={"title": "Budget in 60 seconds"}))
        assert recorder.metadata["snippet"]["title"] == "Budget in 60 seconds"

    def test_an_empty_caption_still_produces_a_title(self) -> None:
        """YouTube refuses an upload with no title outright."""
        recorder = Recorder()
        _publisher(recorder).publish(_request(caption=""))
        assert recorder.metadata["snippet"]["title"].startswith("Clip ")

    def test_a_long_title_is_cut_to_the_limit(self) -> None:
        recorder = Recorder()
        _publisher(recorder).publish(_request(caption="word " * 60))
        assert len(recorder.metadata["snippet"]["title"]) <= MAX_TITLE_CHARS

    def test_angle_brackets_are_removed(self) -> None:
        """YouTube rejects the whole request over them."""
        recorder = Recorder()
        _publisher(recorder).publish(_request(caption="A <script> in the title"))
        title = recorder.metadata["snippet"]["title"]
        assert "<" not in title and ">" not in title


class TestDescriptionAndTags:
    def test_the_description_carries_the_hashtags_the_brief_obliges(self) -> None:
        """This used to assert the opposite, and the opposite was wrong.

        The description posted ``caption`` alone and the hashtags went to
        YouTube's ``tags`` field - metadata, invisible on the video, and not
        what a brief means by "MUST use these hashtags". A person publishing
        the same clip by hand pasted them, because the assisted package
        assembled them; CROS publishing it did not, and nothing on the video
        showed the difference. Both paths now post ``full_caption``.
        """
        recorder = Recorder()
        request = _request()
        _publisher(recorder).publish(request)

        description = recorder.metadata["snippet"]["description"]
        assert description == request.full_caption().strip()
        for hashtag in request.hashtags:
            assert hashtag in description

    def test_hashtags_become_tags_without_the_hash(self) -> None:
        recorder = Recorder()
        _publisher(recorder).publish(_request())
        assert recorder.metadata["snippet"]["tags"] == ["ad", "finance"]

    def test_a_tag_is_dropped_whole_never_truncated(self) -> None:
        """A truncated tag is a different word than the brief asked for."""
        long_tag = "#" + ("a" * (MAX_TAGS_CHARS - 10))
        recorder = Recorder()
        _publisher(recorder).publish(_request(hashtags=(long_tag, "#thisoneisdropped")))

        tags = recorder.metadata["snippet"]["tags"]
        assert tags == [long_tag.lstrip("#")]
        assert sum(len(t) for t in tags) + len(tags) - 1 <= MAX_TAGS_CHARS

    def test_required_tags_survive_because_order_is_kept(self) -> None:
        """The brief's own hashtags come first, so they are the last to be cut."""
        filler = tuple(f"#{'x' * 40}{n}" for n in range(20))
        recorder = Recorder()
        _publisher(recorder).publish(_request(hashtags=("#ad", *filler)))
        assert recorder.metadata["snippet"]["tags"][0] == "ad"

    def test_empty_hashtags_are_skipped(self) -> None:
        recorder = Recorder()
        _publisher(recorder).publish(_request(hashtags=("#", "  ", "#real")))
        assert recorder.metadata["snippet"]["tags"] == ["real"]


# =============================================================================
# When YouTube says no
# =============================================================================


class TestFailures:
    def test_an_exhausted_quota_is_retryable_and_says_how_many_a_day(self) -> None:
        """The number an operator actually needs: six."""
        recorder = Recorder(
            begin=httpx.Response(
                403,
                json={
                    "error": {
                        "message": "The request cannot be completed because you have "
                        "exceeded your quota.",
                        "errors": [{"reason": "quotaExceeded"}],
                    }
                },
            )
        )
        with pytest.raises(ProviderUnavailableError) as caught:
            _publisher(recorder).publish(_request())
        assert "6 uploads" in str(caught.value).replace("about ", "")

    def test_a_missing_scope_is_not_retryable(self) -> None:
        """Also a 403, and waiting fixes nothing - it needs re-consenting."""
        recorder = Recorder(
            begin=httpx.Response(
                403,
                json={
                    "error": {
                        "message": "Request had insufficient authentication scopes.",
                        "errors": [{"reason": "insufficientPermissions"}],
                    }
                },
            )
        )
        with pytest.raises(ProviderError) as caught:
            _publisher(recorder).publish(_request())
        assert not isinstance(caught.value, ProviderUnavailableError)

    def test_a_server_error_is_retryable(self) -> None:
        recorder = Recorder(begin=httpx.Response(503, text="unavailable"))
        with pytest.raises(ProviderUnavailableError):
            _publisher(recorder).publish(_request())

    def test_a_failure_during_the_byte_transfer_is_reported(self) -> None:
        recorder = Recorder(send=httpx.Response(400, json={"error": {"message": "bad video"}}))
        with pytest.raises(ProviderError, match="refused"):
            _publisher(recorder).publish(_request())

    def test_no_credential_appears_in_a_transport_failure(self) -> None:
        def broken(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("failed to connect", request=request)

        publisher = _publisher(
            Recorder(), client=httpx.Client(transport=httpx.MockTransport(broken))
        )
        with pytest.raises(ProviderUnavailableError) as caught:
            publisher.publish(_request())

        message = f"{caught.value} {caught.value.to_dict()}"
        assert "client-secret" not in message
        assert "1//0grefresh" not in message


# =============================================================================
# The port
# =============================================================================


class TestThePort:
    def test_it_declares_the_official_api_rung(self) -> None:
        assert _publisher(Recorder()).capability() is PublishMode.OFFICIAL_API

    def test_assisted_mode_is_still_available(self) -> None:
        """Not a fallback - a second capability the port requires everyone keeps."""
        package = _publisher(Recorder()).prepare_assisted(_request())
        assert package.media_url
        assert package.instructions

    def test_it_satisfies_the_publisher_protocol(self) -> None:
        assert isinstance(_publisher(Recorder()), Publisher)


class TestWhatYouTubeDidWithIt:
    """The upload's answer, not the upload's request.

    An unaudited API client's videos are locked to private whatever the request
    said, unappealably - so a publisher that recorded its own configuration as
    the outcome would call the post LIVE and measure it for days before anybody
    found out. Which is what happened to the first post CROS ever made.
    """

    def _sent(self, privacy: str | None) -> Any:
        body: dict[str, Any] = {"id": "vid_123"}
        if privacy is not None:
            body["status"] = {"privacyStatus": privacy}
        return httpx.Response(200, json=body)

    def test_the_audience_comes_from_the_answer(self) -> None:
        recorder = Recorder(send=self._sent("public"))

        call = _publisher(recorder, privacy_status="public").publish(_request())

        assert call.result.visibility is PostVisibility.PUBLIC

    def test_a_platform_that_overrode_the_request_is_believed(self) -> None:
        recorder = Recorder(send=self._sent("private"))

        call = _publisher(recorder, privacy_status="public").publish(_request())

        assert call.result.visibility is PostVisibility.PRIVATE
        assert recorder.metadata["status"]["privacyStatus"] == "public"

    def test_both_the_request_and_the_answer_are_kept(self) -> None:
        """The disagreement is the fact worth keeping: one is what was asked
        for and the other is what happened to it."""
        recorder = Recorder(send=self._sent("private"))

        call = _publisher(recorder, privacy_status="public").publish(_request())

        assert call.raw["requested_privacy_status"] == "public"
        assert call.raw["privacy_status"] == "private"

    def test_an_answer_that_says_nothing_claims_nothing(self) -> None:
        """No status in the response is not a licence to fall back on the
        configured value, which is the assumption this whole thing replaces."""
        recorder = Recorder(send=self._sent(None))

        call = _publisher(recorder, privacy_status="public").publish(_request())

        assert call.result.visibility is None
        assert call.raw["requested_privacy_status"] == "public"
