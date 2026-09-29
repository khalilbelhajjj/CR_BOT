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
from urllib.parse import urljoin, urlparse, urlsplit, urlunsplit

_STYLE_OR_SCRIPT: Final[re.Pattern[str]] = re.compile(
    r"<(script|style)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL
)
_TAG: Final[re.Pattern[str]] = re.compile(r"<[^>]+>")
#: The one element on a page that means "this page's own content". Taken only
#: when there is exactly one: two of them is a document nobody should guess
#: about, and the furniture removal below handles that case instead.
_MAIN: Final[re.Pattern[str]] = re.compile(
    r"<main\b[^>]*>(.*?)</main\s*>", re.IGNORECASE | re.DOTALL
)
#: The site's furniture: the same words on every page of the site, and never the
#: terms of one offer. ``header`` is in the list because on the pages measured it
#: *is* the top navigation, repeated - a page whose own heading matters keeps it,
#: because a heading lives in the content, not in the banner.
#:
#: ``head`` is here to make the two rules of :func:`readable_text` agree.
#: Rule 1 takes the inside of ``<main>``, which can never contain the document
#: title; rule 2 dropped only the four visible elements, so the same page read
#: by the other branch began with its ``<title>`` - measured on a Content
#: Rewards campaign on 2026-09-29: *"Clips Hablando ... by Carlos Esparraga
#: Clipping | Content Rewards"*, 89 characters of document metadata ending in
#: the site's own name. That is the boilerplate three commits in September were
#: spent trimming off titles, arriving at the parser through the other door -
#: and it is not lost by removing it here, because ``page_title`` reads the
#: title from the raw document and is what the title field is built from.
#:
#: **Ordered ``header`` before ``head``**, and the ``\b`` matters: without it
#: the shorter alternative would claim ``<header>`` and the backreference would
#: then hunt for a ``</head>`` that closes nothing. A page that omits its
#: optional ``</head>`` matches nothing here and keeps its title, which is the
#: old behaviour - noise returning, never content lost.
_FURNITURE: Final[re.Pattern[str]] = re.compile(
    r"<(nav|header|head|footer|aside)\b[^>]*>.*?</\1\s*>", re.IGNORECASE | re.DOTALL
)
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


def readable_text(html: str) -> str:
    """The page's own content as text, with the site's furniture left out.

    **Measured on clipping.net, 2026-09-27, six campaign pages.** The whole page
    stripped to text is 1589-1813 characters, of which about 1340 are the same
    on every page: a top navigation, a mega-menu repeating it, and a footer of
    guides and legal links. The offer itself is 246-474 characters. So five
    sixths of what reached the parser was the site talking about itself - and on
    a page this thin the model's *summary* came back as the navigation, printed
    under a heading the operator had just had the site's name trimmed off.

    Two rules, in order:

    1. **One ``<main>`` means take it.** That element's whole meaning is "this
       page's own content", and a site that marks it is telling us where to read.
       Two of them is ambiguity, and this guesses at nothing: it falls through.
    2. Otherwise **drop the furniture** - ``nav``, ``header``, ``footer``,
       ``aside`` - and keep everything else.

    A ``<main>`` that is there but empty falls through to the second rule rather
    than returning nothing, because an application shell marks a main it never
    fills, and "the page is empty" would then be this function's answer about a
    page that is not.

    Not folded into :func:`strip_html`, and that is the point of the module
    docstring above: that function's output is *stored*, by two ingresses, one of
    which is a mailbox. An email has no navigation to remove and its briefs on
    file were parsed from the old output.
    """
    found = _MAIN.findall(html)
    if len(found) == 1:
        inner = strip_html(found[0])
        if inner:
            return inner
    return strip_html(_FURNITURE.sub(" ", html))


def page_title(html: str, *, url: str = "") -> str:
    """The document's ``<title>``, or an empty string.

    Empty rather than a placeholder: a campaign whose title is unknown should
    reach a human looking unknown, not looking like a campaign called
    "Untitled".

    Given the page's ``url``, the site's own name is trimmed off the end - see
    :func:`without_site_name`. Optional so that a caller with only the bytes
    still gets the raw title rather than an error.
    """
    found = _TITLE.search(html)
    if not found:
        return ""
    title = re.sub(r"\s+", " ", strip_html(found.group(1))).strip()
    return without_site_name(title, url=url) if url else title


