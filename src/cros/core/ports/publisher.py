"""Publication port (SPEC 26, SPEC 6.1).

The capability ladder is part of the interface, not an implementation detail:

    OFFICIAL_API -> AUTHORIZED_INTEGRATION -> ASSISTED -> UNSUPPORTED

A publisher declares where it sits. There is no rung below ``UNSUPPORTED``:
when no authorised path exists the system stops and says so. It does not drive
a headless browser, forge a client, or call a private endpoint.

``ASSISTED`` is a first-class success case, not a degraded one. The system
prepares everything - file, caption, hashtags, link, instructions - and the
human performs the final action.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable
from uuid import UUID

from cros.core.domain.enums import PublishMode
from cros.core.ports.usage import ProviderCall


@dataclass(frozen=True, slots=True)
class PublishRequest:
    """One publication of one clip to one account.

    ``idempotency_key`` is derived deterministically from (clip, account,
    platform) by the caller. A retried task recomputes the same key, hits the
    unique constraint, and returns the existing result instead of publishing
    twice (SPEC 15).
    """

    clip_id: UUID
    account_id: UUID
    platform: str
    media_key: str
    caption: str
    hashtags: tuple[str, ...] = ()
    mentions: tuple[str, ...] = ()
    idempotency_key: str = ""
    metadata: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.idempotency_key:
            raise ValueError("PublishRequest.idempotency_key is mandatory")


@dataclass(frozen=True, slots=True)
class PublishResult:
    """Outcome of an automatic publication."""

    external_post_id: str
    url: str | None
    mode: PublishMode
    published: bool


@dataclass(frozen=True, slots=True)
class AssistedPackage:
    """Everything a human needs to publish manually, and nothing they must guess.

    ``instructions`` is ordered and explicit. This is the deliverable of
    ASSISTED mode; producing a vague one shifts risk back onto the operator.
    """

    media_url: str
    caption: str
    hashtags: tuple[str, ...]
    mentions: tuple[str, ...]
    target_url: str | None
    instructions: tuple[str, ...]
    expires_at: str | None = None


@runtime_checkable
class Publisher(Protocol):
    @property
    def platform(self) -> str: ...

    def capability(self) -> PublishMode:
        """Declare the best authorised path this publisher currently has.

        Implementations must return what is *verified* to work, not what the
        vendor's marketing page implies (SPEC 48).
        """
        ...

    def publish(self, request: PublishRequest) -> ProviderCall[PublishResult]:
        """Publish automatically.

        Raises:
            UnsupportedCapabilityError: when ``capability()`` is not automatic.
                Callers must use :meth:`prepare_assisted` instead.
        """
        ...

    def prepare_assisted(self, request: PublishRequest) -> AssistedPackage:
        """Build the manual-publication package. Always available."""
        ...
