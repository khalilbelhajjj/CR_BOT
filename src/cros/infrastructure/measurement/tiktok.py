"""Reading what a TikTok post did, from the account that owns it.

**The half of TikTok that is open.** Publishing there is refused to an app like
this one - an unaudited Content Posting client may only post ``SELF_ONLY``, and
the audit is for clients "intended for a wide audience" - so CROS hands the file
to the operator and they post it. That is settled and it is not what this
module is about.

What was never refused is *reading*. The Display API's ``video.list`` scope lets
a creator's own posts report ``view_count``, ``like_count``, ``comment_count``
and ``share_count``, which is exactly the measurement M7 needs and exactly what
was being typed in by hand. So TikTok ends up measured automatically and
published manually, which sounds inconsistent until you notice they are two
separate permissions and only one of them was ever a no.

**Twenty ids per request, and the batch is the point.** Unlike Instagram's
per-media insights, this endpoint takes a list - so a sweep over thirty live
posts is two calls rather than thirty. A post TikTok does not return is skipped
and logged: it is deleted, or private, or the id is wrong, and a caller that
read that as "0 views" would write a fact that is not one.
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
from cros.infrastructure.tiktok.oauth import TikTokOAuth

logger = get_logger(__name__)

PLATFORM: Final[str] = "tiktok"

QUERY_URL: Final[str] = "https://open.tiktokapis.com/v2/video/query/"

DEFAULT_TIMEOUT: Final[float] = 30.0

#: TikTok's own ceiling: "Up to 20 video IDs can be included per request."
MAX_IDS_PER_QUERY: Final[int] = 20

#: Asked for by name, so a field TikTok retires shows up as a missing counter
#: rather than as a silently narrower reading.
VIDEO_FIELDS: Final[tuple[str, ...]] = (
    "id",
    "view_count",
    "like_count",
    "comment_count",
    "share_count",
)


class TikTokMetrics:
    """Implements :class:`~cros.core.ports.measurement.MetricsProvider`."""

    def __init__(
        self,
        *,
        client_key: str,
        client_secret: str,
        refresh_token: str,
        on_rotate: Any = None,
        timeout: float = DEFAULT_TIMEOUT,
        client: httpx.Client | None = None,
        clock: Clock | None = None,
    ) -> None:
        self._client = client or httpx.Client(timeout=timeout)
        self._clock = clock or SystemClock()
        self._grant = TikTokOAuth(
            client_key=client_key,
            client_secret=client_secret,
            refresh_token=refresh_token,
            client=self._client,
            clock=self._clock,
            on_rotate=on_rotate,
        )

    @property
    def platform(self) -> str:
        return PLATFORM

    def supports_automatic_collection(self) -> bool:
        return True

    def fetch(self, post_id: UUID, external_post_id: str) -> ProviderCall[MetricSnapshot]:
        """One post's counters, as TikTok reports them now."""
        started = time.monotonic()
        found = self._query((external_post_id,))
        latency_ms = int((time.monotonic() - started) * 1000)

        entry = found.get(external_post_id)
        if entry is None:
            # Not a transport failure and not a zero: the post is gone, private,
            # or the id belongs to somebody else. A caller that treated this as
            # "0 views" would write a fact that is not one.
            raise ProviderError(
                "TikTok returned no video for that id",
                platform=PLATFORM,
                external_post_id=external_post_id,
                remediation=(
                    "check the post is still up and still on the linked account; a "
                    "deleted video is a removal, not a measurement"
                ),
            )

        return ProviderCall(
            result=self._snapshot(post_id, entry, observed_at=self._clock.now()),
            usage=self._usage(latency_ms, calls=1),
        )

    def fetch_many(self, posts: Sequence[tuple[UUID, str]]) -> ProviderCall[list[MetricSnapshot]]:
        """Counters for several posts, twenty to a request.

        A post TikTok does not return is **skipped, not failed**. One deleted
        video must not cost the other nineteen their observation, and the
        absence is logged where somebody can act on it.
        """
        started = time.monotonic()
        observed_at = self._clock.now()
        snapshots: list[MetricSnapshot] = []
        calls = 0

        for batch in _chunked(list(posts), MAX_IDS_PER_QUERY):
            calls += 1
            try:
                found = self._query(tuple(external for _post, external in batch))
            except (ProviderError, ProviderUnavailableError) as exc:
                logger.warning(
                    "tiktok.metrics_batch_failed",
                    size=len(batch),
                    error=str(exc),
                    consequence="these posts keep their last reading",
                )
                continue

            for post_id, external in batch:
                entry = found.get(external)
                if entry is None:
                    logger.info(
                        "tiktok.metrics_missing",
                        post_id=str(post_id),
                        external_post_id=external,
                        consequence="not measured this sweep; it may have been removed",
                    )
                    continue
                snapshots.append(self._snapshot(post_id, entry, observed_at=observed_at))

        latency_ms = int((time.monotonic() - started) * 1000)
        return ProviderCall(result=snapshots, usage=self._usage(latency_ms, calls=calls))

    # --- The read -----------------------------------------------------------

    def _query(self, video_ids: tuple[str, ...]) -> dict[str, dict[str, Any]]:
        if len(video_ids) > MAX_IDS_PER_QUERY:
            raise ValueError(
                f"{len(video_ids)} ids in one query; TikTok's ceiling is {MAX_IDS_PER_QUERY}"
            )

        try:
            response = self._client.post(
                QUERY_URL,
                params={"fields": ",".join(VIDEO_FIELDS)},
                json={"filters": {"video_ids": list(video_ids)}},
                headers={**self._grant.authorization(), "Content-Type": "application/json"},
            )
        except httpx.HTTPError as exc:
            raise ProviderUnavailableError(
                "TikTok request failed",
                platform=PLATFORM,
                error_type=type(exc).__name__,
            ) from None

        if response.status_code >= 400:
            raise _refusal(response)

        body = response.json()
        # TikTok reports failure in a 200 body as readily as in a status code,
        # so the envelope is checked even when the transport says success.
        error = (body.get("error") or {}) if isinstance(body, dict) else {}
        code = str(error.get("code") or "ok")
        if code not in ("ok", ""):
            raise ProviderError(
                f"TikTok refused the query: {error.get('message') or code}",
                platform=PLATFORM,
                code=code,
                log_id=str(error.get("log_id") or ""),
            )

        videos = ((body.get("data") or {}).get("videos")) if isinstance(body, dict) else None
        if not isinstance(videos, list):
            raise ProviderError("TikTok returned no video list", platform=PLATFORM)

        return {
            str(video["id"]): video
            for video in videos
            if isinstance(video, dict) and video.get("id")
        }

    def _snapshot(
        self, post_id: UUID, entry: dict[str, Any], *, observed_at: datetime
    ) -> MetricSnapshot:
        return MetricSnapshot(
            post_id=post_id,
            observed_at=observed_at,
            evidence_source=EvidenceSource.OFFICIAL_API,
            views=_count(entry.get("view_count")),
            likes=_count(entry.get("like_count")),
            comments=_count(entry.get("comment_count")),
            shares=_count(entry.get("share_count")),
            # TikTok's video fields carry no save count on this scope, and
            # ``None`` says so. Reporting 0 would invent a measurement.
            saves=None,
            # The campaign platform's dashboard owns this, never the publisher
            # (V7 correction #6).
            credited_views=None,
            # ``video.list`` reads a creator's *public* videos, so a post this
            # endpoint returns is public - but that is an inference about the
            # endpoint rather than a field TikTok sent, and CROS does not
            # record inferences as observations.
            visibility=None,
            raw={
                key: str(value)
                for key, value in entry.items()
                if key in VIDEO_FIELDS and value is not None
            },
        )

    def _usage(self, latency_ms: int, calls: int) -> Usage:
        return Usage(
            provider=PLATFORM,
            category=CostCategory.EXTERNAL_API,
            # Free in money; what runs out is a per-app rate limit, so the
            # calls are what gets counted.
            cost=Money.zero(),
            units={"calls": calls},
            latency_ms=latency_ms,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> TikTokMetrics:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


def _chunked(items: list[Any], size: int) -> list[list[Any]]:
    return [items[start : start + size] for start in range(0, len(items), size)]


def _refusal(response: httpx.Response) -> ProviderError:
    """TikTok's own reason, kept, and a dead grant named as one."""
    try:
        error = (response.json() or {}).get("error") or {}
    except ValueError:
        error = {}

    message = str(error.get("message") or response.text[:200] or "TikTok refused the request")
    code = str(error.get("code") or "")

    if response.status_code in (401, 403) or "token" in code.lower():
        return ProviderError(
            f"TikTok rejected the grant: {message}",
            platform=PLATFORM,
            status=response.status_code,
            code=code,
            remediation=(
                "TikTok rotates the refresh token on every refresh - if the stored one "
                "is stale the grant is dead and must be re-issued with the video.list "
                "scope"
            ),
        )

    if response.status_code == 429:
        return ProviderUnavailableError(
            f"TikTok is rate limiting this app: {message}",
            platform=PLATFORM,
            status=response.status_code,
        )

    if response.status_code >= 500:
        return ProviderUnavailableError(
            f"TikTok is unavailable: {message}", platform=PLATFORM, status=response.status_code
        )

    return ProviderError(
        f"TikTok refused the request: {message}",
        platform=PLATFORM,
        status=response.status_code,
        code=code,
    )


def _count(value: object) -> int | None:
    """A counter TikTok reported, or ``None`` when it withheld one."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = int(str(value))
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


__all__ = ["MAX_IDS_PER_QUERY", "PLATFORM", "VIDEO_FIELDS", "TikTokMetrics"]
