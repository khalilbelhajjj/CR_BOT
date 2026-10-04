"""Reading a web page as text, through the client that already has the guards.

The discovery ingress needs pages, and the temptation is one line of ``httpx``.
That line would be the only request in CROS that skipped the SSRF validation,
the address pinning, the per-hop redirect revalidation and the byte ceiling that
``HttpMediaFetcher`` exists to provide - and it would skip them on the requests
made against *somebody else's* site, which is the last place to be careless.

So this is an adapter, not a client. It asks the media fetcher for a page with
an HTML allowlist and a much smaller ceiling, and turns the bytes into a string.

**404 is not an error here, and that distinction carries weight.** ``robots.py``
reads a missing ``robots.txt`` as "this site publishes no restrictions" and an
unreadable one as "we do not know, so we do not fetch". Those cannot both be an
exception or both be ``None``, so a 404 comes back as ``None`` and everything
else raises.
"""

from __future__ import annotations

from typing import Final

from cros.core.errors import ProviderError
from cros.core.logging import get_logger
from cros.core.ports.media_fetch import FetchRequest, MediaFetcher

logger = get_logger(__name__)

#: A campaign page is a few tens of kilobytes of HTML. This is generous enough
#: for a listing heavy with markup and small enough that a site serving a video
#: from a page URL does not fill anything.
MAX_PAGE_BYTES: Final[int] = 4 * 1024 * 1024

#: What a page may be. Deliberately narrow: a listing that answers with
#: ``application/json`` is an API, and an API is a different conversation with
#: the platform than the one that produced the consent to read pages.
#:
#: **XML is here for sitemaps, and that is not a widening of the same rule.**
#: A sitemap is the index a site publishes *for crawlers* and names in its own
#: ``robots.txt`` - the most explicitly-offered document on a host, and on sites
#: whose campaign links are drawn by client-side JavaScript it is the only
#: listing a fetch can read at all. JSON stays out for exactly the reason above:
#: nobody publishes an API endpoint by putting it in ``robots.txt``.
PAGE_MEDIA_TYPES: Final[tuple[str, ...]] = (
    "text/html",
    "text/plain",
    # A spreadsheet export answers text/csv, and a sheet named as a campaign's
    # governing document is a text document like any other. Added 2026-10-04,
    # when one of the first mandated reads failed on the media type alone.
    "text/csv",
    "application/xhtml+xml",
    "application/xml",
    "text/xml",
)


class HttpPageReader:
    """``(url, user_agent) -> text``, or ``None`` when the page is not there."""

    def __init__(self, fetcher: MediaFetcher, *, timeout_s: float = 20.0) -> None:
        self._fetcher = fetcher
        self._timeout_s = timeout_s

    def __call__(self, url: str, user_agent: str) -> str | None:
        try:
            call = self._fetcher.fetch(
                FetchRequest(
                    url=url,
                    max_bytes=MAX_PAGE_BYTES,
                    accepted_media_types=PAGE_MEDIA_TYPES,
                    timeout_s=self._timeout_s,
                    user_agent=user_agent,
                )
            )
        except ProviderError as exc:
            if exc.context.get("status") == 404:
                logger.info("page_reader.absent", url=url)
                return None
            raise

        media = call.result
        raw = media.content.read()
        # ``errors="replace"`` rather than a refusal: a page with one bad byte in
        # a footer is still the brief somebody needs to read, and the replacement
        # character is visible to whoever reviews it. The alternative is a
        # campaign missed over an encoding nobody controls.
        return raw.decode(_charset_of(media.content_type), errors="replace")


def _charset_of(content_type: str) -> str:
    """The declared charset, or UTF-8.

    Not chardet and not a guess: a wrong guess produces text that looks right
    and is subtly wrong, which for a brief means a rate with the wrong currency
    symbol in front of it.
    """
    for part in content_type.split(";"):
        key, _, value = part.strip().partition("=")
        if key.lower() == "charset" and value.strip():
            return value.strip().strip('"').lower()
    return "utf-8"