#: One trailing ``<separator> <segment>`` at the end of a title. The separators
#: are the ones sites actually use between a page's name and their own: pipe,
#: en and em dash, middot, bullet, and the hyphen with spaces around it. A
#: hyphen *without* spaces is left alone, because that one is inside words.
#: The en dash and em dash here are deliberate and are what the lint rule below
#: is waived for: this is a set of characters *sites actually type*, so the
#: point of it is to hold the ones that look alike rather than to avoid them.
_SEPARATORS: Final[str] = "|–—·•"  # noqa: RUF001 - en/em dash on purpose
#: The spaced hyphen's segment excludes the other separators as well as further
#: hyphens, and that is not tidiness. Without it, a hyphen in the *middle* of a
#: title matched first - the scan runs left to right - and swallowed everything
#: after it, pipes included: "Join Clix & Lacy - TapCap x Clipping Campaign |
#: CLIPPING | CLIPPING" offered "TapCap x Clipping Campaign | CLIPPING |
#: CLIPPING" as its trailing segment, which is not the site's name, so the trim
#: stopped and the boilerplate stayed. Found on the two titles of seventy-nine
#: that the repair pass left alone.
_TITLE_TAIL: Final[re.Pattern[str]] = re.compile(
    rf"\s*[{_SEPARATORS}]\s*([^{_SEPARATORS}]+?)\s*$|\s+-\s+([^-{_SEPARATORS}]+?)\s*$"
)

#: How many trailing site names one title can be asked to shed. Two is what the
#: defect needed and three is slack; a bound exists so that a pathological title
#: cannot turn this into a loop that eats it one segment at a time.
_MAX_SITE_NAME_TAILS: Final[int] = 3


def without_site_name(title: str, *, url: str) -> str:
    """A page title with the site's own name trimmed off the end.

    Every clipping.net campaign reached the board as *"Join Drake Campaign |
    CLIPPING | CLIPPING"* - the site's boilerplate, twice, on the line the
    operator reads first. The site that a campaign came from is already on the
    card, beside the title, so repeating it there says nothing and pushes the
    part that distinguishes one campaign from another off to the left.

    **Only the site's own name, and only at the end.** A trailing segment is
    dropped when it matches the host's registrable name ignoring case, spaces
    and punctuation, so "CLIPPING" goes and "Dear Van Gogh Clip" stays. Nothing
    is dropped from the middle, and the last remaining segment is never taken -
    a title that is *only* the site's name is a poor title but it is the one
    the page gave, and inventing an empty one is worse.
    """
    site = _site_name(url)
    if not site:
        return title

    trimmed = title
    for _ in range(_MAX_SITE_NAME_TAILS):
        found = _TITLE_TAIL.search(trimmed)
        if not found:
            break
        tail = found.group(1) or found.group(2) or ""
        if _squashed(tail) != site:
            break
        head = trimmed[: found.start()].strip()
        if not head:
            break
        trimmed = head
    return trimmed


def _site_name(url: str) -> str:
    """``clipping.net`` and ``www.clipping.net`` alike answer ``clipping``.

    The label before the suffix, which is what a site calls itself in its own
    title bar. Deliberately not a public-suffix lookup: this decides whether to
    delete decoration from a display string, and being wrong about
    ``example.co.uk`` costs a redundant word on a card rather than anything a
    decision rests on.
    """
    host = urlparse(url if "//" in url else f"//{url}").hostname or ""
    labels = [label for label in host.lower().removeprefix("www.").split(".") if label]
    if len(labels) < 2:
        return ""
    return _squashed(labels[-2])


def _squashed(text: str) -> str:
    """Lowercase, letters and digits only - so "CLIPPING" matches "clipping"."""
    return re.sub(r"[^a-z0-9]", "", text.lower())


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


#: Where a brand actually puts the footage and the rules. An allowlist rather
#: than "every link that leaves the site", and the difference matters: a
#: campaign page also links to the platform's own pages, the brand's Instagram
#: and a cookie policy, and putting those on a card would bury the one link the
#: operator needs under six they do not. A host missing from this list costs a
#: link nobody sees - visible on the page, one line to fix - while "every
#: outbound link" costs the card.
#:
#: Matched on the registrable tail, so ``drive.google.com`` and
#: ``www.dropbox.com`` both count and ``drive.google.com.evil.test`` does not.
_MATERIAL_HOSTS: Final[tuple[str, ...]] = (
    "drive.google.com",
    "docs.google.com",
    "dropbox.com",
    "wetransfer.com",
    "we.tl",
    "notion.so",
    "notion.site",
    "mega.nz",
    "onedrive.live.com",
    "1drv.ms",
    "frame.io",
)

#: An anchor and the words inside it. ``.*?`` across newlines because a link
#: whose label sits on its own line is the normal shape of formatted markup.
_ANCHOR: Final[re.Pattern[str]] = re.compile(r"<a\b([^>]*)>(.*?)</a\s*>", re.IGNORECASE | re.DOTALL)

