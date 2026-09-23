"""One clipping site, declared rather than coded (the aggregator registry).

Adding a site is a subclass with a URL and four CSS selectors:

    @register_site
    class Whop(ClippingSiteScraper):
        site_id = "whop"
        display_name = "Whop"
        listing_url = "https://whop.com/discover/content-rewards/"
        selectors = SiteSelectors(
            container="div[data-testid='campaign-card']",
            title="h3",
            link="a[href]",
            description="p.description",
        )

Nothing else. No fetching, no consent, no rate limit, no ingestion - a scraper
in this module is a *description of a page's shape* and holds no I/O at all,
which is why it can be written from a browser's inspector and tested against a
saved HTML file with no network in sight. ``site_source.py`` is what reads.

**What the selectors are for, and the one thing they are not for.** They find
*candidates*: which blocks on the listing are campaigns, what each one is
called, where each one links, and the blurb beside it. They are deliberately
not used to extract the payout, the platforms, the deadline or any other term -
those come from the brief parser reading the campaign's own page, as they do
for every other ingress.

That line is where this module earns its keep. A per-site selector for the rate
would work on the day it was written and would then rot into a *wrong* rate the
first time a site moved its markup - and a wrong rate does not fail, it gets
scored, ranked and recommended. ``listing_source.py`` made the same call for
the same reason and said so in its docstring; this registry narrows the blast
radius of a layout change to "we stopped finding campaigns", which is visible
in ``/sources`` the same day, instead of "we found campaigns at invented
prices".

**A selector that matches nothing is reported, not raised.** Sites redesign
without telling anybody, and the honest outcome is a site that yields nothing
and says which selector missed - not a sweep that dies on its first bad host.

**bs4 here, regex in ``web_text.py``, and that is not an inconsistency.**
``web_text`` turns a page into the *stored* brief, and its docstring explains
why that transformation is written out by hand: changing it would change what
briefs already on file say. Nothing here produces stored text. These selectors
pick elements out of a listing, which is exactly what a CSS engine is for and
exactly what a regex should never be asked to do.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import ClassVar, Final
from urllib.parse import urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup
from bs4.element import Tag

from cros.core.errors import CrosError
from cros.core.logging import get_logger

logger = get_logger(__name__)

#: The parser bs4 uses. ``html.parser`` is the standard library's, so there is
#: no second native dependency in the image and no "works on my machine"
#: difference between a developer's lxml and the container's absence of one.
_PARSER: Final[str] = "html.parser"

#: How much of a listing blurb travels into the brief. Enough to carry an
#: offer's terms, short enough that forty of them are not a prompt nobody can
#: afford. The full campaign page, where there is one, is not clipped by this.
MAX_DESCRIPTION_CHARS: Final[int] = 2_000

#: How far into a campaign page's text the chrome that precedes a brief can
#: still be. A nav bar, a "Sign in" link and a framework artefact all sit in
#: the first line or two; the same words further down are the brief talking.
BRIEF_CHROME_CHARS: Final[int] = 300

#: Below this many characters a trim has not removed furniture, it has removed
#: the offer. The trim is then abandoned and the page is stored whole. The same
#: floor ``site_source`` uses to decide a brief is a brief at all, so a trimmed
#: brief that survives this is one that ingress would also have accepted.
MIN_TRIMMED_CHARS: Final[int] = 200


#: Path prefixes an application shell links to and a rendered page also does:
#: bundles, chunks and static assets. Present in their hundreds on a document
#: that has not run its JavaScript, and never a campaign.
_ASSET_PREFIXES: Final[tuple[str, ...]] = ("/_", "/static/", "/assets/")

#: Below this many characters a document is too small for the question to mean
#: anything - a 404 stub, an error page, a redirect body. The shell of a real
#: site is hundreds of kilobytes of script tags.
_SHELL_MIN_CHARS: Final[int] = 50_000

#: A rendered listing links to its campaigns. This many content links is fewer
#: than any listing has and more than a shell's header and footer manage.
_SHELL_MAX_LINKS: Final[int] = 8


#: How a Next.js app streams its own data to itself: a sequence of
#: ``self.__next_f.push([1,"<a JS string literal>"])`` calls in the document.
_FLIGHT_CHUNK = re.compile(r'self\.__next_f\.push\(\[1,\s*("(?:[^"\\]|\\.)*")\]\)', re.S)


def flight_payload(html: str) -> str:
    """The data a React server-components page streams inside its own scripts.

    **Why a regex is right here and wrong twenty lines down.** The module
    docstring says selectors pick elements and regex never touches markup, and
    that still holds: this does not read markup. The body of a ``<script>`` is
    not a document, it is a JavaScript string literal, and no CSS engine can
    reach inside one. What comes back is unescaped *data*, handed to a site's
    own :meth:`ClippingSiteScraper.entries` to read - it is never stored, never
    shown, and never becomes a brief.

    **And it does not widen what the selectors are allowed to say.** A payload
    carries a campaign's rate, its budget and its remaining pool, and reading
    any of them here would be the exact mistake the module exists to prevent -
    a per-site extraction of terms that rots into a *wrong* rate the day the
    site changes a field name. A site reading this takes what a listing is for:
    which campaigns exist, and where each one lives. The terms still come from
    the campaign's own page, through the same parser as every other ingress.

    Each chunk is a JSON-compatible string literal, so it is decoded as one
    rather than by ``unicode_escape`` - which mangles every non-ASCII title a
    French or Japanese campaign has. A chunk that will not decode is dropped
    instead of failing the page: a listing that streams ten chunks and garbles
    one is still nine chunks of campaigns.

    Returns an empty string for a document that streams nothing, which is every
    page that is not this kind of app - including the application shells
    :func:`looks_client_rendered` is about.
    """
    decoded: list[str] = []
    for match in _FLIGHT_CHUNK.finditer(html):
        try:
            decoded.append(json.loads(match.group(1)))
        except ValueError:  # pragma: no cover - a truncated or exotic chunk
            continue
    return "".join(decoded)


def json_objects_with(payload: str, key: str) -> tuple[dict[str, object], ...]:
    """Every JSON object in ``payload`` that has ``key``, however deeply nested.

    A streamed payload is not one JSON document. It is a run of values with
    framing between them, and the objects worth having sit several levels down
    inside whichever of them happens to hold the list. So this decodes what it
    can and then walks what it decoded, rather than trying to describe the
    shape - a shape that belongs to somebody else's framework and changes with
    their next release.

    **Decoded, not pattern-matched, and that is the point.** The alternative is
    a regex over the payload, which is how a title ends up paired with the
    neighbour's id: a brace inside a description, an escaped quote in a brand
    name, and the match silently spans two campaigns. ``json.JSONDecoder``
    knows where an object ends. Anything that will not decode is stepped over,
    because a payload with one malformed value in it still has the rest.

    ``key`` is the marker that says "this object is the kind I mean" - a field
    only the objects of interest carry. Order is the payload's own, which is
    the order the site chose to show them in.
    """
    decoder = json.JSONDecoder()
    found: list[dict[str, object]] = []
    index = 0
    length = len(payload)
    while index < length:
        if payload[index] not in "{[":
            index += 1
            continue
        try:
            value, end = decoder.raw_decode(payload, index)
        except ValueError:
            index += 1
            continue
        _collect_objects_with(value, key, found)
        index = max(end, index + 1)
    return tuple(found)


def _collect_objects_with(value: object, key: str, found: list[dict[str, object]]) -> None:
    """Depth-first, parents before children, so a listing keeps its order."""
    if isinstance(value, dict):
        if key in value:
            found.append(value)
        for nested in value.values():
            _collect_objects_with(nested, key, found)
    elif isinstance(value, list):
        for nested in value:
            _collect_objects_with(nested, key, found)


def looks_client_rendered(html: str) -> bool:
    """Whether this document appears to be an application shell.

    **What this is for, and what it must never be used for.** It words a
    warning. When a site's container selector matches nothing, the repair is
    "update the selectors" if the site was redesigned and "this cannot be read
    by a fetch at all" if the site went client-side, and those are different
    conversations - one with an inspector, one with the operator about whether
    a renderer is worth having. Nothing *decides* on this answer: a site is
    skipped only on the declared :attr:`ClippingSiteScraper.needs_javascript`,
    which a person set after looking. A heuristic that could silence a site on
    its own would eventually silence one that was merely having a bad day.

    The signal is the one that is hard to fake in either direction: a large
    document whose every link goes to a bundle. Whop's content-rewards listing
    read 1,042,075 characters on 2026-09-19 with zero links that were not
    ``/_web/`` or ``/_static/``; a listing that renders server-side cannot look
    like that, because its campaigns *are* links.
    """
    if len(html) < _SHELL_MIN_CHARS:
        return False
    soup = BeautifulSoup(html, _PARSER)
    content_links = 0
    for tag in soup.find_all("a", href=True):
        href = tag.get("href")
        if isinstance(href, list):  # pragma: no cover - bs4 multi-valued attr
            href = href[0] if href else ""
        href = str(href or "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        path = urlsplit(href).path or "/"
        if path.startswith(_ASSET_PREFIXES):
            continue
        content_links += 1
        if content_links > _SHELL_MAX_LINKS:
            return False
    return True


@dataclass(frozen=True, slots=True)
class SiteSelectors:
    """Where the four facts live on one site's listing page.

    ``container`` is the repeating block - a card, a row, a ``<li>``. The other
    three are searched *inside* it, which is what makes a card whose link is
    missing one skipped card rather than a title paired with the neighbour's
    URL. That failure is quiet and expensive: it produces a campaign whose
    brief is somebody else's.
    """

    #: The repeating element, one per campaign.
    container: str
    #: The campaign's name, inside the container.
    title: str
    #: The link to the campaign, inside the container. Its ``href`` is read.
    link: str
    #: The blurb, inside the container. Optional - plenty of listings show a
    #: title and a rate and nothing else, and an empty string is honest where
    #: a guess would not be.
    description: str = ""

    def __post_init__(self) -> None:
        for name in ("container", "title", "link"):
            if not str(getattr(self, name)).strip():
                raise ValueError(
                    f"SiteSelectors.{name} is required: a site whose campaigns cannot "
                    "be located, named and linked is not a site this can read"
                )


@dataclass(frozen=True, slots=True)
class SiteEntry:
    """One campaign as the *listing* describes it, before anything is fetched.

    Not a :class:`~cros.core.ports.campaign_source.RawCampaign`: this is a
    candidate. It becomes a campaign in ``site_source.py``, after the detail
    page has been read under consent - or, for a site that publishes its whole
    offer on the listing, after the blurb has been accepted as the brief.
    """

    site_id: str
    #: Always absolute, resolved against the listing's own URL.
    url: str
    title: str
    description: str = ""
    #: **What the listing says, in its own words, decided upon by nothing.**
    #:
    #: A board prints the figures that decide whether a campaign is worth the
    #: work - the rate, how much of the pool is gone, which platforms, whether
    #: the brand is verified - and until now a sweep threw all of it away,
    #: because the rule at the top of this module is that a selector must never
    #: state a campaign's terms. That rule stands and this does not weaken it:
    #: nothing here reaches a ``RulesSpec``, a score or a payout. It reaches a
    #: human's eyes, labelled as the listing's claim, so twenty-five campaigns
    #: can be triaged from a phone without paying to parse one of them.
    #:
    #: Strings, deliberately: the moment one of these is a Decimal somebody
    #: will do arithmetic on it, and arithmetic on a scraped number is the
    #: thing that gets a wrong rate scored and recommended.
    facts: Mapping[str, str] = field(default_factory=dict)

    @property
    def has_brief(self) -> bool:
        """Whether the blurb alone could stand in for a brief."""
        return bool(self.description.strip())


class ClippingSiteScraper:
    """One site's listing, as a declaration.

    Subclass, set five class attributes, register it. Override a method only
    when a site genuinely does something no selector expresses - a title in an
    attribute, a link built from a data id - and override the smallest one.
    """

    #: Stable, short, lower-case. It ends up inside ``campaigns.source`` as
    #: ``site:<site_id>``, so changing it re-discovers every campaign from this
    #: platform as new. Choose it once.
    site_id: ClassVar[str] = ""
    #: What a human calls this site. Shown on the Telegram alert, and nowhere
    #: used to decide anything.
    display_name: ClassVar[str] = ""
    listing_url: ClassVar[str] = ""
    selectors: ClassVar[SiteSelectors]
    #: The most candidates one sweep will take from this site. Per site rather
    #: than global, because the rate limit that bounds it is per host.
    max_campaigns: ClassVar[int] = 25
    #: Whether a plain fetch can see this listing at all. ``True`` says the
    #: campaigns are drawn by JavaScript after the document loads, so what a
    #: fetch receives is the application shell and the selectors below describe
    #: markup that only ever exists in a browser.
    #:
    #: **Declared, not inferred**, for the reason ``overrides_robots`` is: the
    #: alternative is guessing from an empty result, and an empty result is
    #: also what a redesign and a quiet market look like. Somebody looked at
    #: the bytes and wrote down what they saw, with the date, in the catalogue.
    #:
    #: A site declared this way is skipped **before** its request is spent.
    #: That is not tidiness: the request is drawn against a rate limit this
    #: project promised a platform in writing, and spending one to arrive at an
    #: empty shell is spending somebody else's goodwill on a known outcome.
    needs_javascript: ClassVar[bool] = False
    #: The figures this site prints beside a campaign, in the order it prints
    #: them - labels only, matching the keys of :attr:`SiteEntry.facts`.
    #:
    #: Declared rather than inferred for one reason: a campaign row written
    #: before 2026-09-21 stored those figures as ``listing.<label>`` keys in a
    #: ``jsonb`` column, and Postgres re-sorts an object's keys. The order a
    #: board chose - rate first, because that is what a person looks for - is
    #: unrecoverable from such a row unless the site still says what it was.
    #: This is the site still saying it. Empty is fine: the figures are then
    #: read in whatever order they come back, which is what happened before.
    fact_labels: ClassVar[tuple[str, ...]] = ()
    #: Whether each campaign has a page of its own worth reading. ``True`` is
    #: the normal case and the better one - the page states the terms, and the
    #: parser reads terms better than a blurb. ``False`` is for the sites whose
    #: listing *is* the brief, where following a link would spend a promised
    #: request to arrive at a login wall.
    reads_detail_pages: ClassVar[bool] = True
    #: Where a campaign's own page stops being its brief. The first of these
    #: found in the page's text, and everything after it, is dropped.
    #:
    #: **Measured, not guessed.** On contentrewards.com, 2026-09-23, every one
    #: of the 59 campaigns then stored ended with a leaderboard - "Top clippers
    #: ... Rank 1 / 72 Samuel Sanchez $350.94" - and a views chart's axis
    #: labels. Handed to the parser, that is other people's earnings presented
    #: as terms of the offer, and the model does the only honest thing with it:
    #: it cannot parse it, so it records it as a clause it could not parse,
    #: which sends the campaign to ``REVIEW_REQUIRED`` and asks the operator to
    #: rule on a scoreboard. **41% of every unparsed clause in the database on
    #: that date was page furniture of this kind** - 48 of 116.
    #:
    #: Literal text rather than a CSS selector, deliberately: these pages are
    #: Tailwind utility classes all the way down, so the only stable handle the
    #: site offers is the heading a person reads. A landmark that is no longer
    #: printed trims nothing and the brief is stored whole, which is the old
    #: behaviour - the failure mode is noise returning, never a brief lost.
    brief_ends_at: ClassVar[tuple[str, ...]] = ()
    #: Chrome the page prints *before* the brief - a nav bar, a sign-in link,
    #: a framework artefact. The last of these found within
    #: :data:`BRIEF_CHROME_CHARS` of the start is dropped along with everything
    #: before it.
    #:
    #: Bounded to the top of the page because these are ordinary words: a brief
    #: that says "sign in to the portal" halfway down is stating a term, and
    #: cutting the page there would throw the offer away to remove a nav bar.
    brief_starts_after: ClassVar[tuple[str, ...]] = ()

    def __init_subclass__(cls, **kwargs: object) -> None:
        """Refuse an incomplete declaration at import, not at the first sweep.

        A site missing its URL fails here, in a stack trace naming the class,
        rather than at 3am as a sweep that quietly found nothing.
        """
        super().__init_subclass__(**kwargs)
        if not cls.site_id.strip():
            raise ValueError(f"{cls.__name__} must declare a site_id")
        if not cls.listing_url.startswith("https://"):
            raise ValueError(
                f"{cls.__name__}.listing_url must be an https URL, got "
                f"{cls.listing_url!r}. Only https is read automatically."
            )
        if getattr(cls, "selectors", None) is None:
            raise ValueError(f"{cls.__name__} must declare selectors")
        if cls.max_campaigns < 1:
            raise ValueError(f"{cls.__name__}.max_campaigns must be at least 1")

    # --- What the site is ---------------------------------------------------

    @property
    def domain(self) -> str:
        """The host consent has to have been recorded against."""
        return (urlsplit(self.listing_url).hostname or "").lower()

    @property
    def name(self) -> str:
        return self.display_name or self.site_id

    # --- Reading one listing ------------------------------------------------

    def entries(self, html: str, *, base_url: str | None = None) -> tuple[SiteEntry, ...]:
        """Every campaign candidate on this listing page.

        Pure: HTML in, values out, no network. A site that has moved its markup
        returns an empty tuple and logs which selector matched nothing, because
        "the container selector found 0 blocks" and "the containers are there
        but none of them has a link" are different repairs.
        """
        soup = BeautifulSoup(html, _PARSER)
        blocks = soup.select(self.selectors.container)
        if not blocks:
            shell = looks_client_rendered(html)
            logger.warning(
                "site.container_selector_missed",
                site=self.site_id,
                selector=self.selectors.container,
                chars=len(html),
                looks_client_rendered=shell,
                remediation=(
                    "this listing appears to be drawn by JavaScript - a fetch can "
                    "never read it; set needs_javascript on the declaration and say "
                    "in the catalogue what was seen"
                    if shell
                    else "the site has probably been redesigned; update its selectors"
                ),
            )
            return ()

        resolved_base = base_url or self.listing_url
        found: list[SiteEntry] = []
        seen: set[str] = set()
        skipped = 0
        for block in blocks:
            entry = self._entry_from(block, base_url=resolved_base)
            if entry is None:
                skipped += 1
                continue
            if entry.url in seen:
                # A card whose title and image both link to the campaign is one
                # campaign. De-duplicated here so the ceiling below counts
                # campaigns rather than anchors.
                continue
            seen.add(entry.url)
            found.append(entry)
            if len(found) >= self.max_campaigns:
                break

        logger.info(
            "site.listing_read",
            site=self.site_id,
            blocks=len(blocks),
            candidates=len(found),
            unusable=skipped,
            ceiling=self.max_campaigns,
        )
        return tuple(found)

    def _entry_from(self, block: Tag, *, base_url: str) -> SiteEntry | None:
        href = self.extract_link(block)
        title = self.extract_title(block)
        if not href or not title:
            return None

        absolute = urljoin(base_url, href)
        parts = urlsplit(absolute)
        if parts.scheme != "https":
            # Not a refusal worth a warning: a listing links to ``mailto:`` and
            # ``javascript:`` as a matter of course. http is dropped too - only
            # https is read automatically, and a grant cannot widen that.
            return None
        # Fragments dropped: ``#terms`` names a place on a page, not a page, and
        # following both spends a promised request twice on one document.
        without_fragment = urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, ""))

        entry = SiteEntry(
            site_id=self.site_id,
            url=without_fragment,
            title=" ".join(title.split()),
            description=self.extract_description(block)[:MAX_DESCRIPTION_CHARS],
        )
        return entry if self.accepts(entry) else None

    # --- The four hooks, smallest first -------------------------------------

    def extract_title(self, block: Tag) -> str:
        found = block.select_one(self.selectors.title)
        return found.get_text(" ", strip=True) if found is not None else ""

    def extract_link(self, block: Tag) -> str:
        found = block.select_one(self.selectors.link)
        if found is None:
            return ""
        href = found.get("href")
        if isinstance(href, list):  # pragma: no cover - bs4 multi-valued attr
            href = href[0] if href else ""
        return str(href or "").strip()

    def extract_description(self, block: Tag) -> str:
        if not self.selectors.description:
            return ""
        found = block.select_one(self.selectors.description)
        return found.get_text(" ", strip=True) if found is not None else ""

    def brief_from(self, text: str) -> str:
        """The brief inside a campaign page's text, with the page's own furniture off.

        Applies :attr:`brief_starts_after` and :attr:`brief_ends_at`. Declaring
        neither leaves the text exactly as it arrived, which is what every site
        did before this hook existed.

        Trims nothing when the result would be shorter than
        :data:`MIN_TRIMMED_CHARS`. A landmark that has drifted into the middle
        of a brief would otherwise take the offer with it, and a brief that
        arrives as a sentence is far worse than one that arrives with a
        scoreboard stapled to the end: the scoreboard costs a person one glance,
        and the missing half costs them the terms.
        """
        trimmed = text
        for landmark in self.brief_starts_after:
            found = trimmed.find(landmark)
            if 0 <= found < BRIEF_CHROME_CHARS:
                trimmed = trimmed[found + len(landmark) :]
        for landmark in self.brief_ends_at:
            found = trimmed.find(landmark)
            if found >= 0:
                trimmed = trimmed[:found]
        trimmed = trimmed.strip()
        if len(trimmed) < MIN_TRIMMED_CHARS:
            logger.info(
                "site.brief_trim_refused",
                site=self.site_id,
                chars_before=len(text),
                chars_after=len(trimmed),
                remediation=(
                    "a landmark matched inside the brief itself; the page is stored "
                    "whole - check this site's brief_ends_at against a real page"
                ),
            )
            return text.strip()
        return trimmed

    def accepts(self, entry: SiteEntry) -> bool:
        """Whether this candidate is worth a request. Default: all of them.

        The hook a site overrides to drop its own furniture - an "ended"
        badge, a card that is really an advert for the platform itself. Cheap
        to get right and expensive to skip: every candidate accepted here costs
        one request against a rate somebody promised, and later a paid parse.
        """
        return True


# =============================================================================
# The registry
# =============================================================================

_REGISTRY: dict[str, ClippingSiteScraper] = {}


def register_site(cls: type[ClippingSiteScraper]) -> type[ClippingSiteScraper]:
    """Class decorator. One instance per site, built at import.

    Instances rather than classes, because a scraper holds no state and the
    sweep wants an object to call. Registering the same ``site_id`` twice is a
    refusal rather than a silent replacement: two declarations of one site is a
    copy-paste that would otherwise mean one of them is never read, and which
    one depends on import order.
    """
    scraper = cls()
    existing = _REGISTRY.get(scraper.site_id)
    if existing is not None and type(existing) is not cls:
        raise CrosError(
            f"Two scrapers both claim site_id {scraper.site_id!r}",
            first=type(existing).__name__,
            second=cls.__name__,
            remediation="give one of them a different site_id",
        )
    _REGISTRY[scraper.site_id] = scraper
    return cls


def registered_sites() -> tuple[ClippingSiteScraper, ...]:
    """Every declared site, in a stable order."""
    return tuple(_REGISTRY[key] for key in sorted(_REGISTRY))


def site(site_id: str) -> ClippingSiteScraper:
    scraper = _REGISTRY.get(site_id)
    if scraper is None:
        raise CrosError(
            f"No clipping site is registered as {site_id!r}",
            known=", ".join(sorted(_REGISTRY)) or "(none)",
        )
    return scraper


def clear_registry() -> None:
    """Empty the registry. For tests, which declare their own sites."""
    _REGISTRY.clear()


@contextmanager
def isolated_registry() -> Iterator[None]:
    """An empty registry for the body, and the real one back afterwards.

    The reason this exists rather than a bare :func:`clear_registry` in a test:
    the catalogue is populated once, at import, by a module-level side effect.
    A test that cleared the registry and declared its own sites would leave it
    *empty* for every test that ran after it in the same process - and the
    failure would land somewhere else entirely, in a file nobody had touched.
    """
    saved = dict(_REGISTRY)
    _REGISTRY.clear()
    try:
        yield
    finally:
        _REGISTRY.clear()
        _REGISTRY.update(saved)


__all__ = [
    "BRIEF_CHROME_CHARS",
    "MAX_DESCRIPTION_CHARS",
    "MIN_TRIMMED_CHARS",
    "ClippingSiteScraper",
    "SiteEntry",
    "SiteSelectors",
    "clear_registry",
    "flight_payload",
    "isolated_registry",
    "json_objects_with",
    "looks_client_rendered",
    "register_site",
    "registered_sites",
    "site",
]
