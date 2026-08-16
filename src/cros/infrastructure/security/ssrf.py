"""SSRF guard for asset ingestion (assessment finding S4).

CROS downloads media from URLs the operator supplies. That makes it an HTTP
client acting on semi-trusted input, which is the classic server-side request
forgery setup: a URL pointing at ``169.254.169.254`` or ``127.0.0.1:5432`` runs
from *inside* the Docker network, where Postgres, Redis and MinIO all live
without external exposure.

Defence, in order:

1. scheme allowlist - ``https`` only, so ``file://``, ``gopher://`` and
   friends never reach a socket;
2. no credentials in the URL, no non-standard port;
3. DNS resolution *before* the request, with every resolved address checked
   against private, loopback, link-local, multicast and reserved ranges.

Step 3 matters because the check has to happen on the resolved address, not the
hostname: an attacker-controlled name resolving to ``127.0.0.1`` passes any
string-based check trivially.

Residual risk, stated plainly: this does not close DNS rebinding, where the
name resolves to a safe address at check time and a private one at connect
time. Closing that requires pinning the validated IP into the connection
itself. The ingestion client at M3 must do exactly that, and
:func:`resolve_and_validate` returns the addresses it verified so that the
client has what it needs to pin them.
"""

from __future__ import annotations

import ipaddress
import socket
from dataclasses import dataclass
from typing import Final
from urllib.parse import urlparse

from cros.core.errors import UnsafeUrlError

ALLOWED_SCHEMES: Final[frozenset[str]] = frozenset({"https"})
ALLOWED_PORTS: Final[frozenset[int]] = frozenset({443})
MAX_URL_LENGTH: Final[int] = 2048

#: Ranges that must never be reachable from a user-supplied URL.
BLOCKED_NETWORKS: Final[tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]] = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),  # CGNAT
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),  # cloud metadata
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.0.0.0/24"),
    ipaddress.ip_network("192.0.2.0/24"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("198.18.0.0/15"),
    ipaddress.ip_network("224.0.0.0/4"),  # multicast
    ipaddress.ip_network("240.0.0.0/4"),  # reserved
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),  # unique local
    ipaddress.ip_network("fe80::/10"),  # link local
    ipaddress.ip_network("ff00::/8"),  # multicast
    ipaddress.ip_network("::ffff:0:0/96"),  # IPv4-mapped IPv6
)


@dataclass(frozen=True, slots=True)
class ValidatedUrl:
    url: str
    host: str
    port: int
    #: Addresses verified as public. An ingestion client should connect to one
    #: of these directly rather than re-resolving the name.
    addresses: tuple[str, ...]


def is_blocked_address(address: str) -> bool:
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return True  # unparseable is not safe
    if parsed.is_private or parsed.is_loopback or parsed.is_link_local:
        return True
    if parsed.is_multicast or parsed.is_reserved or parsed.is_unspecified:
        return True
    return any(parsed in network for network in BLOCKED_NETWORKS)


def validate_url_shape(url: str) -> tuple[str, int]:
    """Validate scheme, credentials, host and port. Returns ``(host, port)``."""
    if not url or len(url) > MAX_URL_LENGTH:
        raise UnsafeUrlError("URL missing or too long", length=len(url or ""))

    parsed = urlparse(url)

    if parsed.scheme not in ALLOWED_SCHEMES:
        raise UnsafeUrlError(
            "URL scheme not allowed", scheme=parsed.scheme, allowed=sorted(ALLOWED_SCHEMES)
        )
    if parsed.username or parsed.password:
        raise UnsafeUrlError("URL must not carry credentials")
    if not parsed.hostname:
        raise UnsafeUrlError("URL has no host")

    port = parsed.port or 443
    if port not in ALLOWED_PORTS:
        raise UnsafeUrlError("URL port not allowed", port=port, allowed=sorted(ALLOWED_PORTS))

    host = parsed.hostname
    # A bare IP literal is checked immediately; a name goes through DNS.
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        if is_blocked_address(str(literal)):
            raise UnsafeUrlError("URL points at a blocked address", host=host)

    return host, port


def resolve_and_validate(url: str, *, resolver: object | None = None) -> ValidatedUrl:
    """Full check: shape, then DNS, then every resolved address.

    ``resolver`` is injectable so tests can exercise the address logic without
    touching real DNS.
    """
    host, port = validate_url_shape(url)

    resolve = resolver if resolver is not None else socket.getaddrinfo
    try:
        infos = resolve(host, port, proto=socket.IPPROTO_TCP)  # type: ignore[operator]
    except OSError as exc:
        raise UnsafeUrlError("DNS resolution failed", host=host, error=str(exc)) from exc

    addresses = tuple({str(info[4][0]) for info in infos})
    if not addresses:
        raise UnsafeUrlError("Host resolved to no addresses", host=host)

    # ALL addresses must be public. One private answer is enough to refuse:
    # a round-robin record could otherwise be used to reach the internal
    # network on a later attempt.
    for address in addresses:
        if is_blocked_address(address):
            raise UnsafeUrlError("Host resolves to a blocked address", host=host, address=address)

    return ValidatedUrl(url=url, host=host, port=port, addresses=addresses)