#: The same alternation as :data:`_HREF` without its ``<a`` prefix, for reading
#: an attribute list that has already been cut out of its tag.
_HREF_ATTR: Final[re.Pattern[str]] = re.compile(
    r"""\bhref\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s">]+))""", re.IGNORECASE
)

#: A bare material URL anywhere in the document, for the pages that never put
#: one in an anchor. Bounded by the quote and bracket characters that end a URL
#: inside JSON, and by whitespace and ``<`` for the rest.
_BARE_URL: Final[re.Pattern[str]] = re.compile(r"""https?://[^\s"'<>\\)\]}]+""", re.IGNORECASE)

#: A label long enough to be a paragraph is not a label. The whole anchor is
#: kept as the link; only what is *printed on the card* is bounded.
_MAX_LABEL_CHARS: Final[int] = 80


def material_links(html: str, *, base_url: str) -> tuple[tuple[str, str], ...]:
    """The campaign's reference material, as ``(label, url)`` in page order.

    **The one thing text extraction destroys and nobody can reconstruct.** A
    campaign page says *"Reference materials: Google Drive"* and the words
    survive into the brief; the ``href`` does not, because every ingress here
    stores text. Measured on the campaigns on file 2026-09-29: 80 of 168 briefs
    mention reference material, 31 name Google Drive, and **3** still carry a
    URL - the other 28 kept the words and lost the address. That folder is where
    the brand puts the footage to clip and the rules for clipping it, so losing
    it means the operator has approved a campaign they cannot start.

    Read from the HTML before it becomes text, for that reason, and handed
    around the way ``SiteEntry.facts`` is: **it decides nothing.** No rate, no
    score, no gate reads this. It reaches a human's eyes, labelled as the
    page's own claim about where its materials are.

    **Never fetched by CROS, and that is not an omission.** Consent is recorded
    per host, and a grant to read ``clipping.net`` is not a grant to read a
    Google Drive folder somebody linked from it - nor is the folder's owner the
    platform that gave permission. These links are shown so a person can open
    them. Following one automatically would be the whole consent subsystem
    walked around by way of somebody else's anchor tag.

    Only ``http`` and ``https`` survive, as in :func:`links_in`: the label comes
    off a page nobody here controls, and a ``javascript:`` href rendered into an
    operator's browser is the one way a scraped page could reach back.
    """
    found: list[tuple[str, str]] = []
    seen: set[str] = set()

    for match in _ANCHOR.finditer(html):
        raw = _HREF_ATTR.search(match.group(1))
        if raw is None:
            continue
        href = next((group for group in raw.groups() if group is not None), "").strip()
        if not href:
            continue
        for entity, character in _ENTITIES:
            href = href.replace(entity, character)

        parts = urlsplit(urljoin(base_url, href))
        if parts.scheme not in ("http", "https"):
            continue
        host = (parts.hostname or "").lower()
        if not any(host == known or host.endswith(f".{known}") for known in _MATERIAL_HOSTS):
            continue

        url = urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, ""))
        if url in seen:
            continue
        seen.add(url)
        # Or the host when the anchor is an image: a brand that links its
        # folder from a thumbnail has still linked it.
        # The anchor's own words, whitespace collapsed - not ``_squashed``,
        # which lowercases and drops everything but letters and digits because
        # it exists to *compare* site names. Put through it, "Google Drive"
        # reaches the operator as "googledrive".
        label = " ".join(strip_html(match.group(2)).split())[:_MAX_LABEL_CHARS] or host
        found.append((label, url))

    # Then the rest of the document, for the sites that never render an anchor.
    # A React page streams its own data as JSON inside ``<script>``, and on
    # contentrewards.com the campaign's asset folder is in there as a
    # ``brandAsset`` - on a page whose *anchors* a fetch can also see, but the
    # two are not the same set and the one that matters is whichever the site
    # happens to use. There is no label to take here, so the host stands in.
    for match in _BARE_URL.finditer(html):
        candidate = match.group(0)
        for entity, character in _ENTITIES:
            candidate = candidate.replace(entity, character)
        parts = urlsplit(candidate)
        if parts.scheme not in ("http", "https"):
            continue
        host = (parts.hostname or "").lower()
        if not any(host == known or host.endswith(f".{known}") for known in _MATERIAL_HOSTS):
            continue
        url = urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, ""))
        if url in seen:
            continue
        seen.add(url)
        found.append((host, url))

    return tuple(found)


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
