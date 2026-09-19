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
    #: **Checked 2026-09-19: the listing is drawn client-side.** The fetch
    #: returned 1,042,075 characters and not one anchor to a campaign - every
    #: ``href`` in the document went to ``/_web/`` or ``/_static/``. The
    #: selectors below are what the cards look like in a browser's inspector
    #: and they match nothing a fetch can receive.
    #:
    #: The sitemap route ``page_reader.py`` suggests for exactly this case was
    #: tried the same day and does not rescue this site: ``whop.com/sitemap.xml``
    #: is 27 marketing URLs, and the ``newest_arrivals`` feed named in
    #: ``robots.txt`` lists Whop *stores*, not content-rewards campaigns.
    #:
    #: So this is not a permission problem. The written authorisation of
    #: 2026-09-18 (``docs/consent/2026-09-18-whop-authorisation.md``) says CROS
    #: may read these pages; the pages simply are not there until JavaScript
    #: runs. Reading them needs a renderer, which is a decision about a
    #: headless browser in the image, not a selector to fix.
    needs_javascript = True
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
class ContentRewards(ClippingSiteScraper):
    """The platform the 2026-09-08 survey rated the cleanest grant of the lot.

    Its robots.txt is ``Allow: /`` with no AI-crawler refusal, neither its
    Creator ToS (2026-09-03) nor its AUP has an automated-access clause, and
    its inventory is the kind CROS exists for - named brands at 1.75-2.00 USD
    per thousand views, none of it in a category ``ethical_policy.yaml``
    rejects.

    **Checked 2026-09-19, and it is the same wall as Whop.** ``/discover``
    returned 665,701 characters containing five anchors: ``/``, ``/discover``
    twice and ``/signup`` twice. The campaign cards are there - their thumbnail
    URLs are preloaded in the head - but the cards themselves are drawn after
    the document loads.

    **Its sitemap does not rescue it either**, and that is worth recording
    because ``page_reader.py`` proposes exactly this route for exactly this
    case, and ``robots.txt`` names the file as if it were the answer:
    ``/discover/sitemap/0.xml`` is 110 bytes - a well-formed, empty
    ``<urlset>``. The campaigns are not published to crawlers anywhere.

    Declared anyway, rather than left out, because a site nobody wrote down is
    a site somebody surveys again in three months. The permission is real and
    on file; when a renderer exists this is the first entry to point it at.
    """

    site_id = "contentrewards"
    display_name = "Content Rewards"
    listing_url = "https://www.contentrewards.com/discover"
    #: See the docstring. Set before the selectors below were ever run against
    #: a live page, because they cannot be: there is no markup to run them on.
    needs_javascript = True
    #: Unverifiable while the above holds, and honest about it. They describe
    #: what the cards look like in a browser's inspector, which is the only
    #: place they exist. Whoever turns the renderer on checks them first with
    #: ``--check-file`` against a saved, rendered copy.
    selectors = SiteSelectors(
        container="a[href^='/c/']",
        title="h3, h2, [class*='title']",
        link="self",
        description="[class*='reward'], [class*='payout'], p",
    )
    max_campaigns = 25

    def extract_link(self, block: Tag) -> str:
        """The card is the anchor, as on Whop. See that class."""
        href = block.get("href")
        if isinstance(href, list):  # pragma: no cover - bs4 multi-valued attr
            href = href[0] if href else ""
        return str(href or "").strip()


# =============================================================================
# Removed, and why - so it is not added back
# =============================================================================
#
# ``clipradar`` (https://clipradar.io/), removed 2026-09-19. It was declared as
# a public aggregator board worth 40 campaigns a sweep. It is not one: the
# domain serves a **parked GoDaddy website-builder page** - 89,859 characters,
# fourteen links, of which eleven are the builder's own logo, and the rest are
# Google's policy pages and a GoDaddy advert. There is no board and there never
# was; the entry was written from the name.
#
# This is the failure the module docstring above promises is only ever costly
# in one direction, and it was: an unchecked selector did no damage, it found
# nothing. What it did cost is that "nothing" was indistinguishable from a
# quiet market for as long as nobody fetched the page. Hence
# ``needs_javascript`` on the entry above, and hence this note here rather than
# a silent deletion.


__all__ = ["ContentRewards", "WhopContentRewards"]
