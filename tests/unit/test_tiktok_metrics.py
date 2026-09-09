"""Reading TikTok's numbers, against a transport that never leaves the process.

Two things are being pinned here, and the second is the one that would have
cost a grant.

**The batch.** Twenty ids per request is TikTok's ceiling, and a sweep over
thirty live posts must be two calls rather than thirty. A post the query does
not return is skipped, never read as zero: it is deleted, private, or somebody
else's, and none of those is a measurement.

**The rotating refresh token.** TikTok issues a new refresh token on refresh and
says the new one must be used. A client that keeps the old one works once and
then fails hours later in a way that looks exactly like a revoked
authorisation - the same shape of silent credential loss that has already cost
this project a Drive token.
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import httpx
import pytest

from cros.core.domain.enums import EvidenceSource
from cros.core.errors import ProviderError, ProviderUnavailableError
from cros.core.ports.measurement import MetricsProvider
from cros.infrastructure.measurement.tiktok import (
    MAX_IDS_PER_QUERY,
    VIDEO_FIELDS,
    TikTokMetrics,
)
from cros.infrastructure.tiktok.oauth import TikTokOAuth

pytestmark = pytest.mark.unit

TOKEN_HOST = "open.tiktokapis.com"


def _video(video_id: str, views: int = 12_345) -> dict[str, Any]:
    return {
        "id": video_id,
        "view_count": views,
        "like_count": 420,
        "comment_count": 17,
        "share_count": 33,
    }


class Recorder:
    """Answers TikTok, and remembers exactly what it was asked."""

    def __init__(
        self,
        *queries: httpx.Response,
        refresh: httpx.Response | None = None,
        rotated: str | None = None,
    ) -> None:
        self._queries = list(queries)
        self._refresh = refresh
        self._rotated = rotated
        self.requests: list[httpx.Request] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path.endswith("/oauth/token/"):
            if self._refresh is not None:
                return self._refresh
            body: dict[str, Any] = {"access_token": "act.fresh", "expires_in": 86_400}
            if self._rotated:
                body["refresh_token"] = self._rotated
            return httpx.Response(200, json=body)
        if self._queries:
            return self._queries.pop(0)
        return httpx.Response(200, json={"data": {"videos": [_video("v1")]}})

    @property
    def queries(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path.endswith("/video/query/")]


def _metrics(recorder: Recorder, **kwargs: Any) -> TikTokMetrics:
    defaults: dict[str, Any] = {
        "client_key": "awx0000000000",
        "client_secret": "secret",
        "refresh_token": "rft.original",
        "client": httpx.Client(transport=httpx.MockTransport(recorder.handle)),
    }
    defaults.update(kwargs)
    return TikTokMetrics(**defaults)


class TestItSatisfiesThePort:
    def test_it_is_a_metrics_provider(self) -> None:
        assert isinstance(_metrics(Recorder()), MetricsProvider)

    def test_it_collects_automatically(self) -> None:
        assert _metrics(Recorder()).supports_automatic_collection()

    def test_the_platform_is_tiktok(self) -> None:
        assert _metrics(Recorder()).platform == "tiktok"


class TestOnePost:
    def test_the_counters_come_back(self) -> None:
        recorder = Recorder(httpx.Response(200, json={"data": {"videos": [_video("v1", 9_001)]}}))

        snapshot = _metrics(recorder).fetch(uuid4(), "v1").result

        assert snapshot.views == 9_001
        assert snapshot.likes == 420
        assert snapshot.comments == 17
        assert snapshot.shares == 33

    def test_the_fields_are_asked_for_by_name(self) -> None:
        recorder = Recorder()

        _metrics(recorder).fetch(uuid4(), "v1")

        asked = recorder.queries[0].url.params["fields"]
        assert set(asked.split(",")) == set(VIDEO_FIELDS)

    def test_the_ids_go_in_the_body_as_a_filter(self) -> None:
        import json

        recorder = Recorder()

        _metrics(recorder).fetch(uuid4(), "v1")

        body = json.loads(recorder.queries[0].content)
        assert body == {"filters": {"video_ids": ["v1"]}}

    def test_it_is_recorded_as_an_official_api_reading(self) -> None:
        assert (
            _metrics(Recorder()).fetch(uuid4(), "v1").result.evidence_source
            is EvidenceSource.OFFICIAL_API
        )

    def test_saves_are_absent_rather_than_zero(self) -> None:
        """This scope carries no save count, and 0 would invent a measurement."""
        assert _metrics(Recorder()).fetch(uuid4(), "v1").result.saves is None

    def test_credited_views_are_never_claimed_here(self) -> None:
        assert _metrics(Recorder()).fetch(uuid4(), "v1").result.credited_views is None

    def test_no_visibility_is_claimed(self) -> None:
        """That the endpoint reads public videos is an inference about the
        endpoint, not a field TikTok sent."""
        assert _metrics(Recorder()).fetch(uuid4(), "v1").result.visibility is None

    def test_a_deleted_post_is_an_error_rather_than_a_zero(self) -> None:
        recorder = Recorder(httpx.Response(200, json={"data": {"videos": []}}))

        with pytest.raises(ProviderError, match="no video for that id"):
            _metrics(recorder).fetch(uuid4(), "v1")

    def test_an_error_inside_a_200_is_still_an_error(self) -> None:
        """TikTok reports failure in the body as readily as in the status."""
        recorder = Recorder(
            httpx.Response(200, json={"error": {"code": "scope_not_authorized", "message": "no"}})
        )

        with pytest.raises(ProviderError, match="refused the query"):
            _metrics(recorder).fetch(uuid4(), "v1")


class TestASweepOverManyPosts:
    def test_twenty_posts_are_one_request(self) -> None:
        recorder = Recorder(
            httpx.Response(
                200, json={"data": {"videos": [_video(f"v{i}") for i in range(MAX_IDS_PER_QUERY)]}}
            )
        )
        posts = [(uuid4(), f"v{i}") for i in range(MAX_IDS_PER_QUERY)]

        call = _metrics(recorder).fetch_many(posts)

        assert len(recorder.queries) == 1
        assert len(call.result) == MAX_IDS_PER_QUERY

    def test_more_than_twenty_is_split(self) -> None:
        recorder = Recorder(
            httpx.Response(200, json={"data": {"videos": [_video(f"v{i}") for i in range(20)]}}),
            httpx.Response(200, json={"data": {"videos": [_video("v20")]}}),
        )
        posts = [(uuid4(), f"v{i}") for i in range(21)]

        call = _metrics(recorder).fetch_many(posts)

        assert len(recorder.queries) == 2
        assert len(call.result) == 21
        assert call.usage.units["calls"] == 2

    def test_a_post_tiktok_does_not_return_is_skipped_not_zeroed(self) -> None:
        recorder = Recorder(httpx.Response(200, json={"data": {"videos": [_video("v1")]}}))
        posts = [(uuid4(), "v1"), (uuid4(), "gone")]

        call = _metrics(recorder).fetch_many(posts)

        assert len(call.result) == 1

    def test_one_failing_batch_does_not_cost_the_others(self) -> None:
        recorder = Recorder(
            httpx.Response(500, json={}),
            httpx.Response(200, json={"data": {"videos": [_video("v20")]}}),
        )
        posts = [(uuid4(), f"v{i}") for i in range(21)]

        call = _metrics(recorder).fetch_many(posts)

        assert [s.views for s in call.result] == [12_345]

    def test_every_snapshot_in_one_sweep_shares_its_instant(self) -> None:
        recorder = Recorder(
            httpx.Response(200, json={"data": {"videos": [_video("v0"), _video("v1")]}})
        )

        call = _metrics(recorder).fetch_many([(uuid4(), "v0"), (uuid4(), "v1")])

        assert len({s.observed_at for s in call.result}) == 1


class TestTheRotatingRefreshToken:
    """The failure that kills a grant quietly.

    TikTok issues a new refresh token on refresh and says the new one must be
    used. Keeping the old one works once, then fails hours later looking
    exactly like a revoked authorisation.
    """

    def test_a_rotated_token_is_handed_to_whoever_can_save_it(self) -> None:
        saved: list[str] = []
        recorder = Recorder(rotated="rft.the-new-one")
        grant = TikTokOAuth(
            client_key="k",
            client_secret="s",
            refresh_token="rft.original",
            client=httpx.Client(transport=httpx.MockTransport(recorder.handle)),
            on_rotate=saved.append,
        )

        grant.token()

        assert saved == ["rft.the-new-one"]
        assert grant.refresh_token == "rft.the-new-one"

    def test_an_unchanged_token_is_not_reported_as_a_rotation(self) -> None:
        saved: list[str] = []
        recorder = Recorder(rotated="rft.original")
        grant = TikTokOAuth(
            client_key="k",
            client_secret="s",
            refresh_token="rft.original",
            client=httpx.Client(transport=httpx.MockTransport(recorder.handle)),
            on_rotate=saved.append,
        )

        grant.token()

        assert saved == []

    def test_a_failure_to_save_does_not_break_the_call_it_came_from(self) -> None:
        """The token in hand is valid and the work should proceed; the warning
        is the record that the next process start needs a new grant."""

        def explode(_token: str) -> None:
            raise RuntimeError("database is down")

        recorder = Recorder(rotated="rft.new")
        grant = TikTokOAuth(
            client_key="k",
            client_secret="s",
            refresh_token="rft.original",
            client=httpx.Client(transport=httpx.MockTransport(recorder.handle)),
            on_rotate=explode,
        )

        assert grant.token() == "act.fresh"

    def test_it_survives_with_nobody_to_save_it(self) -> None:
        """Warned rather than refused: the call in flight still works."""
        recorder = Recorder(rotated="rft.new")
        grant = TikTokOAuth(
            client_key="k",
            client_secret="s",
            refresh_token="rft.original",
            client=httpx.Client(transport=httpx.MockTransport(recorder.handle)),
        )

        assert grant.token() == "act.fresh"
        assert grant.refresh_token == "rft.new"

    def test_the_token_is_reused_until_it_is_nearly_stale(self) -> None:
        recorder = Recorder()
        metrics = _metrics(recorder)

        metrics.fetch(uuid4(), "v1")
        metrics.fetch(uuid4(), "v1")

        refreshes = [r for r in recorder.requests if r.url.path.endswith("/oauth/token/")]
        assert len(refreshes) == 1


class TestWhenTheGrantIsDead:
    def test_a_refused_refresh_says_how_to_fix_it(self) -> None:
        recorder = Recorder(refresh=httpx.Response(400, json={"error": "invalid_grant"}))

        with pytest.raises(ProviderError) as caught:
            _metrics(recorder).fetch(uuid4(), "v1")

        assert "re-issue" in str(caught.value.context["remediation"])

    def test_an_error_body_on_a_200_refresh_is_still_a_refusal(self) -> None:
        recorder = Recorder(
            refresh=httpx.Response(
                200, json={"error": "invalid_grant", "error_description": "expired"}
            )
        )

        with pytest.raises(ProviderError, match="refused the refresh token"):
            _metrics(recorder).fetch(uuid4(), "v1")

    def test_a_401_on_the_query_names_the_rotation_as_the_likely_cause(self) -> None:
        recorder = Recorder(httpx.Response(401, json={"error": {"message": "bad token"}}))

        with pytest.raises(ProviderError) as caught:
            _metrics(recorder).fetch(uuid4(), "v1")

        assert "rotates" in str(caught.value.context["remediation"])

    def test_rate_limiting_is_retryable(self) -> None:
        recorder = Recorder(httpx.Response(429, json={"error": {"message": "slow down"}}))

        with pytest.raises(ProviderUnavailableError, match="rate limiting"):
            _metrics(recorder).fetch(uuid4(), "v1")

    def test_a_transport_failure_is_unavailable(self) -> None:
        def broken(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("no route")

        metrics = TikTokMetrics(
            client_key="k",
            client_secret="s",
            refresh_token="r",
            client=httpx.Client(transport=httpx.MockTransport(broken)),
        )

        with pytest.raises(ProviderUnavailableError):
            metrics.fetch(uuid4(), "v1")
