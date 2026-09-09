"""Reading what a Reel actually did, from the account that owns it.

The other half of Instagram being the first platform CROS can publish to that
pays. Publishing without measuring would leave every post reconciled by hand,
which is the state M7 shipped in and the one the operator asked to leave.

**Insights, not the media object.** A Reel's counters live on
``/{media-id}/insights`` behind named metrics, and the set of names is
Instagram's rather than anyone's guess - ``views`` for plays, ``likes``,
``comments``, ``shares``, ``saved``. They are requested by name and read back by
name, and a metric the account is not entitled to is **absent, never zero**: an
account under the follower threshold for insights is not an account whose Reels
were watched zero times, and writing 0 there would corrupt every trend built on
it.

**One request per post, and that is the honest cost.** YouTube's collector
batches fifty ids into one call; Instagram's insights endpoint is per-media, so
``fetch_many`` is a loop and says so rather than pretending to a batch API that
does not exist. A post that fails is skipped and logged, never allowed to cost
the others their observation.
"""

from __future__ import annotations

import time
from collections.abc import Sequence
from datetime import datetime
from typing import Any, Final
from uuid import UUID

import httpx

from cros.core.clock import Clock, SystemClock
from cros.core.domain.enums import CostCategory, EvidenceSource
from cros.core.errors import ProviderError, ProviderUnavailableError
from cros.core.logging import get_logger
from cros.core.ports.measurement import MetricSnapshot
from cros.core.ports.usage import Money, ProviderCall, Usage
from cros.infrastructure.publishing.instagram import (
    DEFAULT_API_BASE,
    DEFAULT_API_VERSION,
    PLATFORM,
)

logger = get_logger(__name__)

DEFAULT_TIMEOUT: Final[float] = 30.0

#: The metrics asked for on a Reel, by Instagram's own names. Requested
#: explicitly rather than taking whatever the endpoint volunteers, so that a
#: name Instagram retires shows up as a missing counter here instead of as a
#: silently narrower reading nobody notices.
REEL_METRICS: Final[tuple[str, ...]] = ("views", "likes", "comments", "shares", "saved")


