"""The media fetcher as an SSRF surface (assessment finding S4, SPEC 23).

``tests/security/test_ssrf.py`` proves the validator refuses the addresses it
should. This proves the *client* uses it - and closes the one gap the validator
documents and leaves to its caller.

Four properties, each of which has been a real vulnerability in a real system:

1. the socket goes to the **address that was validated**, not to whatever the
   name resolves to a moment later (DNS rebinding);
2. a **redirect is revalidated from scratch**, so a 302 to the cloud metadata
   endpoint is refused rather than followed;
3. a response larger than the ceiling is **refused mid-stream**, so a URL that
   streams for ever fills no disk;
4. a response that is not media is **refused rather than stored**, so an HTML
   error page served with status 200 does not become an asset.
"""

from __future__ import annotations

import httpx
import pytest

from cros.core.errors import ProviderError, UnsafeUrlError
from cros.core.ports.media_fetch import FetchRequest
from cros.infrastructure.media import HttpMediaFetcher

pytestmark = pytest.mark.security

PUBLIC = "93.184.216.34"
METADATA = "169.254.169.254"


def _resolver(address: str):
    """A stand-in for ``socket.getaddrinfo`` that always answers ``address``."""

    def resolve(host: str, port: int, **_: object) -> list[tuple]:
        return [(2, 1, 6, "", (address, port))]

    return resolve


def _client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)


def _media(payload: bytes = b"\x00\x00\x00 ftypmp42", content_type: str = "video/mp4"):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=payload, headers={"content-type": content_type})

    return handler


# =============================================================================
# 1. The validated address is the address connected to
# =============================================================================


def test_the_request_goes_to_the_validated_address_not_the_name() -> None:
    """Closing DNS rebinding: the name is resolved once and the socket goes there."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=b"video-bytes", headers={"content-type": "video/mp4"})

    fetcher = HttpMediaFetcher(client=_client(handler), resolver=_resolver(PUBLIC))
    call = fetcher.fetch(FetchRequest(url="https://media.example.com/talk.mp4"))

    assert seen[0].url.host == PUBLIC
    # The name survives where the server needs it: routing and certificate
    # verification both still see the host the operator asked for.
    assert seen[0].headers["Host"] == "media.example.com"
    assert seen[0].extensions["sni_hostname"] == "media.example.com"
    assert call.result.addresses == (PUBLIC,)


def test_a_name_resolving_to_the_metadata_endpoint_never_reaches_a_socket() -> None:
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - never called
        raise AssertionError("the request must not be made")

    fetcher = HttpMediaFetcher(client=_client(handler), resolver=_resolver(METADATA))

    with pytest.raises(UnsafeUrlError):
        fetcher.fetch(FetchRequest(url="https://innocent.example.com/talk.mp4"))


def test_a_plain_http_url_is_refused_before_any_lookup() -> None:
    fetcher = HttpMediaFetcher(client=_client(_media()), resolver=_resolver(PUBLIC))

    with pytest.raises(UnsafeUrlError, match="scheme"):
        fetcher.fetch(FetchRequest(url="http://media.example.com/talk.mp4"))


# =============================================================================
# 2. Redirects are revalidated, not followed
# =============================================================================


def test_a_redirect_to_a_private_address_is_refused() -> None:
    """The classic way past a URL allowlist, and the reason redirects are not
    delegated to the HTTP client."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == PUBLIC:
            return httpx.Response(302, headers={"location": "https://internal.example.com/x.mp4"})
        raise AssertionError("the second hop must not be made")  # pragma: no cover

    def resolve(host: str, port: int, **_: object) -> list[tuple]:
        address = PUBLIC if host == "media.example.com" else METADATA
        return [(2, 1, 6, "", (address, port))]

    fetcher = HttpMediaFetcher(client=_client(handler), resolver=resolve)

    with pytest.raises(UnsafeUrlError):
        fetcher.fetch(FetchRequest(url="https://media.example.com/talk.mp4"))


