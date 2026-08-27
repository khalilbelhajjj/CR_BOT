"""Fakes for the distribution and measurement ports.

Three publishers are provided on purpose, one per rung of the SPEC 26 ladder:

* :class:`FakeOfficialPublisher` - an authorised API exists;
* :class:`FakeAssistedPublisher` - no API; CROS prepares, the human posts;
* :class:`FakeUnsupportedPublisher` - nothing authorised exists at all.

The third is not a degenerate case to skip in tests. It is the outcome CROS
must handle correctly for any platform where no sanctioned path is available,
and the required behaviour is to refuse - never to improvise one (SPEC 6.1).
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from cros.core.domain.enums import CostCategory, EvidenceSource, PostVisibility, PublishMode
from cros.core.errors import ProviderUnavailableError, UnsupportedCapabilityError
from cros.core.ports.measurement import MetricSnapshot, PayoutRecord
from cros.core.ports.notification import DeliveredMessage, OutboundMessage
from cros.core.ports.publisher import AssistedPackage, PublishRequest, PublishResult
from cros.core.ports.usage import Money, ProviderCall, Usage


class FakeNotificationProvider:
    """Captures messages instead of sending them."""

    def __init__(self, *, chat_id: int = 42, fail_with: Exception | None = None) -> None:
        self._chat_id = chat_id
        self._next_message_id = 1000
        self._fail_with = fail_with
        self.sent: list[OutboundMessage] = []
        self.edits: list[tuple[DeliveredMessage, OutboundMessage]] = []

    def send(self, message: OutboundMessage) -> DeliveredMessage:
        if self._fail_with is not None:
            raise self._fail_with
        self.sent.append(message)
        self._next_message_id += 1
        return DeliveredMessage(chat_id=self._chat_id, message_id=self._next_message_id)

    def edit(self, delivered: DeliveredMessage, message: OutboundMessage) -> DeliveredMessage:
        if self._fail_with is not None:
            raise self._fail_with
        self.edits.append((delivered, message))
        return delivered

    @property
    def last(self) -> OutboundMessage:
        return self.sent[-1]


class _BasePublisher:
    def __init__(self, platform: str = "fake-platform") -> None:
        self._platform = platform
        self.published: list[PublishRequest] = []
        self.prepared: list[PublishRequest] = []
        #: idempotency_key -> result, so a replayed request returns the first
        #: outcome rather than creating a second post (SPEC 15).
        self._by_key: dict[str, PublishResult] = {}

    @property
    def platform(self) -> str:
        return self._platform

    def prepare_assisted(self, request: PublishRequest) -> AssistedPackage:
        self.prepared.append(request)
        return AssistedPackage(
            media_url=f"memory://{request.media_key}?expires=900",
            caption=request.caption,
            hashtags=request.hashtags,
            mentions=request.mentions,
            target_url=None,
            instructions=(
                f"1. Open {self._platform} on the account for this post.",
                "2. Download the media from the link above.",
                "3. Paste the caption exactly as provided.",
                "4. Publish, then send the post URL back to CROS.",
            ),
        )


class FakeOfficialPublisher(_BasePublisher):
    """A platform with a working, authorised API.

    ``visibility`` is what this platform *does* with an upload, which is not
    necessarily what it was asked for - real ones override it, and ``None``
    stands for a platform whose answer says nothing about the audience.
    """

    def __init__(
        self,
        platform: str = "fake-platform",
        *,
        visibility: PostVisibility | None = None,
    ) -> None:
        super().__init__(platform)
        self._visibility = visibility

    def capability(self) -> PublishMode:
        return PublishMode.OFFICIAL_API

    def publish(self, request: PublishRequest) -> ProviderCall[PublishResult]:
        if request.idempotency_key in self._by_key:
            # Replay: return the original outcome, publish nothing.
            return ProviderCall(
                result=self._by_key[request.idempotency_key],
                usage=Usage.free("fake-publisher", CostCategory.EXTERNAL_API),
            )

        self.published.append(request)
        result = PublishResult(
            external_post_id=f"fake-post-{len(self.published)}",
            url=f"https://example.invalid/{self._platform}/{len(self.published)}",
            mode=PublishMode.OFFICIAL_API,
            published=True,
            visibility=self._visibility,
        )
        self._by_key[request.idempotency_key] = result
        return ProviderCall(
            result=result,
            usage=Usage(
                provider=self._platform,
                category=CostCategory.EXTERNAL_API,
                cost=Money.zero(),
                provider_request_id=f"fake-pub-{len(self.published)}",
            ),
        )


class FakeAssistedPublisher(_BasePublisher):
    """No API. CROS prepares the package; the human publishes."""

    def capability(self) -> PublishMode:
        return PublishMode.ASSISTED

    def publish(self, request: PublishRequest) -> ProviderCall[PublishResult]:
        raise UnsupportedCapabilityError(
            "Automatic publication is not available for this platform; use assisted mode",
            platform=self._platform,
            capability=PublishMode.ASSISTED.value,
        )


class FakeUnsupportedPublisher(_BasePublisher):
    """Nothing authorised exists. The system stops here (SPEC 6.1)."""

    def capability(self) -> PublishMode:
        return PublishMode.UNSUPPORTED

    def publish(self, request: PublishRequest) -> ProviderCall[PublishResult]:
        raise UnsupportedCapabilityError(
            "No authorised publication path exists for this platform",
            platform=self._platform,
            capability=PublishMode.UNSUPPORTED.value,
        )

    def prepare_assisted(self, request: PublishRequest) -> AssistedPackage:
        raise UnsupportedCapabilityError(
            "This platform has no authorised path, assisted or otherwise",
            platform=self._platform,
        )


class FakeMetricsProvider:
    def __init__(
        self,
        *,
        platform: str = "fake-platform",
        automatic: bool = True,
        views: int = 12_345,
        credited_views: int | None = None,
        fail_with: Exception | None = None,
    ) -> None:
        self._platform = platform
        self._automatic = automatic
        self._views = views
        self._credited = credited_views
        self._fail_with = fail_with
        self.calls: list[tuple[UUID, str]] = []

    @property
    def platform(self) -> str:
        return self._platform

    def supports_automatic_collection(self) -> bool:
        return self._automatic

    def fetch(self, post_id: UUID, external_post_id: str) -> ProviderCall[MetricSnapshot]:
        if not self._automatic:
            raise UnsupportedCapabilityError(
                "Metrics for this platform must be entered by a human",
                platform=self._platform,
            )
        if self._fail_with is not None:
            raise self._fail_with
        self.calls.append((post_id, external_post_id))
        snapshot = MetricSnapshot(
            post_id=post_id,
            observed_at=datetime.now(UTC),
            evidence_source=EvidenceSource.OFFICIAL_API,
            views=self._views,
            likes=self._views // 20,
            comments=self._views // 200,
            shares=self._views // 100,
            saves=None,  # not exposed by this fake platform: absent, not zero
            credited_views=self._credited,
        )
        return ProviderCall(
            result=snapshot,
            usage=Usage.free(self._platform, CostCategory.EXTERNAL_API),
        )


class FakePayoutProvider:
    def __init__(
        self,
        *,
        source_id: str = "fake-source",
        automatic: bool = False,
        records: list[PayoutRecord] | None = None,
    ) -> None:
        self._source_id = source_id
        self._automatic = automatic
        self._records = records or []

    @property
    def source_id(self) -> str:
        return self._source_id

    def supports_automatic_collection(self) -> bool:
        return self._automatic

    def fetch_payouts(self, since: datetime | None = None) -> ProviderCall[list[PayoutRecord]]:
        if not self._automatic:
            raise UnsupportedCapabilityError(
                "Payouts for this source must be imported by a human",
                source=self._source_id,
            )
        records = [r for r in self._records if since is None or r.received_at >= since]
        return ProviderCall(
            result=records, usage=Usage.free(self._source_id, CostCategory.EXTERNAL_API)
        )


class UnavailableNotificationProvider(FakeNotificationProvider):
    """Delivery always fails.

    Exists to pin down one rule: an approval request that could not be
    delivered is *not* an approval (SPEC 49).
    """

    def __init__(self) -> None:
        super().__init__(fail_with=ProviderUnavailableError("Notification transport is down"))
