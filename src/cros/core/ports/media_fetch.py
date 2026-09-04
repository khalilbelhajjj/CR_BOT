"""Media fetch port (SPEC 23, assessment finding S4).

Downloading a file from a URL the operator supplies is the one place CROS acts
as an HTTP client against semi-trusted input, so the shape of this port is a
security decision as much as an architectural one.

Three things it makes explicit rather than optional:

* **a byte ceiling**, so a URL that streams for ever fills no disk;
* **an accepted-media-type list**, so an HTML error page is refused rather than
  stored as if it were a video;
* **the addresses actually connected to**, so an audit event can record where
  the bytes came from, not merely which name was asked for.

The implementation is expected to validate the URL, resolve it, refuse every
private address and then connect to the address it validated. Re-resolving the
name at connection time reopens DNS rebinding, which is the one gap
``infrastructure.security.ssrf`` documents and leaves to its caller.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import BinaryIO, Final, Protocol, runtime_checkable

from cros.core.ports.usage import ProviderCall

#: What CROS ingests. Deliberately not ``application/octet-stream``: it is what
#: a misconfigured server sends for everything, and accepting it would turn the
#: check into a formality.
DEFAULT_ACCEPTED_MEDIA_TYPES: Final[tuple[str, ...]] = ("video/", "audio/")

#: 2 GiB. A source video larger than this is a workflow problem, not a download
#: problem, and should be trimmed before it reaches CROS.
DEFAULT_MAX_BYTES: Final[int] = 2 * 1024 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class FetchRequest:
    url: str
    max_bytes: int = DEFAULT_MAX_BYTES
    #: Matched as prefixes against the response's Content-Type.
    accepted_media_types: tuple[str, ...] = DEFAULT_ACCEPTED_MEDIA_TYPES
    timeout_s: float = 60.0
    #: Redirects are followed only if every hop revalidates. Zero means the
    #: caller wants the final URL and nothing else.
    max_redirects: int = 3
    #: What the server is told this client is. ``None`` sends whatever the HTTP
    #: library defaults to, which is right for fetching a file the operator
    #: linked and wrong for reading a platform under written consent: consent is
    #: granted to an identifiable reader, and a request that will not say who it
    #: is has not been authorised by anybody. The value is the caller's because
    #: only the caller knows what was promised to whom.
    user_agent: str | None = None

    def __post_init__(self) -> None:
        if self.max_bytes <= 0:
            raise ValueError("max_bytes must be positive")
        if not self.accepted_media_types:
            raise ValueError(
                "accepted_media_types must not be empty; an empty allowlist would "
                "accept nothing, and 'accept anything' must be spelled out"
            )


@dataclass(frozen=True, slots=True)
class FetchedMedia:
    """A downloaded file, still in hand and not yet stored.

    ``content`` is positioned at the start and is the caller's to consume - it
    is handed straight to :meth:`StorageProvider.put`. The checksum is computed
    during the download, so deduplication can happen before anything is stored.
    """

    content: BinaryIO
    content_type: str
    size_bytes: int
    checksum_sha256: str
    #: The URL asked for, and the one the bytes came from after redirects.
    requested_url: str
    final_url: str
    #: Every address connected to, in order. Recorded on the ingest event.
    addresses: tuple[str, ...] = ()
    headers: dict[str, str] = field(default_factory=dict)


@runtime_checkable
class MediaFetcher(Protocol):
    def fetch(self, request: FetchRequest) -> ProviderCall[FetchedMedia]:
        """Download one media file.

        Raises:
            UnsafeUrlError: the URL, or any redirect hop, failed validation.
            ProviderError: the server refused, sent the wrong media type, or
                exceeded the byte ceiling.
        """
        ...
