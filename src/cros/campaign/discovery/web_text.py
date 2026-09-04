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
points at, absolutised against the page's own URL. Whether any of them may be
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
