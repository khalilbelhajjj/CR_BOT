"""In-memory MediaFetcher fake.

Serves bytes registered against a URL. Anything not registered raises, exactly
as the scripted LLM fake does: a fetcher that invented a plausible video for an
unknown URL would let ingestion appear to work against a source that does not
exist.

The safety checks the real adapter performs are *not* reimplemented here beyond
the two the caller can observe - the size ceiling and the media-type allowlist.
A fake that enforced SSRF rules would be a second implementation of them, and
the one under test would be the wrong one. The real rules are exercised against
``HttpMediaFetcher`` in ``tests/security``.
"""

from __future__ import annotations

import hashlib
import io

from cros.core.domain.enums import CostCategory
from cros.core.errors import ProviderError
from cros.core.ports.media_fetch import FetchedMedia, FetchRequest
from cros.core.ports.usage import Money, ProviderCall, Usage


class FakeMediaFetcher:
    def __init__(self, *, fail_with: Exception | None = None) -> None:
        self._sources: dict[str, tuple[bytes, str]] = {}
        self._fail_with = fail_with
        self.calls: list[FetchRequest] = []

    # --- Scripting ----------------------------------------------------------

    def register(
        self, url: str, payload: bytes, *, content_type: str = "video/mp4"
    ) -> FakeMediaFetcher:
        self._sources[url] = (payload, content_type)
        return self

    # --- Port ---------------------------------------------------------------

    @property
    def provider_id(self) -> str:
        return "fake-fetch"

    def fetch(self, request: FetchRequest) -> ProviderCall[FetchedMedia]:
        self.calls.append(request)
        if self._fail_with is not None:
            raise self._fail_with
        if request.url not in self._sources:
            raise ProviderError(
                "FakeMediaFetcher has nothing registered for this URL",
                url=request.url,
                hint="register(url, payload) before calling fetch()",
            )

        payload, content_type = self._sources[request.url]
        if not content_type.startswith(tuple(request.accepted_media_types)):
            raise ProviderError(
                "Server sent a media type CROS does not ingest",
                url=request.url,
                content_type=content_type,
                accepted=list(request.accepted_media_types),
            )
        if len(payload) > request.max_bytes:
            raise ProviderError(
                "Media exceeds the size ceiling",
                url=request.url,
                max_bytes=request.max_bytes,
            )

        return ProviderCall(
            result=FetchedMedia(
                content=io.BytesIO(payload),
                content_type=content_type,
                size_bytes=len(payload),
                checksum_sha256=hashlib.sha256(payload).hexdigest(),
                requested_url=request.url,
                final_url=request.url,
                addresses=("203.0.113.10",),
                headers={"content-type": content_type},
            ),
            usage=Usage(
                provider="fake-fetch",
                category=CostCategory.STORAGE,
                cost=Money.zero(),
                units={"bytes": len(payload)},
            ),
        )
