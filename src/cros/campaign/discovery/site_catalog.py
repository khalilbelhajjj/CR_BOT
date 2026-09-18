"""The clipping sites CROS knows about.

This is the file that grows. Everything needed to add a platform is here, in
one block per site, and nothing else in the codebase has to change.

**Every selector below is a guess until somebody checks it.** They were written
without the live markup in front of them, and a site's DOM is not something to
take on faith from a source file. Check one before recording a grant for it:

    python -m cros.cli.sites --check whop

which fetches the listing under the grant, runs the site's own selectors and
prints how many campaigns it found and what the first few look like. A selector
that matches nothing prints as nothing found - fix the selectors, run it again.

**An unchecked selector cannot do damage, only nothing.** Two properties make
that true, and they are why this file is safe to ship half-right: a site with
no recorded consent is never fetched at all, and the selectors here decide only
*which links to follow*, never what a campaign pays. The worst an out-of-date
selector does is find zero campaigns on a site - visible in ``/sources`` the
same day. It cannot invent a rate, because no rate is read from this page: the
brief parser reads the campaign's own page. See ``sites.py``.

**Order of work for a new site.** Write the block, check the selectors, ask the
platform for written permission, record the grant, then turn the sweep on. The
third step is the slow one and it is not optional - it is what the whole
consent subsystem exists to record. See ``consent.py``.
"""

from __future__ import annotations

from bs4.element import Tag

from cros.campaign.discovery.sites import (
    ClippingSiteScraper,
    SiteEntry,
    SiteSelectors,
    register_site,
)


@register_site
class WhopContentRewards(ClippingSiteScraper):
    """Whop's content-rewards discovery page.

    The platform CROS was written against, and the one whose terms produced the
    consent module: reading these pages by machine is conditional on written
    permission, which is a fact about the world rather than a setting.
    """

    site_id = "whop"
    display_name = "Whop"
    listing_url = "https://whop.com/discover/content-rewards/"
    selectors = SiteSelectors(
        container="a[href*='/c/']",
        title="h3, h2, [class*='title']",
        link="self",
        description="p, [class*='description'], [class*='reward']",
    )
    max_campaigns = 25

    def extract_link(self, block: Tag) -> str:
        """The container *is* the anchor on this listing.

        Whop's cards are one big link with the title nested inside, so there is
        no separate link element to select. ``link="self"`` above is a marker
        for a human reading the block; this is what implements it.
        """
        href = block.get("href")
        if isinstance(href, list):  # pragma: no cover - bs4 multi-valued attr
            href = href[0] if href else ""
        return str(href or "").strip()


@register_site
class ClipRadarBoard(ClippingSiteScraper):
    """A public aggregator board, read as one more listing.

    Worth having for the reason an aggregator is worth having: it lists
    campaigns from platforms CROS has no grant for, which does not make them
    fetchable - but it does make them *visible*, and a campaign the operator
    can then go and join by hand is a campaign CROS found.
    """

    site_id = "clipradar"
    display_name = "ClipRadar"
    listing_url = "https://clipradar.io/"
    selectors = SiteSelectors(
        container="[class*='campaign'], [class*='card'], tr",
        title="h3, h2, td:first-child, [class*='title']",
        link="a[href]",
        description="[class*='payout'], [class*='rate'], [class*='description'], p",
    )
    #: Its rows link out to the platform hosting each campaign, so the page
    #: behind a row is somebody else's and needs that host's own grant. The
    #: board's own text is what CROS reads.
    reads_detail_pages = False
    max_campaigns = 40

    def accepts(self, entry: SiteEntry) -> bool:
        """Drop the furniture a board links to alongside its campaigns.

        A board's markup does not distinguish a campaign row from a link to its
        own pricing page, and the cost of accepting one is a paid parse of a
        marketing page plus a decision an operator has to take about nothing.
        """
        path = entry.url.lower()
        junk = ("/login", "/signup", "/pricing", "/terms", "/privacy", "/about", "/blog")
        return not any(fragment in path for fragment in junk)


__all__ = ["ClipRadarBoard", "WhopContentRewards"]
