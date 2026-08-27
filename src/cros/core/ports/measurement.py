"""Measurement ports: metrics and payouts (SPEC 27, SPEC 28, SPEC 34).

**V7 correction #6.** ``credited_views`` lives on the campaign platform's
dashboard, not on the publishing platform. Where no API exists, that number
reaches CROS through a human or an export file - and the dispute file has to
say which. Hence ``evidence_source`` is mandatory on every observation, not an
optional annotation.

Metrics are immutable observations, never a mutable "current value" row.
Reconciliation compares what was observed, what was credited, what was
submitted and what was paid; that comparison is impossible if history is
overwritten in place.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol, runtime_checkable
from uuid import UUID

from cros.core.domain.enums import EvidenceSource, PostVisibility
from cros.core.ports.usage import Money, ProviderCall


@dataclass(frozen=True, slots=True)
class MetricSnapshot:
    """One timestamped observation of one post.

    Every counter is optional: a provider that does not expose saves must
    record ``None``, not ``0``. Zero is a measurement; ``None`` is an absence
    of one, and treating them alike corrupts every trend built on top.
    """

    post_id: UUID
    observed_at: datetime
    evidence_source: EvidenceSource
    views: int | None = None
    likes: int | None = None
    comments: int | None = None
    shares: int | None = None
    saves: int | None = None
    credited_views: int | None = None
    #: Who the platform said could watch it when this reading was taken, or
    #: ``None`` when the source does not report it - a human typing a view
    #: count off a screen is not asserting anything about the audience. It is
    #: recorded with the counter rather than derived later because it is the
    #: fact that says what the counter *means*: five views on a private video
    #: is not a small audience, it is no audience.
    visibility: PostVisibility | None = None
    raw: dict[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("views", "likes", "comments", "shares", "saves", "credited_views"):
            value = getattr(self, name)
            if value is not None and value < 0:
                raise ValueError(f"{name} must be >= 0, got {value}")

    @property
    def engagement(self) -> int | None:
        parts = [self.likes, self.comments, self.shares, self.saves]
        known = [p for p in parts if p is not None]
        return sum(known) if known else None


@runtime_checkable
class MetricsProvider(Protocol):
    @property
    def platform(self) -> str: ...

    def supports_automatic_collection(self) -> bool:
        """False means metrics must be entered by a human (SPEC 26 ladder)."""
        ...

    def fetch(self, post_id: UUID, external_post_id: str) -> ProviderCall[MetricSnapshot]:
        """Fetch current metrics for one post.

        Raises:
            UnsupportedCapabilityError: when automatic collection is not
                available for this platform.
        """
        ...


@dataclass(frozen=True, slots=True)
class PayoutRecord:
    """Money actually received, as reported by the campaign platform."""

    campaign_external_id: str
    external_id: str
    amount: Money
    received_at: datetime
    evidence_source: EvidenceSource
    submission_external_id: str | None = None
    raw: dict[str, object] = field(default_factory=dict)


@runtime_checkable
class PayoutProvider(Protocol):
    @property
    def source_id(self) -> str: ...

    def supports_automatic_collection(self) -> bool: ...

    def fetch_payouts(self, since: datetime | None = None) -> ProviderCall[list[PayoutRecord]]:
        """Raises UnsupportedCapabilityError when collection is manual."""
        ...