def test_a_redirect_to_a_public_address_is_followed_and_recorded() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/talk.mp4":
            return httpx.Response(302, headers={"location": "/cdn/talk.mp4"})
        return httpx.Response(200, content=b"bytes", headers={"content-type": "video/mp4"})

    fetcher = HttpMediaFetcher(client=_client(handler), resolver=_resolver(PUBLIC))
    call = fetcher.fetch(FetchRequest(url="https://media.example.com/talk.mp4"))

    assert call.result.requested_url.endswith("/talk.mp4")
    assert call.result.final_url.endswith("/cdn/talk.mp4")


def test_a_redirect_loop_stops_at_the_hop_limit() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "/again"})

    fetcher = HttpMediaFetcher(client=_client(handler), resolver=_resolver(PUBLIC))

    with pytest.raises(UnsafeUrlError, match="redirects"):
        fetcher.fetch(FetchRequest(url="https://media.example.com/talk.mp4", max_redirects=2))


# =============================================================================
# 3. The byte ceiling
# =============================================================================


def test_a_declared_size_over_the_ceiling_is_refused_before_the_download() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=b"x" * 10,
            headers={"content-type": "video/mp4", "content-length": "999999999"},
        )

    fetcher = HttpMediaFetcher(client=_client(handler), resolver=_resolver(PUBLIC))

    with pytest.raises(ProviderError, match="size ceiling"):
        fetcher.fetch(FetchRequest(url="https://media.example.com/talk.mp4", max_bytes=1024))


def test_a_body_over_the_ceiling_is_refused_even_when_the_header_lied() -> None:
    """The header is a claim; the stream is the fact."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, content=b"x" * 5000, headers={"content-type": "video/mp4", "content-length": "10"}
        )

    fetcher = HttpMediaFetcher(client=_client(handler), resolver=_resolver(PUBLIC))

    with pytest.raises(ProviderError, match="size ceiling"):
        fetcher.fetch(FetchRequest(url="https://media.example.com/talk.mp4", max_bytes=1024))


# =============================================================================
# 4. Only media is ingested
# =============================================================================


def test_an_html_error_page_served_with_status_200_is_refused() -> None:
    fetcher = HttpMediaFetcher(
        client=_client(_media(b"<html>gone</html>", "text/html")), resolver=_resolver(PUBLIC)
    )

    with pytest.raises(ProviderError, match="media type"):
        fetcher.fetch(FetchRequest(url="https://media.example.com/talk.mp4"))


def test_generic_octet_stream_is_not_accepted_by_default() -> None:
    """It is what a misconfigured server sends for everything; accepting it
    would turn the check into a formality."""
    fetcher = HttpMediaFetcher(
        client=_client(_media(b"bytes", "application/octet-stream")), resolver=_resolver(PUBLIC)
    )

    with pytest.raises(ProviderError, match="media type"):
        fetcher.fetch(FetchRequest(url="https://media.example.com/talk.mp4"))


def test_an_empty_body_is_refused() -> None:
    fetcher = HttpMediaFetcher(client=_client(_media(b"", "video/mp4")), resolver=_resolver(PUBLIC))

    with pytest.raises(ProviderError, match="empty"):
        fetcher.fetch(FetchRequest(url="https://media.example.com/talk.mp4"))


def test_a_server_error_is_refused() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, content=b"")

    fetcher = HttpMediaFetcher(client=_client(handler), resolver=_resolver(PUBLIC))

    with pytest.raises(ProviderError, match="refused"):
        fetcher.fetch(FetchRequest(url="https://media.example.com/talk.mp4"))


# =============================================================================
# The request type refuses to be configured into uselessness
# =============================================================================


def test_an_empty_media_type_allowlist_is_refused() -> None:
    with pytest.raises(ValueError, match="accepted_media_types"):
        FetchRequest(url="https://example.com/a.mp4", accepted_media_types=())


def test_a_non_positive_ceiling_is_refused() -> None:
    with pytest.raises(ValueError, match="max_bytes"):
        FetchRequest(url="https://example.com/a.mp4", max_bytes=0)
