"""The first automatic metrics source, against a transport that never leaves
the process.

What these hold down is not "does httpx work". It is the handful of places
where an automatic collector can quietly write a number that is not true:

* **a withheld counter is not zero.** YouTube omits ``likeCount`` when a
  channel hides likes. Reading that as 0 puts a measurement into the history
  where there was an absence of one, and every median built on it inherits the
  lie.
* **a missing video is not a quiet post.** A deleted or unshared video comes
  back as no item at all, and "0 views" would be a fact CROS invented.
* **one bad id must not cost the batch.** A sweep over forty posts loses one
  observation, not forty.
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

import httpx
import pytest

from cros.core.clock import FrozenClock
from cros.core.domain.enums import EvidenceSource
from cros.core.errors import ProviderError, ProviderUnavailableError
from cros.infrastructure.measurement.youtube import MAX_IDS_PER_CALL, YouTubeMetrics

pytestmark = pytest.mark.unit

NOW = datetime(2026, 8, 27, 9, 0, tzinfo=UTC)
POST = UUID("01a03eda-704b-7ece-9536-3fb5bc8be6f6")
VIDEO = "KWmoMpZbbkA"
SECRET = "client-secret-nobody-should-see"


class Recorder:
    """Answers the token exchange and then the statistics call."""

    def __init__(self, *responses: httpx.Response) -> None:
        self._queued = list(responses)
        self.requests: list[httpx.Request] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "ya29.test", "expires_in": 3600})
        return self._queued.pop(0) if self._queued else httpx.Response(200, json={"items": []})

    @property
    def statistics_calls(self) -> list[httpx.Request]:
        return [r for r in self.requests if "youtube/v3/videos" in str(r.url)]


def _item(video_id: str, **statistics: str) -> dict[str, object]:
    return {
        "id": video_id,
        "status": {"privacyStatus": "public"},
        "statistics": statistics,
    }


def _provider(recorder: Recorder) -> YouTubeMetrics:
    return YouTubeMetrics(
        client_id="1234.apps.googleusercontent.com",
        client_secret=SECRET,
        refresh_token="1//0grefresh",
        client=httpx.Client(transport=httpx.MockTransport(recorder.handle)),
        clock=FrozenClock(NOW),
    )


class TestReadingOnePost:
    def test_the_counters_are_what_youtube_reported(self) -> None:
        recorder = Recorder(
            httpx.Response(
                200,
                json={"items": [_item(VIDEO, viewCount="28", likeCount="4", commentCount="0")]},
            )
        )

        snapshot = _provider(recorder).fetch(POST, VIDEO).result

        assert (snapshot.views, snapshot.likes, snapshot.comments) == (28, 4, 0)
        assert snapshot.evidence_source is EvidenceSource.OFFICIAL_API
        assert snapshot.observed_at == NOW

    def test_a_withheld_counter_is_none_and_not_zero(self) -> None:
        """The distinction the whole ``metrics`` table is built on. A channel
        with likes hidden reports no ``likeCount`` at all, and zero would be a
        measurement of something nobody measured."""
        recorder = Recorder(httpx.Response(200, json={"items": [_item(VIDEO, viewCount="28")]}))

        snapshot = _provider(recorder).fetch(POST, VIDEO).result

        assert snapshot.views == 28
        assert snapshot.likes is None
        assert snapshot.comments is None

    def test_shares_and_saves_are_absent_because_youtube_has_neither(self) -> None:
        recorder = Recorder(httpx.Response(200, json={"items": [_item(VIDEO, viewCount="1")]}))

        snapshot = _provider(recorder).fetch(POST, VIDEO).result

        assert snapshot.shares is None
        assert snapshot.saves is None

    def test_credited_views_is_never_filled_by_a_publisher(self) -> None:
        """It lives on the *campaign* platform's dashboard (V7 correction #6).
        A publisher reporting it would be answering a question it was not
        asked."""
        recorder = Recorder(httpx.Response(200, json={"items": [_item(VIDEO, viewCount="9000")]}))

        assert _provider(recorder).fetch(POST, VIDEO).result.credited_views is None

    def test_a_video_youtube_does_not_return_is_an_error_not_a_zero(self) -> None:
        recorder = Recorder(httpx.Response(200, json={"items": []}))

        with pytest.raises(ProviderError) as raised:
            _provider(recorder).fetch(POST, VIDEO)

        assert "no video" in str(raised.value)


class TestReadingMany:
    def test_fifty_posts_cost_one_request(self) -> None:
        """The reason ``fetch_many`` exists: a sweep over a channel is one
        quota unit per fifty, not one per post."""
        ids = [f"vid{index:03d}" for index in range(MAX_IDS_PER_CALL)]
        recorder = Recorder(
            httpx.Response(200, json={"items": [_item(v, viewCount="1") for v in ids]})
        )

        posts = [(UUID(int=index), video) for index, video in enumerate(ids)]
        call = _provider(recorder).fetch_many(posts)

        assert len(call.result) == MAX_IDS_PER_CALL
        assert len(recorder.statistics_calls) == 1
        assert call.usage.units["quota_units"] == 1

    def test_more_than_fifty_is_split(self) -> None:
        ids = [f"vid{index:03d}" for index in range(MAX_IDS_PER_CALL + 5)]
        recorder = Recorder(
            httpx.Response(200, json={"items": [_item(v, viewCount="1") for v in ids[:50]]}),
            httpx.Response(200, json={"items": [_item(v, viewCount="1") for v in ids[50:]]}),
        )

        posts = [(UUID(int=index), video) for index, video in enumerate(ids)]
        call = _provider(recorder).fetch_many(posts)

        assert len(recorder.statistics_calls) == 2
        assert len(call.result) == len(ids)

    def test_one_missing_video_does_not_cost_the_others_their_observation(self) -> None:
        """A deleted post is one absence, not a failed sweep."""
        recorder = Recorder(httpx.Response(200, json={"items": [_item("kept", viewCount="12")]}))

        call = _provider(recorder).fetch_many([(UUID(int=1), "kept"), (UUID(int=2), "deleted")])

        assert [s.post_id for s in call.result] == [UUID(int=1)]


class TestWhenYouTubeRefuses:
    def test_a_quota_refusal_is_not_retryable(self) -> None:
        recorder = Recorder(httpx.Response(403, json={"error": {"message": "quota"}}))

        with pytest.raises(ProviderError) as raised:
            _provider(recorder).fetch(POST, VIDEO)

        assert not isinstance(raised.value, ProviderUnavailableError)

    @pytest.mark.parametrize("status", [429, 500, 503])
    def test_rate_limiting_and_outages_are_retryable(self, status: int) -> None:
        """Retryable, so the sweep leaves the post due and tries again rather
        than recording nothing and forgetting."""
        recorder = Recorder(httpx.Response(status, json={}))

        with pytest.raises(ProviderUnavailableError):
            _provider(recorder).fetch(POST, VIDEO)

    def test_no_secret_reaches_the_error(self) -> None:
        recorder = Recorder(httpx.Response(400, text=f"bad client {SECRET}"))

        with pytest.raises(ProviderError) as raised:
            _provider(recorder).fetch(POST, VIDEO)

        assert SECRET not in str(raised.value)
