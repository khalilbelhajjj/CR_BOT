"""HTTPS media fetcher with the validated address pinned into the connection.

``infrastructure.security.ssrf`` validates a URL and states plainly what it does
*not* close: DNS rebinding, where a name resolves to a public address when it is
checked and to ``169.254.169.254`` a moment later when it is connected to. It
returns the addresses it verified precisely so that the client can close that
gap, and this is the client that does it.

The mechanism, in three parts:

* the request goes to the **IP address** that was validated, not the name;
* the ``Host`` header carries the original name, so the server routes it;
* the TLS ``sni_hostname`` extension carries the original name, so the
  certificate is still verified against the host the operator asked for.

Rebinding therefore has nothing to rebind: the name is resolved once, and the
socket goes to the address that resolution produced.

Redirects are followed only by repeating the whole check. A 302 to
``http://metadata.internal`` is the classic way past a URL allowlist, and an
HTTP client that follows redirects on its own has quietly undone every check its
caller made. ``follow_redirects`` is off; each hop is revalidated here.

Two more limits, both refusals rather than truncations:

* a **byte ceiling**, checked against ``Content-Length`` first and then against
  what actually arrives, because the header is a claim and the stream is a fact;
* a **media-type allowlist**, so an HTML error page served with status 200 is
  refused instead of being stored as a video and failing much later, in FFmpeg,
  where the cause is far less obvious.
"""

from __future__ import annotations

import hashlib
import tempfile
import time
from dataclasses import replace
from typing import BinaryIO, Final, cast
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

from cros.core.domain.enums import CostCategory
from cros.core.errors import ProviderError, UnsafeUrlError
from cros.core.logging import get_logger
from cros.core.ports.media_fetch import FetchedMedia, FetchRequest
from cros.core.ports.usage import Money, ProviderCall, Usage
from cros.infrastructure.security.ssrf import resolve_and_validate

logger = get_logger(__name__)

PROVIDER_ID: Final[str] = "https-fetch"

#: Below this the download stays in memory; above it, it spills to a temp file.
#: Media is normally far larger, so this is a floor for tiny files rather than
#: an optimisation for large ones.
_SPOOL_BYTES: Final[int] = 8 * 1024 * 1024

_REDIRECT_STATUSES: Final[frozenset[int]] = frozenset({301, 302, 303, 307, 308})


class HttpMediaFetcher:
    """Downloads one media file over HTTPS, pinned to a validated address."""

    def __init__(
        self,
        *,
        client: httpx.Client | None = None,
        resolver: object | None = None,
    ) -> None:
        #: Injectable so tests can drive a transport without a network, and so a
        #: caller can supply a client with its own connection limits.
        self._client = client
        #: Injectable for the same reason ``resolve_and_validate`` takes one.
        self._resolver = resolver

    @property
    def provider_id(self) -> str:
        return PROVIDER_ID

    def fetch(self, request: FetchRequest) -> ProviderCall[FetchedMedia]:
        started = time.monotonic()
        client = self._client or httpx.Client(follow_redirects=False, trust_env=False)
        owns_client = self._client is None
        try:
            media, addresses = self._fetch_with_redirects(client, request)
        except httpx.HTTPError as exc:
            # **The transport's exceptions are not this port's vocabulary.**
            # Everything above raises ``ProviderError``, and every caller is
            # written to that: ``GuardedReader.read`` catches ``CrosError`` and
            # answers ``None``, which its docstring promises covers "every
            # refusal and every failure". A raw ``httpx`` error walked straight
            # past that promise - so a connection a platform reset mid-sweep
            # did not cost one page, it ended the sweep.
            #
            # Found on 2026-09-29 by a re-fetch pass over real campaigns:
            # clipping.net reset the connection on the first page and the
            # traceback came out of the CLI. The same hole was under
            # ``scrape_sites`` and ``poll_listings``, which walk far more pages
            # than they have ever had resets.
            raise ProviderError(
                "The connection failed before a response was read",
                url=request.url,
                error=type(exc).__name__,
                remediation=(
                    "transient in most cases - a reset, a refused connection or a "
                    "DNS failure. The page is not read and the caller moves on."
                ),
            ) from exc
        finally:
            if owns_client:
                client.close()

        latency_ms = int((time.monotonic() - started) * 1000)
        logger.info(
            "media_fetch.completed",
            requested_url=media.requested_url,
            final_url=media.final_url,
            size_bytes=media.size_bytes,
            content_type=media.content_type,
            addresses=list(addresses),
            latency_ms=latency_ms,
        )
        return ProviderCall(
            result=media,
            usage=Usage(
                provider=PROVIDER_ID,
                category=CostCategory.STORAGE,
                # Zero, and meant literally: egress to this machine is not
                # billed and MinIO is local disk. The byte count is recorded
                # anyway, because it is what a hosted bucket would eventually
                # charge for and M7 reconciles against real invoices.
                cost=Money.zero(),
                units={"bytes": media.size_bytes},
                latency_ms=latency_ms,
            ),
        )

    # --- Internals ----------------------------------------------------------

    def _fetch_with_redirects(
        self, client: httpx.Client, request: FetchRequest
    ) -> tuple[FetchedMedia, tuple[str, ...]]:
        url = request.url
        addresses: list[str] = []

        for hop in range(request.max_redirects + 1):
            validated = resolve_and_validate(url, resolver=self._resolver)
            address = _preferred_address(validated.addresses)
            addresses.append(address)

            with client.stream(
                "GET",
                _pin(url, address),
                headers=_headers(validated.host, request.user_agent),
                extensions={"sni_hostname": validated.host},
                timeout=request.timeout_s,
            ) as response:
                if response.status_code in _REDIRECT_STATUSES:
                    location = response.headers.get("location")
                    if not location:
                        raise ProviderError(
                            "Server sent a redirect with no Location header",
                            url=url,
                            status=response.status_code,
                        )
                    if hop == request.max_redirects:
                        raise UnsafeUrlError(
                            "Too many redirects",
                            url=request.url,
                            hops=hop + 1,
                            remediation="Supply the final media URL directly.",
                        )
                    # Revalidated on the next pass, from scratch: a redirect is
                    # a new URL and is trusted exactly as little as the first.
                    url = urljoin(url, location)
                    continue

                if response.status_code >= 400:
                    raise ProviderError(
                        "Server refused the download",
                        url=url,
                        status=response.status_code,
                    )

                media = _read_body(response, request, requested=request.url, final=url)
                # Every hop's address, in order, so the ingest event records
                # where the bytes came from and not merely which name was asked
                # for. Attached here because only this loop knows the chain.
                return replace(media, addresses=tuple(addresses)), tuple(addresses)

        # Unreachable: the loop either returns, raises, or exhausts its hops on
        # the final iteration, which raises above.
        raise UnsafeUrlError("Too many redirects", url=request.url)  # pragma: no cover


