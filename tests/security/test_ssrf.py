"""SSRF guard tests (SPEC 35: security tests).

CROS downloads media from operator-supplied URLs while running inside a Docker
network where Postgres, Redis and MinIO are reachable and unexposed. These
tests pin down that the guard refuses to be used as a proxy into that network.
"""

from __future__ import annotations

import socket

import pytest

from cros.core.errors import UnsafeUrlError
from cros.infrastructure.security.ssrf import (
    is_blocked_address,
    resolve_and_validate,
    validate_url_shape,
)

pytestmark = [pytest.mark.security, pytest.mark.unit]


def fake_resolver(address: str):
    """Build a getaddrinfo stand-in that always resolves to ``address``."""

    def _resolve(host: str, port: int, **_kwargs: object) -> list[tuple]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))]

    return _resolve


# --- scheme and shape -------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com/video.mp4",
        "file:///etc/passwd",
        "ftp://example.com/video.mp4",
        "gopher://example.com/",
        "data:text/plain;base64,SGVsbG8=",
    ],
)
def test_non_https_schemes_are_refused(url: str) -> None:
    with pytest.raises(UnsafeUrlError):
        validate_url_shape(url)


def test_credentials_in_url_are_refused() -> None:
    with pytest.raises(UnsafeUrlError, match="credentials"):
        validate_url_shape("https://user:pass@example.com/video.mp4")


def test_non_standard_port_is_refused() -> None:
    """Blocks the direct route to internal services on their own ports."""
    with pytest.raises(UnsafeUrlError, match="port"):
        validate_url_shape("https://example.com:5432/")


def test_overlong_url_is_refused() -> None:
    with pytest.raises(UnsafeUrlError):
        validate_url_shape("https://example.com/" + "a" * 3000)


def test_valid_url_passes_shape_check() -> None:
    host, port = validate_url_shape("https://cdn.example.com/clip.mp4")
    assert (host, port) == ("cdn.example.com", 443)


# --- address classification -------------------------------------------------


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "127.1.2.3",
        "10.0.0.5",
        "172.16.4.4",
        "192.168.1.1",
        "169.254.169.254",  # cloud metadata endpoint
        "0.0.0.0",  # noqa: S104 - an address under test, not a bind target
        "100.64.1.1",  # CGNAT
        "224.0.0.1",  # multicast
        "::1",
        "fe80::1",
        "fc00::1",
        "not-an-ip",
    ],
)
def test_internal_and_invalid_addresses_are_blocked(address: str) -> None:
    assert is_blocked_address(address)


@pytest.mark.parametrize(
    "address",
    ["93.184.216.34", "8.8.8.8", "2606:2800:220:1:248:1893:25c8:1946"],
)
def test_public_addresses_are_allowed(address: str) -> None:
    assert not is_blocked_address(address)


# --- literal hosts ----------------------------------------------------------


def test_ip_literal_pointing_inward_is_refused() -> None:
    with pytest.raises(UnsafeUrlError, match="blocked address"):
        validate_url_shape("https://169.254.169.254/latest/meta-data/")


# --- DNS resolution ---------------------------------------------------------


def test_hostname_resolving_to_loopback_is_refused() -> None:
    """The whole reason the check runs on the resolved address.

    A hostname the operator controls can point at 127.0.0.1; a string-based
    check would wave it straight through.
    """
    with pytest.raises(UnsafeUrlError, match="blocked address"):
        resolve_and_validate(
            "https://evil.example.com/clip.mp4", resolver=fake_resolver("127.0.0.1")
        )


def test_hostname_resolving_to_metadata_endpoint_is_refused() -> None:
    with pytest.raises(UnsafeUrlError):
        resolve_and_validate(
            "https://metadata.example.com/", resolver=fake_resolver("169.254.169.254")
        )


def test_public_host_passes_and_returns_pinned_addresses() -> None:
    """The verified addresses come back so the client can pin them.

    Re-resolving at connect time is what leaves DNS rebinding open; the guard
    hands over what it checked so the caller does not have to ask again.
    """
    result = resolve_and_validate(
        "https://cdn.example.com/clip.mp4", resolver=fake_resolver("93.184.216.34")
    )
    assert result.addresses == ("93.184.216.34",)
    assert result.host == "cdn.example.com"
    assert result.port == 443


def test_mixed_resolution_is_refused() -> None:
    """One private answer among several is enough to refuse.

    A round-robin record could otherwise be used to reach the internal network
    on a later attempt.
    """

    def _mixed(host: str, port: int, **_kwargs: object) -> list[tuple]:
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.7", port)),
        ]

    with pytest.raises(UnsafeUrlError):
        resolve_and_validate("https://cdn.example.com/clip.mp4", resolver=_mixed)


def test_dns_failure_is_refused_not_ignored() -> None:
    def _fail(host: str, port: int, **_kwargs: object) -> list[tuple]:
        raise OSError("NXDOMAIN")

    with pytest.raises(UnsafeUrlError, match="DNS"):
        resolve_and_validate("https://missing.example.com/", resolver=_fail)
