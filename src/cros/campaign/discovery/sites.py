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

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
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
    #: Whether each campaign has a page of its own worth reading. ``True`` is
    #: the normal case and the better one - the page states the terms, and the
    #: parser reads terms better than a blurb. ``False`` is for the sites whose
    #: listing *is* the brief, where following a link would spend a promised
    #: request to arrive at a login wall.
    reads_detail_pages: ClassVar[bool] = True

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
            logger.warning(
                "site.container_selector_missed",
                site=self.site_id,
                selector=self.selectors.container,
                remediation="the site has probably been redesigned; update its selectors",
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
    "MAX_DESCRIPTION_CHARS",
    "ClippingSiteScraper",
    "SiteEntry",
    "SiteSelectors",
    "clear_registry",
    "isolated_registry",
    "register_site",
    "registered_sites",
    "site",
]
