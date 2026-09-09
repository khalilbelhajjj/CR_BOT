"""Reading what a Reel did, against a transport that never leaves the process.

The half that makes publishing to Instagram worth anything: without it every
post is reconciled by hand, which is the state M7 shipped in.

One rule dominates and it is the same one the YouTube collector has: **a metric
the account is not entitled to is absent, never zero.** An account below the
follower threshold for insights is not an account whose Reels were watched zero
times, and writing 0 there corrupts every trend built on top of it.
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import httpx
import pytest

from cros.core.domain.enums import EvidenceSource
from cros.core.errors import ProviderError, ProviderUnavailableError
from cros.core.ports.measurement import MetricsProvider
from cros.infrastructure.measurement.instagram import REEL_METRICS, InstagramMetrics

pytestmark = pytest.mark.unit

MEDIA_ID = "17900000000000000"


def _entry(name: str, value: int) -> dict[str, Any]:
    return {"name": name, "total_value": {"value": value}}


def _series(name: str, value: int) -> dict[str, Any]:
    """The other shape Instagram reports a metric in."""
    return {"name": name, "values": [{"value": value - 1}, {"value": value}]}


class Recorder:
    def __init__(self, *responses: httpx.Response) -> None:
        self._responses = list(responses)
        self.requests: list[httpx.Request] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self._responses:
            return self._responses.pop(0)
        return httpx.Response(200, json={"data": [_entry("views", 12_345)]})


def _metrics(recorder: Recorder) -> InstagramMetrics:
    return InstagramMetrics(
        access_token="IGQVJ-token",
        client=httpx.Client(transport=httpx.MockTransport(recorder.handle)),
    )


class TestItSatisfiesThePort:
    def test_it_is_a_metrics_provider(self) -> None:
        assert isinstance(_metrics(Recorder()), MetricsProvider)

    def test_it_collects_automatically(self) -> None:
        assert _metrics(Recorder()).supports_automatic_collection()

    def test_it_refuses_to_exist_without_a_token(self) -> None:
        with pytest.raises(ValueError, match="access token"):
            InstagramMetrics(access_token="")


class TestOneReel:
    def test_the_counters_come_back(self) -> None:
        recorder = Recorder(
            httpx.Response(
                200,
                json={
                    "data": [
                        _entry("views", 12_345),
                        _entry("likes", 420),
                        _entry("comments", 17),
                        _entry("shares", 33),
                        _entry("saved", 88),
                    ]
                },
            )
        )

        snapshot = _metrics(recorder).fetch(uuid4(), MEDIA_ID).result

        assert snapshot.views == 12_345
        assert snapshot.likes == 420
        assert snapshot.comments == 17
        assert snapshot.shares == 33
        assert snapshot.saves == 88

    def test_the_metrics_are_asked_for_by_name(self) -> None:
        """Rather than taking whatever the endpoint volunteers, so a name
        Instagram retires shows up as a missing counter here."""
        recorder = Recorder()

        _metrics(recorder).fetch(uuid4(), MEDIA_ID)

        asked = recorder.requests[0].url.params["metric"]
        assert set(asked.split(",")) == set(REEL_METRICS)

    def test_a_metric_the_account_cannot_have_is_absent_not_zero(self) -> None:
        """An account below the insights threshold is not one whose Reels were
        watched zero times."""
        recorder = Recorder(httpx.Response(200, json={"data": [_entry("views", 900)]}))

        snapshot = _metrics(recorder).fetch(uuid4(), MEDIA_ID).result

        assert snapshot.views == 900
        assert snapshot.likes is None
        assert snapshot.saves is None

    def test_a_time_series_metric_is_read_from_its_latest_point(self) -> None:
        """Instagram has changed which shape it returns before."""
        recorder = Recorder(httpx.Response(200, json={"data": [_series("views", 500)]}))

        assert _metrics(recorder).fetch(uuid4(), MEDIA_ID).result.views == 500

    def test_it_is_recorded_as_an_official_api_reading(self) -> None:
        snapshot = _metrics(Recorder()).fetch(uuid4(), MEDIA_ID).result

        assert snapshot.evidence_source is EvidenceSource.OFFICIAL_API

    def test_credited_views_are_never_claimed_here(self) -> None:
        """They live on the campaign platform's dashboard, never the
        publisher's (V7 correction #6)."""
        assert _metrics(Recorder()).fetch(uuid4(), MEDIA_ID).result.credited_views is None

    def test_no_visibility_is_claimed(self) -> None:
        """A Reel is as visible as its account, which this call does not ask
        about. Saying nothing is the only honest answer."""
        assert _metrics(Recorder()).fetch(uuid4(), MEDIA_ID).result.visibility is None

    def test_a_deleted_reel_is_an_error_rather_than_a_zero(self) -> None:
        recorder = Recorder(httpx.Response(200, json={}))

        with pytest.raises(ProviderError, match="no insights"):
            _metrics(recorder).fetch(uuid4(), MEDIA_ID)

    def test_an_expired_token_is_named_as_one(self) -> None:
        recorder = Recorder(
            httpx.Response(401, json={"error": {"message": "expired", "code": 190}})
        )

        with pytest.raises(ProviderError, match="rejected the access token"):
            _metrics(recorder).fetch(uuid4(), MEDIA_ID)


class TestASweepOverManyPosts:
    def test_every_post_is_measured(self) -> None:
        recorder = Recorder()
        posts = [(uuid4(), "1"), (uuid4(), "2"), (uuid4(), "3")]

        call = _metrics(recorder).fetch_many(posts)

        assert len(call.result) == 3
        assert call.usage.units["calls"] == 3

    def test_one_failing_post_does_not_cost_the_others_their_reading(self) -> None:
        """A deleted Reel must not take the sweep down with it."""
        recorder = Recorder(
            httpx.Response(200, json={"data": [_entry("views", 10)]}),
            httpx.Response(400, json={"error": {"message": "gone", "code": 100}}),
            httpx.Response(200, json={"data": [_entry("views", 30)]}),
        )
        posts = [(uuid4(), "1"), (uuid4(), "2"), (uuid4(), "3")]

        call = _metrics(recorder).fetch_many(posts)

        assert [s.views for s in call.result] == [10, 30]

    def test_every_snapshot_in_one_sweep_shares_its_instant(self) -> None:
        """Two readings taken a second apart would disagree about when the
        sweep happened, which is the thing a trend is built on."""
        call = _metrics(Recorder()).fetch_many([(uuid4(), "1"), (uuid4(), "2")])

        assert len({s.observed_at for s in call.result}) == 1

    def test_a_transport_failure_on_every_post_is_not_a_silent_empty_sweep(self) -> None:
        def broken(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("no route")

        metrics = InstagramMetrics(
            access_token="t",
            client=httpx.Client(transport=httpx.MockTransport(broken)),
        )

        call = metrics.fetch_many([(uuid4(), "1")])

        # Skipped and logged rather than raised - the sweep's contract - but
        # the count of calls attempted still says what happened.
        assert call.result == []
        assert call.usage.units["calls"] == 1

    def test_a_single_fetch_still_raises_where_a_sweep_skips(self) -> None:
        """The two have different callers and different right answers."""

        def broken(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("no route")

        metrics = InstagramMetrics(
            access_token="t",
            client=httpx.Client(transport=httpx.MockTransport(broken)),
        )

        with pytest.raises(ProviderUnavailableError):
            metrics.fetch(uuid4(), MEDIA_ID)
