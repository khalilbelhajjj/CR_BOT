"""Publishing a Reel, against a transport that never leaves the process.

The first platform CROS can publish to that pays, so these tests are about the
four things that are easy to get wrong and silent when you do:

* **the three-call dance.** Container, poll, publish. A crash between the first
  two leaves a video Meta already holds, and its id is the only handle on it.
* **the unreachable object store.** Meta downloads the file itself. A presigned
  URL pointing at localhost is a URL only this machine resolves, and Meta's
  answer to that describes the *media*, which sends the operator to look at the
  video instead of at the network.
* **an expired token.** Sixty days, then every call fails identically - which
  reads as a broken publisher rather than as a token.
* **what is not claimed.** Instagram reports no per-post visibility, so
  asserting one would be CROS inventing a fact it never checked.

The M4/M6 lesson stands and is not repealed by any of this: an adapter over an
external system is not verified by its unit tests. These pin the shape of the
calls and the reading of the replies; the first real publication finds the rest.
"""

from __future__ import annotations

import io
from typing import Any
from urllib.parse import parse_qs
from uuid import uuid4

import httpx
import pytest

from cros.core.domain.enums import PublishMode
from cros.core.errors import ProviderError, ProviderUnavailableError
from cros.core.ports.publisher import Publisher, PublishRequest
from cros.infrastructure.fakes.storage import InMemoryStorage
from cros.infrastructure.publishing.instagram import InstagramPublisher

pytestmark = pytest.mark.unit

MEDIA_KEY = "clips/abc.mp4"
MEDIA = b"\x00\x01video-bytes" * 64
PUBLIC_URL = "https://clips.example.test/abc.mp4?sig=x"
CONTAINER = "1789"
MEDIA_ID = "1790"


class _Storage(InMemoryStorage):
    """Storage whose presigned URL the test chooses."""

    def __init__(self, url: str = PUBLIC_URL) -> None:
        super().__init__()
        self._url = url
        self.put(MEDIA_KEY, io.BytesIO(MEDIA), content_type="video/mp4")

    def presigned_url(self, key: str, *, ttl_seconds: int | None = None) -> str:
        return self._url


class Recorder:
    """Answers Instagram, and remembers exactly what it was asked."""

    def __init__(
        self,
        *,
        statuses: list[str] | None = None,
        container: httpx.Response | None = None,
        publish: httpx.Response | None = None,
    ) -> None:
        #: One entry consumed per status poll, so a test can make Meta take
        #: its time without the test taking any.
        self._statuses = statuses or ["FINISHED"]
        self._container = container
        self._publish = publish
        self.requests: list[httpx.Request] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path

        if request.method == "POST" and path.endswith("/media_publish"):
            return self._publish or httpx.Response(200, json={"id": MEDIA_ID})
        if request.method == "POST" and path.endswith("/media"):
            return self._container or httpx.Response(200, json={"id": CONTAINER})
        if path.endswith(f"/{MEDIA_ID}"):
            return httpx.Response(200, json={"permalink": "https://www.instagram.com/reel/xyz/"})
        if path.endswith(f"/{CONTAINER}"):
            status = self._statuses.pop(0) if self._statuses else "IN_PROGRESS"
            return httpx.Response(200, json={"status_code": status, "status": status})
        return httpx.Response(200, json={})

    @property
    def container_body(self) -> dict[str, str]:
        post = next(
            r for r in self.requests if r.method == "POST" and r.url.path.endswith("/media")
        )
        return {k: v[0] for k, v in parse_qs(post.content.decode()).items()}

    @property
    def polls(self) -> list[httpx.Request]:
        return [
            r for r in self.requests if r.method == "GET" and r.url.path.endswith(f"/{CONTAINER}")
        ]

    @property
    def published(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path.endswith("/media_publish")]


def _publisher(recorder: Recorder, **kwargs: Any) -> InstagramPublisher:
    slept: list[float] = []
    defaults: dict[str, Any] = {
        "storage": _Storage(),
        "access_token": "IGQVJ-a-long-lived-token",
        "user_id": "17841400000000000",
        "client": httpx.Client(transport=httpx.MockTransport(recorder.handle)),
        "sleep": slept.append,
    }
    defaults.update(kwargs)
    publisher = InstagramPublisher(**defaults)
    publisher.slept = slept  # type: ignore[attr-defined]
    return publisher