def _headers(host: str, user_agent: str | None) -> dict[str, str]:
    """The request headers, with the caller's identity when it has one.

    ``Host`` carries the name because the socket goes to the address; see the
    module docstring. The user-agent is added rather than defaulted so that a
    reader operating under a platform's written consent sends the name that
    consent was granted to - the platform has to be able to identify and stop
    the client it agreed to, and a default library string is not that.
    """
    headers = {"Host": host, "Accept": "*/*"}
    if user_agent:
        headers["User-Agent"] = user_agent
    return headers


def _read_body(
    response: httpx.Response, request: FetchRequest, *, requested: str, final: str
) -> FetchedMedia:
    content_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
    if not content_type.startswith(tuple(request.accepted_media_types)):
        raise ProviderError(
            "Server sent a media type CROS does not ingest",
            url=final,
            content_type=content_type or "(none)",
            accepted=list(request.accepted_media_types),
        )

    declared = response.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > request.max_bytes:
        # Refused before a byte is read. The header is only a claim, so the
        # stream is checked as well - but when it is honest it saves the whole
        # download.
        raise ProviderError(
            "Media exceeds the size ceiling",
            url=final,
            declared_bytes=int(declared),
            max_bytes=request.max_bytes,
        )

    digest = hashlib.sha256()
    # ``SpooledTemporaryFile`` satisfies every method the port asks for, but
    # typeshed does not declare it as a ``BinaryIO``. The cast is here rather
    # than a looser annotation on ``FetchedMedia.content``, which would weaken
    # the port for every implementation to accommodate one of them.
    # SIM115: the buffer is the return value - it is handed to
    # ``StorageProvider.put``, which reads it. Closing it here would hand the
    # caller an empty file. It is closed on every failure path below.
    buffer = cast(BinaryIO, tempfile.SpooledTemporaryFile(max_size=_SPOOL_BYTES))  # noqa: SIM115
    size = 0
    try:
        for chunk in response.iter_bytes():
            size += len(chunk)
            if size > request.max_bytes:
                raise ProviderError(
                    "Media exceeds the size ceiling",
                    url=final,
                    max_bytes=request.max_bytes,
                    remediation="Trim the source before ingesting it.",
                )
            digest.update(chunk)
            buffer.write(chunk)
    except BaseException:
        buffer.close()
        raise

    if size == 0:
        buffer.close()
        raise ProviderError("Server sent an empty body", url=final)

    buffer.seek(0)
    return FetchedMedia(
        content=buffer,
        content_type=content_type,
        size_bytes=size,
        checksum_sha256=digest.hexdigest(),
        requested_url=requested,
        final_url=final,
        headers={"content-type": content_type},
    )


def _preferred_address(addresses: tuple[str, ...]) -> str:
    """One address, chosen deterministically.

    IPv4 first, then lexicographic. Not a preference for IPv4 as such - it is
    that two runs against a round-robin record should connect to the same place,
    so that a failure is reproducible.
    """
    return sorted(addresses, key=lambda address: (":" in address, address))[0]


def _pin(url: str, address: str) -> str:
    """The same URL with the resolved address in place of the host name."""
    parts = urlsplit(url)
    literal = f"[{address}]" if ":" in address else address
    netloc = f"{literal}:{parts.port}" if parts.port else literal
    return urlunsplit((parts.scheme, netloc, parts.path or "/", parts.query, ""))
