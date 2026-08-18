"""Measurement without an API: a person reads the number (SPEC 26, SPEC 27).

The same shape as assisted publication, for the same reason. M7's automatic
collectors need the platform access M6's adapters need and nobody has, so the
honest implementation of both measurement ports today is the one that declares
itself manual and refuses to pretend otherwise.

**Refusing loudly is the entire feature.** ``fetch`` raises instead of
returning an empty snapshot, because a snapshot with every counter ``None``
looks exactly like a post nobody watched, and the two would be indistinguishable
in the table M7 exists to build. What a caller gets instead is a sentence
naming the command a human runs.
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from cros.core.errors import UnsupportedCapabilityError
from cros.core.ports.measurement import MetricSnapshot, PayoutRecord
from cros.core.ports.usage import ProviderCall


class ManualMetricsProvider:
    """Implements :class:`~cros.core.ports.measurement.MetricsProvider`."""

    def __init__(self, platform: str) -> None:
        self._platform = platform

    @property
    def platform(self) -> str:
        return self._platform

    def supports_automatic_collection(self) -> bool:
        """False, and it is a measured statement rather than a pessimistic one:
        no API credential for this platform exists on this machine."""
        return False

    def fetch(self, post_id: UUID, external_post_id: str) -> ProviderCall[MetricSnapshot]:
        raise UnsupportedCapabilityError(
            f"{self._platform} metrics have no authorised automatic source",
            remediation=(
                "read the numbers off the post and record them: "
                "python -m cros.cli.measure --observe <post-id> --views N"
            ),
            platform=self._platform,
            post_id=str(post_id),
            external_post_id=external_post_id,
        )


class ManualPayoutProvider:
    """Implements :class:`~cros.core.ports.measurement.PayoutProvider`.

    Payouts are worse than metrics, not better: the number lives on the campaign
    platform's balance page, which is the one surface no publishing API would
    expose even if CROS held every credential it wants.
    """

    def __init__(self, source_id: str) -> None:
        self._source_id = source_id

    @property
    def source_id(self) -> str:
        return self._source_id

    def supports_automatic_collection(self) -> bool:
        return False

    def fetch_payouts(self, since: datetime | None = None) -> ProviderCall[list[PayoutRecord]]:
        raise UnsupportedCapabilityError(
            f"{self._source_id} payouts have no authorised automatic source",
            remediation=(
                "record what arrived: python -m cros.cli.measure --paid <submission-id> "
                "--amount 12.34"
            ),
            source=self._source_id,
            since=None if since is None else since.isoformat(),
        )


__all__ = ["ManualMetricsProvider", "ManualPayoutProvider"]