def _request(**kwargs: Any) -> PublishRequest:
    defaults: dict[str, Any] = {
        "clip_id": uuid4(),
        "account_id": uuid4(),
        "platform": "instagram",
        "media_key": MEDIA_KEY,
        "caption": "Three minutes that changed how I budget",
        "hashtags": ("#ad", "#finance"),
        "idempotency_key": "key-1",
    }
    defaults.update(kwargs)
    return PublishRequest(**defaults)


class TestItSatisfiesThePort:
    def test_it_is_a_publisher(self) -> None:
        assert isinstance(_publisher(Recorder()), Publisher)

    def test_it_declares_the_official_api(self) -> None:
        """A claim about this process, not about Instagram: the object only
        exists because a token was configured."""
        assert _publisher(Recorder()).capability() is PublishMode.OFFICIAL_API

    def test_assisted_mode_is_still_available(self) -> None:
        """A capability the port requires of every publisher, not a fallback
        this one has outgrown."""
        package = _publisher(Recorder()).prepare_assisted(_request())

        assert package.caption

    def test_it_refuses_to_exist_without_a_token(self) -> None:
        with pytest.raises(ValueError, match="access token"):
            InstagramPublisher(storage=_Storage(), access_token="", user_id="1")

    def test_it_refuses_to_exist_without_the_account_it_posts_as(self) -> None:
        """A token can open more than one account, and CROS must never guess
        which one it published to."""
        with pytest.raises(ValueError, match="user id"):
            InstagramPublisher(storage=_Storage(), access_token="t", user_id="")


class TestTheThreeCalls:
    def test_a_reel_is_created_polled_and_published(self) -> None:
        recorder = Recorder()

        call = _publisher(recorder).publish(_request())

        assert recorder.container_body["media_type"] == "REELS"
        assert recorder.polls
        assert len(recorder.published) == 1
        assert call.result.external_post_id == MEDIA_ID
        assert call.result.published

    def test_meta_is_given_a_url_rather_than_bytes(self) -> None:
        """The API cURLs the file. There is no byte upload on this path."""
        recorder = Recorder()

        _publisher(recorder).publish(_request())

        assert recorder.container_body["video_url"] == PUBLIC_URL

    def test_the_caption_carries_the_hashtags_the_brief_required(self) -> None:
        """A missing #ad is an undisclosed advertisement, not a lost decoration."""
        recorder = Recorder()

        _publisher(recorder).publish(_request())

        assert "#ad" in recorder.container_body["caption"]
        assert "#finance" in recorder.container_body["caption"]

    def test_it_waits_while_meta_transcodes(self) -> None:
        recorder = Recorder(statuses=["IN_PROGRESS", "IN_PROGRESS", "FINISHED"])
        publisher = _publisher(recorder)

        publisher.publish(_request())

        assert len(recorder.polls) == 3
        assert publisher.slept == [60.0, 60.0]  # type: ignore[attr-defined]

    def test_the_permalink_is_asked_for_never_assembled(self) -> None:
        """The shortcode in an Instagram URL is not the media id, so a guessed
        link 404s on the operator's card."""
        recorder = Recorder()

        call = _publisher(recorder).publish(_request())

        assert call.result.url == "https://www.instagram.com/reel/xyz/"

    def test_the_container_id_is_kept_on_the_result(self) -> None:
        """The only handle on a video Meta already holds."""
        call = _publisher(Recorder()).publish(_request())

        assert call.raw["container_id"] == CONTAINER

    def test_a_container_meta_already_published_is_not_published_twice(self) -> None:
        """What a retry finds. Recognised as success, not as an unknown state."""
        recorder = Recorder(statuses=["PUBLISHED"])

        call = _publisher(recorder).publish(_request())

        assert recorder.published == []
        assert call.result.external_post_id == CONTAINER

    def test_no_visibility_is_asserted(self) -> None:
        """Instagram has no per-post privacy. Claiming PUBLIC would be CROS
        stating something it never checked."""
        assert _publisher(Recorder()).publish(_request()).result.visibility is None

    def test_the_post_is_counted_against_the_daily_ceiling(self) -> None:
        call = _publisher(Recorder()).publish(_request())

        assert call.usage.units["posts"] == 1
        assert call.usage.cost.amount == 0


