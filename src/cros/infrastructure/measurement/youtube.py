"""Reading a YouTube post's real numbers (SPEC 27).

The first automatic metrics source CROS has. Everything before this was
:class:`~cros.infrastructure.measurement.manual.ManualMetricsProvider`, which
refuses and tells the operator to read the numbers off the screen - honest, and
the reason the ``metrics`` table held one row after three publications.

**Why this one can be automatic when the others cannot.** YouTube publishes
video statistics through the Data API on the same grant CROS already holds to
upload, and it does so for the channel's own videos without any extra scope.
TikTok and Instagram expose nothing equivalent to an ordinary account, which is
why they stay manual - a statement about what is available, not about effort.

**Statistics are not analytics.** ``videos.list`` returns lifetime counters:
views, likes, comments. It says nothing about who watched, from where, or for
how long - that is the Analytics API, a different product with a different
grant, and it is what the campaign submission forms ask for. This provider is
deliberately the smaller thing.

**A counter YouTube withholds is ``None``, never zero.** ``likeCount`` is
absent when the channel hides likes and ``commentCount`` is absent when
comments are off. Recording those as ``0`` would put a measurement in the
history where there was an absence of one, and every trend built on top would
inherit it.
"""

from __future__ import annotations

import time
from collections.abc import Sequence
from datetime import datetime
from typing import Any, Final
from uuid import UUID

import httpx

from cros.core.clock import Clock, SystemClock
from cros.core.domain.enums import CostCategory, EvidenceSource, PostVisibility
from cros.core.errors import ProviderError, ProviderUnavailableError
from cros.core.logging import get_logger
from cros.core.ports.measurement import MetricSnapshot
from cros.core.ports.usage import Money, ProviderCall, Usage
from cros.infrastructure.google.oauth import GoogleOAuth

logger = get_logger(__name__)

PLATFORM: Final[str] = "youtube"
API_URL: Final[str] = "https://www.googleapis.com/youtube/v3/videos"

#: What one request may ask about. YouTube's own cap, and the reason this
#: provider has a batch method at all: a channel with forty live posts is one
#: quota unit, not forty.
MAX_IDS_PER_CALL: Final[int] = 50

DEFAULT_TIMEOUT: Final[float] = 30.0

#: YouTube's word for an audience, mapped to CROS's. The mapping lives here
#: rather than in the domain because "unlisted" is YouTube's vocabulary, and
#: the next platform's will be different.
_VISIBILITY: Final[dict[str, PostVisibility]] = {
    "public": PostVisibility.PUBLIC,
    "unlisted": PostVisibility.UNLISTED,
    "private": PostVisibility.PRIVATE,
}