class InstagramMetrics:
    """Implements :class:`~cros.core.ports.measurement.MetricsProvider`."""

    def __init__(
        self,
        *,
        access_token: str,
        api_base: str = DEFAULT_API_BASE,
        api_version: str = DEFAULT_API_VERSION,
        timeout: float = DEFAULT_TIMEOUT,
        client: httpx.Client | None = None,
        clock: Clock | None = None,
    ) -> None:
        if not access_token:
            raise ValueError("InstagramMetrics needs an access token")
        self._token = access_token
        self._root = f"{api_base.rstrip('/')}/{api_version.strip('/')}"
        self._client = client or httpx.Client(timeout=timeout)
        self._clock = clock or SystemClock()

    @property
    def platform(self) -> str:
        return PLATFORM

    def supports_automatic_collection(self) -> bool:
        return True

    def fetch(self, post_id: UUID, external_post_id: str) -> ProviderCall[MetricSnapshot]:
        """One Reel's counters, as Instagram reports them now."""
        started = time.monotonic()
        values = self._insights(external_post_id)
        latency_ms = int((time.monotonic() - started) * 1000)

        return ProviderCall(
            result=self._snapshot(post_id, values, observed_at=self._clock.now()),
            usage=self._usage(latency_ms, calls=1),
        )

    def fetch_many(self, posts: Sequence[tuple[UUID, str]]) -> ProviderCall[list[MetricSnapshot]]:
        """Counters for several posts - one request each, because that is the API.

        No batching is available on the insights endpoint, so this is a loop
        rather than a trick. It exists so the sweep has one call site and so a
        single failing post is skipped rather than taking the sweep down with
        it: a deleted Reel must not cost the other nine their observation.
        """
        started = time.monotonic()
        observed_at = self._clock.now()
        snapshots: list[MetricSnapshot] = []
        calls = 0

        for post_id, external_post_id in posts:
            calls += 1
            try:
                values = self._insights(external_post_id)
            except (ProviderError, ProviderUnavailableError) as exc:
                logger.warning(
                    "instagram.metrics_skipped",
                    post_id=str(post_id),
                    external_post_id=external_post_id,
                    error=str(exc),
                    consequence="this post keeps its last reading and is measured by hand",
                )
                continue
            snapshots.append(self._snapshot(post_id, values, observed_at=observed_at))

        latency_ms = int((time.monotonic() - started) * 1000)
        return ProviderCall(result=snapshots, usage=self._usage(latency_ms, calls=calls))

    # --- The read -----------------------------------------------------------

    def _insights(self, media_id: str) -> dict[str, int]:
        """The named metrics Instagram will report for this media.

        A metric the account cannot have is left out of the answer, and left
        out of the returned mapping. The caller turns that into ``None``.
        """
        body = self._get(f"{self._root}/{media_id}/insights", {"metric": ",".join(REEL_METRICS)})
        data = body.get("data")
        if not isinstance(data, list):
            raise ProviderError(
                "Instagram returned no insights for that media",
                platform=PLATFORM,
                external_post_id=media_id,
                remediation=(
                    "check the Reel is still up and still on the linked account; a "
                    "deleted post is a removal, not a measurement"
                ),
            )

        values: dict[str, int] = {}
        for entry in data:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name") or "")
            count = _first_value(entry)
            if name and count is not None:
                values[name] = count
        return values

    def _snapshot(
        self, post_id: UUID, values: dict[str, int], *, observed_at: datetime
    ) -> MetricSnapshot:
        return MetricSnapshot(
            post_id=post_id,
            observed_at=observed_at,
            evidence_source=EvidenceSource.OFFICIAL_API,
            views=values.get("views"),
            likes=values.get("likes"),
            comments=values.get("comments"),
            shares=values.get("shares"),
            saves=values.get("saved"),
            # The campaign platform's dashboard owns this, never the publisher
            # (V7 correction #6). Absent on purpose.
            credited_views=None,
            # Instagram reports no per-post audience: a Reel is as visible as
            # its account, which this call does not ask about. Saying nothing
            # is the only honest answer.
            visibility=None,
            raw={"metrics": {name: str(count) for name, count in values.items()}},
        )

    def _usage(self, latency_ms: int, calls: int) -> Usage:
        return Usage(
            provider=PLATFORM,
            category=CostCategory.EXTERNAL_API,
            # Free in money; the ceiling is Meta's per-app call budget, so the
            # calls themselves are what gets counted.
            cost=Money.zero(),
            units={"calls": calls},
            latency_ms=latency_ms,
        )

    def _get(self, url: str, params: dict[str, str]) -> dict[str, Any]:
        try:
            response = self._client.get(url, params={**params, "access_token": self._token})
        except httpx.HTTPError as exc:
            raise ProviderUnavailableError(
                "Instagram request failed",
                platform=PLATFORM,
                error_type=type(exc).__name__,
            ) from None

        if response.status_code >= 400:
            from cros.infrastructure.publishing.instagram import _refusal

            raise _refusal(response)
        body = response.json()
        return body if isinstance(body, dict) else {}

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> InstagramMetrics:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


def _first_value(entry: dict[str, Any]) -> int | None:
    """The number out of an insights entry, whichever shape it arrived in.

    Instagram reports a metric either as a ``total_value`` object or as a list
    of time-series ``values``. Both are read, because which one an endpoint
    returns has changed before and a collector that understood only one would
    report a metric as absent on the day it changed again.
    """
    total = entry.get("total_value")
    if isinstance(total, dict) and total.get("value") is not None:
        return _count(total.get("value"))

    series = entry.get("values")
    if isinstance(series, list) and series:
        last = series[-1]
        if isinstance(last, dict):
            return _count(last.get("value"))
    return None


def _count(value: object) -> int | None:
    """A counter Instagram reported, or ``None`` when it withheld one."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = int(str(value))
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


__all__ = ["REEL_METRICS", "InstagramMetrics"]