class TestTheObjectStoreMetaCannotReach:
    """The trap that bites before anything else does.

    Meta's own answer to an unreachable host is a container in ERROR describing
    the media, which sends the operator to look at the video.
    """

    @pytest.mark.parametrize(
        "url",
        [
            "http://localhost:9000/clips/abc.mp4",
            "http://127.0.0.1:9000/clips/abc.mp4",
            "http://minio:9000/clips/abc.mp4",
            "http://192.168.1.40:9000/clips/abc.mp4",
            "http://10.0.0.5:9000/clips/abc.mp4",
        ],
    )
    def test_a_private_host_is_refused_before_the_call(self, url: str) -> None:
        recorder = Recorder()

        with pytest.raises(ProviderError, match="not a host it can reach"):
            _publisher(recorder, storage=_Storage(url)).publish(_request())

        assert recorder.requests == []

    def test_the_refusal_says_what_to_change(self) -> None:
        with pytest.raises(ProviderError) as caught:
            _publisher(Recorder(), storage=_Storage("http://localhost:9000/a.mp4")).publish(
                _request()
            )

        assert "CROS_S3_PUBLIC_ENDPOINT" in str(caught.value.context["remediation"])

    def test_a_reachable_host_is_allowed_through(self) -> None:
        call = _publisher(Recorder()).publish(_request())

        assert call.result.published


class TestWhenItGoesWrong:
    def test_a_container_meta_could_not_process_is_an_error_with_its_reason(self) -> None:
        recorder = Recorder(statuses=["ERROR"])

        with pytest.raises(ProviderError, match="could not process"):
            _publisher(recorder).publish(_request())

        assert recorder.published == []

    def test_an_expired_container_is_not_published(self) -> None:
        recorder = Recorder(statuses=["EXPIRED"])

        with pytest.raises(ProviderError):
            _publisher(recorder).publish(_request())

    def test_still_processing_reports_the_container_rather_than_losing_it(self) -> None:
        """Giving up is not the same as failing: the upload is not lost, and
        the container is valid for 24 hours."""
        recorder = Recorder(statuses=["IN_PROGRESS"] * 5)

        with pytest.raises(ProviderUnavailableError) as caught:
            _publisher(recorder).publish(_request())

        assert caught.value.context["container_id"] == CONTAINER
        assert "24 hours" in str(caught.value.context["remediation"])

    def test_an_expired_token_is_named_as_one(self) -> None:
        """Sixty days, then every call fails identically - which reads as a
        broken publisher and sends the operator to the wrong place."""
        recorder = Recorder(
            container=httpx.Response(
                401, json={"error": {"message": "Session has expired", "code": 190}}
            )
        )

        with pytest.raises(ProviderError, match="rejected the access token"):
            _publisher(recorder).publish(_request())

    def test_the_token_refusal_says_how_to_fix_it(self) -> None:
        recorder = Recorder(
            container=httpx.Response(400, json={"error": {"message": "bad token", "code": 190}})
        )

        with pytest.raises(ProviderError) as caught:
            _publisher(recorder).publish(_request())

        assert "CROS_INSTAGRAM_ACCESS_TOKEN" in str(caught.value.context["remediation"])

    def test_rate_limiting_is_retryable_rather_than_fatal(self) -> None:
        recorder = Recorder(
            container=httpx.Response(429, json={"error": {"message": "too many", "code": 4}})
        )

        with pytest.raises(ProviderUnavailableError, match="rate limiting"):
            _publisher(recorder).publish(_request())

    def test_a_server_fault_is_retryable(self) -> None:
        recorder = Recorder(container=httpx.Response(503, json={}))

        with pytest.raises(ProviderUnavailableError):
            _publisher(recorder).publish(_request())

    def test_a_container_call_that_returns_no_id_is_refused(self) -> None:
        recorder = Recorder(container=httpx.Response(200, json={}))

        with pytest.raises(ProviderError, match="no id"):
            _publisher(recorder).publish(_request())

    def test_a_transport_failure_is_unavailable_not_an_error(self) -> None:
        def broken(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("no route to host")

        publisher = InstagramPublisher(
            storage=_Storage(),
            access_token="t",
            user_id="1",
            client=httpx.Client(transport=httpx.MockTransport(broken)),
        )

        with pytest.raises(ProviderUnavailableError):
            publisher.publish(_request())
