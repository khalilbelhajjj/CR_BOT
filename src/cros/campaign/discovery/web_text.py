"""Turning a fetched page into the two things a brief ingress needs.

A listing page is HTML, and what discovery wants out of it is text - because a
brief becomes an LLM prompt - and links, because a listing's whole job is to
point at the campaigns. Nothing here renders anything, and nothing here executes
anything: these are the crudest possible readers, and that is deliberate.

**The strip is the mailbox's, rule for rule.** ``email_source`` has turned HTML
into brief text since M4 by this exact method, and this is that method applied
to a page instead of a message part. It is written out again rather than
imported from there because the two ingresses would then share a function whose
output is *stored*: changing it to suit a listing page would silently change
what a brief arriving by email says, and briefs on file were parsed from the old
output. Two callers, one rule, and a change to either is a change somebody made
on purpose.

Script and style bodies are dropped whole rather than flattened, which is the
one thing a naive tag-stripper gets actively wrong: a minified stylesheet
inlined into a brief is a thousand tokens of noise a model will try to make
sense of.

**Links are read, never followed here.** :func:`links_in` returns what the page
points at, absolutised against the page's own URL, and :func:`locations_in` does
the same for the ``<loc>`` entries of an XML sitemap. Whether any of them may be
fetched is a consent question answered somewhere else, and keeping that
separation is what stops "extract the links" from quietly becoming "crawl".
"""

from __future__ import annotations

import re
from typing import Final
from urllib.parse import urljoin, urlsplit, urlunsplit

_STYLE_OR_SCRIPT: Final[re.Pattern[str]] = re.compile(
    r"<(script|style)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL
)
_TAG: Final[re.Pattern[str]] = re.compile(r"<[^>]+>")
_WHITESPACE: Final[re.Pattern[str]] = re.compile(r"\n{3,}")
_HREF: Final[re.Pattern[str]] = re.compile(
    r"""<a\b[^>]*?\bhref\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s">]+))""", re.IGNORECASE
)
_TITLE: Final[re.Pattern[str]] = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_LOC: Final[re.Pattern[str]] = re.compile(r"<loc\s*>(.*?)</loc\s*>", re.IGNORECASE | re.DOTALL)
#: What tells a sitemap from a page. Both root elements are checked because a
#: ``<sitemapindex>`` is a listing of listings: its entries will not match a
#: campaign pattern and are therefore dropped by the same filter that keeps the
#: furniture out of an HTML listing, with no special case needed.
_SITEMAP_ROOT: Final[re.Pattern[str]] = re.compile(r"<(urlset|sitemapindex)\b", re.IGNORECASE)

#: How far into a document :func:`is_sitemap` looks for a root element. An XML
#: declaration, a comment and a namespace-heavy opening tag all fit well inside
#: this; prose that happens to quote ``<urlset`` does not get to masquerade.
_SITEMAP_SNIFF_CHARS: Final[int] = 2048

_ENTITIES: Final[tuple[tuple[str, str], ...]] = (
    ("&nbsp;", " "),
    ("&amp;", "&"),
    ("&lt;", "<"),
    ("&gt;", ">"),
    ("&quot;", '"'),
    ("&#39;", "'"),
)


def strip_html(html: str) -> str:
    """Tags out, text left.

    Deliberately crude, and safe because of where the result goes: it becomes
    text for a parser and is never rendered anywhere.
    """
    without_code = _STYLE_OR_SCRIPT.sub(" ", html)
    text = _TAG.sub(" ", without_code)
    for entity, character in _ENTITIES:
        text = text.replace(entity, character)
    return _WHITESPACE.sub("\n", re.sub(r"[ \t]{2,}", " ", text)).strip()


def page_title(html: str) -> str:
    """The document's ``<title>``, or an empty string.

    Empty rather than a placeholder: a campaign whose title is unknown should
    reach a human looking unknown, not looking like a campaign called
    "Untitled".
    """
    found = _TITLE.search(html)
    if not found:
        return ""
    title = strip_html(found.group(1))
    return re.sub(r"\s+", " ", title).strip()


def links_in(html: str, *, base_url: str) -> tuple[str, ...]:
    """Every ``href`` on the page, absolutised, de-duplicated, in page order.

    Fragments are dropped and a link that differs from another only by its
    fragment is the same link: ``#pricing`` names a place on a page, not a page,
    and following both would fetch one document twice under the rate limit
    somebody was promised.

    Only ``http`` and ``https`` survive. ``mailto:``, ``javascript:`` and the
    rest are not pages, and dropping them here means nothing downstream has to
    know they exist.
    """
    seen: list[str] = []
    for match in _HREF.finditer(html):
        raw = next(group for group in match.groups() if group is not None).strip()
        if not raw:
            continue
        for entity, character in _ENTITIES:
            raw = raw.replace(entity, character)
        absolute = urljoin(base_url, raw)
        parts = urlsplit(absolute)
        if parts.scheme not in ("http", "https"):
            continue
        without_fragment = urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, ""))
        if without_fragment not in seen:
            seen.append(without_fragment)
    return tuple(seen)


def listing_links(document: str, *, base_url: str) -> tuple[str, ...]:
    """What a listing points at, whichever kind of listing it is.

    The one place the choice between :func:`links_in` and :func:`locations_in`
    is made. It exists because it was made in two places once: ``_sweep`` and
    the ``--check`` that is supposed to *preview* a sweep, and the day only one
    of them learned about sitemaps, ``--check`` began reporting zero links for
    a listing a sweep would have read forty campaigns from. A preview that
    disagrees with the thing it previews is worse than no preview.
    """
    if is_sitemap(document):
        return locations_in(document, base_url=base_url)
    return links_in(document, base_url=base_url)


def is_sitemap(document: str) -> bool:
    """Whether this listing is an XML sitemap rather than an HTML page.

    Decided on the root element and not on the URL's extension, because the
    extension is a convention and the element is the document saying what it is.
    Only the first part of the document is examined: a page that mentions
    ``<urlset`` in its body a hundred kilobytes down is prose about sitemaps.
    """
    return _SITEMAP_ROOT.search(document[:_SITEMAP_SNIFF_CHARS]) is not None


def locations_in(sitemap: str, *, base_url: str) -> tuple[str, ...]:
    """Every ``<loc>`` in a sitemap, by the same rules as :func:`links_in`.

    **Why this exists as a second function rather than a wider regex.** A
    sitemap is the index a site publishes *for machines* - which makes it the
    politest listing there is to read, and on the sites this was written against
    it is the only one that works, because their campaign pages are linked by
    client-side JavaScript and a fetched page carries no ``href`` to them at
    all. But letting one extractor match both would mean an HTML page
    containing the text ``<loc>`` yields links from it, and a listing that finds
    links nobody can see on the page is the kind of surprise this subsystem is
    built to avoid. The document says which it is; :func:`is_sitemap` asks.
    """
    seen: list[str] = []
    for match in _LOC.finditer(sitemap):
        raw = match.group(1).strip()
        if not raw:
            continue
        for entity, character in _ENTITIES:
            raw = raw.replace(entity, character)
        absolute = urljoin(base_url, raw)
        parts = urlsplit(absolute)
        if parts.scheme not in ("http", "https"):
            continue
        without_fragment = urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, ""))
        if without_fragment not in seen:
            seen.append(without_fragment)
    return tuple(seen)