class YouTubeMetrics:
    """Implements :class:`~cros.core.ports.measurement.MetricsProvider`."""

    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str,
        refresh_token: str,
        timeout: float = DEFAULT_TIMEOUT,
        client: httpx.Client | None = None,
        clock: Clock | None = None,
    ) -> None:
        self._client = client or httpx.Client(timeout=timeout)
        self._clock = clock or SystemClock()
        self._grant = GoogleOAuth(
            client_id=client_id,
            client_secret=client_secret,
            refresh_token=refresh_token,
            client=self._client,
            clock=self._clock,
            grant_name="YouTube",
            remediation=(
                "re-issue the grant and set CROS_YOUTUBE_REFRESH_TOKEN; the same "
                "grant that uploads is the one that reads statistics"
            ),
        )

    @property
    def platform(self) -> str:
        return PLATFORM

    def supports_automatic_collection(self) -> bool:
        return True

    def fetch(self, post_id: UUID, external_post_id: str) -> ProviderCall[MetricSnapshot]:
        """One post's counters, as YouTube reports them now."""
        started = time.monotonic()
        found = self._statistics((external_post_id,))
        latency_ms = int((time.monotonic() - started) * 1000)

        entry = found.get(external_post_id)
        if entry is None:
            # Not a transport failure and not a zero: the video is gone,
            # private to somebody else, or the id is wrong. A caller that
            # treated this as "0 views" would write a fact that is not one.
            raise ProviderError(
                "YouTube returned no video for that id",
                platform=PLATFORM,
                external_post_id=external_post_id,
                remediation=(
                    "check the post is still up and still owned by the linked "
                    "channel; a deleted video is a removal, not a measurement"
                ),
            )

        return ProviderCall(
            result=self._snapshot(post_id, entry, observed_at=self._clock.now()),
            usage=self._usage(latency_ms, calls=1),
        )

    def fetch_many(self, posts: Sequence[tuple[UUID, str]]) -> ProviderCall[list[MetricSnapshot]]:
        """Counters for several posts, in as few requests as YouTube allows.

        The reason this exists beside :meth:`fetch`: a scheduled sweep over
        every live post is one request per fifty, and doing it one at a time
        would spend fifty times the quota to learn the same thing.

        A post YouTube does not return is **skipped, not failed**. One deleted
        video must not cost the other forty-nine their observation, and the
        absence is logged where somebody can act on it.
        """
        started = time.monotonic()
        wanted = {external: post_id for post_id, external in posts}
        found: dict[str, dict[str, Any]] = {}
        calls = 0
        ids = list(wanted)
        for index in range(0, len(ids), MAX_IDS_PER_CALL):
            found.update(self._statistics(tuple(ids[index : index + MAX_IDS_PER_CALL])))
            calls += 1
        latency_ms = int((time.monotonic() - started) * 1000)

        observed_at = self._clock.now()
        snapshots = [
            self._snapshot(wanted[external], entry, observed_at=observed_at)
            for external, entry in found.items()
        ]
        missing = sorted(set(wanted) - set(found))
        if missing:
            logger.warning(
                "youtube_metrics.not_returned",
                count=len(missing),
                external_post_ids=missing[:10],
                consequence="no observation recorded for these; they may be deleted",
            )
        return ProviderCall(result=snapshots, usage=self._usage(latency_ms, calls))

    # --- Internals ----------------------------------------------------------

    def _statistics(self, video_ids: tuple[str, ...]) -> dict[str, dict[str, Any]]:
        if not video_ids:
            return {}
        try:
            response = self._client.get(
                API_URL,
                params={"part": "statistics,status", "id": ",".join(video_ids)},
                headers=self._grant.authorization(),
            )
        except httpx.HTTPError as exc:
            raise ProviderUnavailableError(
                "YouTube statistics request failed",
                platform=PLATFORM,
                error_type=type(exc).__name__,
            ) from None

        if response.status_code == 403:
            raise ProviderError(
                "YouTube refused the statistics request",
                platform=PLATFORM,
                status=response.status_code,
                remediation="quota exhausted, or the grant no longer covers this channel",
            )
        if response.status_code >= 500 or response.status_code == 429:
            raise ProviderUnavailableError(
                "YouTube is unavailable or rate-limiting",
                platform=PLATFORM,
                status=response.status_code,
            )
        if response.status_code >= 400:
            raise ProviderError(
                "YouTube rejected the statistics request",
                platform=PLATFORM,
                status=response.status_code,
            )

        body = response.json()
        items = body.get("items")
        if not isinstance(items, list):
            raise ProviderError("YouTube returned no item list", platform=PLATFORM)
        return {
            str(item["id"]): item for item in items if isinstance(item, dict) and item.get("id")
        }

    def _snapshot(
        self, post_id: UUID, entry: dict[str, Any], *, observed_at: datetime
    ) -> MetricSnapshot:
        statistics = entry.get("statistics") or {}
        status = entry.get("status") or {}
        return MetricSnapshot(
            post_id=post_id,
            observed_at=observed_at,
            evidence_source=EvidenceSource.OFFICIAL_API,
            views=_count(statistics.get("viewCount")),
            likes=_count(statistics.get("likeCount")),
            comments=_count(statistics.get("commentCount")),
            # YouTube exposes neither, and ``None`` says so. A provider that
            # reported 0 would be inventing a measurement.
            shares=None,
            saves=None,
            # ``credited_views`` belongs to the *campaign* platform's dashboard,
            # never to the publisher. Left absent on purpose (V7 correction #6).
            credited_views=None,
            visibility=_visibility(status.get("privacyStatus")),
            raw={
                "privacy_status": str(status.get("privacyStatus") or ""),
                "statistics": {k: str(v) for k, v in statistics.items()},
            },
        )

    def _usage(self, latency_ms: int, calls: int) -> Usage:
        return Usage(
            provider=PLATFORM,
            category=CostCategory.EXTERNAL_API,
            # Zero currency and a real unit count: the Data API is free within
            # a daily quota, and the quota is the thing worth watching, so it
            # is the quota that gets counted.
            cost=Money.zero(),
            units={"quota_units": calls},
            latency_ms=latency_ms,
        )


def _count(value: object) -> int | None:
    """A counter YouTube reported, or ``None`` when it withheld one.

    Absent means hidden - likes turned off, comments disabled - and that is not
    the same fact as zero.
    """
    if value is None:
        return None
    try:
        number = int(str(value))
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def _visibility(value: object) -> PostVisibility | None:
    """What YouTube said the audience is, or ``None`` when it said nothing CROS
    understands.

    A word not in the mapping is recorded as unknown rather than guessed at.
    The temptation is to read "anything that is not ``public`` is private" and
    exclude it from the history, which is the mirror image of the bug this
    exists to fix: inventing a fact about reach in the pessimistic direction is
    still inventing one. The raw payload keeps the word itself, so a value
    nobody anticipated is findable rather than lost.
    """
    if value is None:
        return None
    known = _VISIBILITY.get(str(value).strip().lower())
    if known is None:
        logger.warning(
            "youtube_metrics.unknown_privacy_status",
            privacy_status=str(value),
            consequence="recorded as unknown; this post is neither excluded nor trusted",
        )
    return known
