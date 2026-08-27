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

from cros.core.domain.enums import PostVisibility, PublishMode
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

    def full_caption(self) -> str:
        """The words that go under this post, whoever posts it.

        **One definition, because the two paths were posting different text.**
        The assisted package assembled caption + mentions + hashtags for a human
        to paste; the YouTube adapter posted ``caption`` alone and put the
        hashtags in YouTube's ``tags`` field, which is invisible metadata and
        not a caption. A brief that says "MUST use these hashtags" was therefore
        satisfied when a person published and quietly unsatisfied when CROS did -
        the failure being invisible on the video itself, which is the worst
        place for it.

        A required hashtag is a contractual obligation, not decoration: a
        missing ``#ad`` is an undisclosed advertisement. Anything already
        present in the caption is not repeated.
        """
        parts = [self.caption.strip()] if self.caption.strip() else []
        existing = self.caption.lower()

        for mention in self.mentions:
            if mention.lower() not in existing:
                parts.append(mention)
        for hashtag in self.hashtags:
            if hashtag.lower() not in existing:
                parts.append(hashtag)

        return " ".join(parts)


@dataclass(frozen=True, slots=True)
class PublishResult:
    """Outcome of an automatic publication."""

    external_post_id: str
    url: str | None
    mode: PublishMode
    published: bool
    #: What the platform said the audience *is*, read back from its own answer
    #: to the upload - never what CROS asked for. The two can differ: an
    #: unaudited API client's uploads are locked to private by YouTube, and by
    #: TikTok, whatever the request said. ``None`` when the platform's answer
    #: does not carry it, which includes every assisted publication, where
    #: there is no answer to read.
    visibility: PostVisibility | None = None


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
