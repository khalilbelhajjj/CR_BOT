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

import re
from typing import ClassVar

from bs4.element import Tag

from cros.campaign.discovery.sites import (
    ClippingSiteScraper,
    SiteEntry,
    SiteSelectors,
    flight_payload,
    json_objects_with,
    register_site,
)
from cros.core.logging import get_logger

logger = get_logger(__name__)


#: A campaign id on this platform. Anchored, because the organisation,
#: experience and asset ids that share the payload outnumber them.
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

#: The board writes its money labels with the sign doubled - "$$1.75" - which
#: is a templating artefact of theirs and not a currency. Undoubled for a
#: reader; the value is otherwise passed through untouched, because correcting
#: somebody else's figure is the first step towards inventing one.
_DOUBLED_SIGN = re.compile(r"([$€£])\1")


def _as_text(field_name: str, value: object) -> str:
    """One payload field as the single line a person reads.

    Formatting only. Nothing here converts, rounds into a different meaning, or
    combines two fields into a third - a "profit per hour" computed from
    scraped numbers would be exactly the invented figure this whole module
    refuses. ``market.py`` is where arithmetic on a campaign's economics lives,
    and it works on what a human confirmed.
    """
    if value is None or value == "":
        return ""
    if isinstance(value, bool):
        # Only the true half is worth a line. "verified: no" and "application:
        # no" on twenty-five cards is noise that hides the two that say yes.
        return {"requiresApplication": "required", "isVerified": "yes"}[field_name] if value else ""
    if isinstance(value, list):
        return ", ".join(str(item) for item in value if item)
    if field_name == "progressPercentage" and isinstance(value, int | float):
        return f"{value:.0f}%"
    if field_name == "availableBudgetRaw" and isinstance(value, int | float):
        # Whole dollars. The payload carries this one to the cent as a float,
        # and 9712.309999999998 on a card is a number nobody can read.
        return f"${value:,.0f}"
    if isinstance(value, int | float):
        return f"{value:,}"
    return _DOUBLED_SIGN.sub(r"\1", str(value)).strip()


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
    its inventory is the kind CROS exists for - named brands, none of it in a
    category ``ethical_policy.yaml`` rejects.

    **It has no anchors and it is still readable, and the difference is the
    whole point of this class.** ``/discover`` returned 665,701 characters on
    2026-09-19 containing five ``<a>`` tags - ``/``, ``/discover`` twice and
    ``/signup`` twice. It was written off as unreadable on that evidence, and
    that was wrong: the campaigns are in the document, streamed as React
    server-component data inside ``<script>`` tags. Fifty of them, with ids and
    titles, in a page any fetch receives. No renderer is needed and the
    ``needs_javascript`` this entry briefly carried is gone.

    The lesson is worth more than the site: **"no anchors" is not "no
    campaigns"**, and the check that concluded otherwise looked only where a
    CSS selector can see. See :func:`~cros.campaign.discovery.sites.flight_payload`.

    **Its sitemap really is empty**, which is what made the wrong conclusion
    easy to believe: ``robots.txt`` names ``/discover/sitemap/0.xml`` and that
    file is 110 bytes - a well-formed, empty ``<urlset>``. The campaigns are
    published to a browser, not to a crawler.

    **What is read from the payload, and what is deliberately left in it.**
    Ids and titles. Nothing else. The payload beside them holds
    ``ratePer1kLabel``, ``budget``, ``progressPercentage`` and the rest, and
    none of it is touched here - the terms come from the campaign's own page
    through the same parser as every other ingress, for the reason at the top
    of ``sites.py``: a per-site rate works the day it is written and is *wrong*
    the day the site renames a field, and a wrong rate does not fail, it gets
    scored and recommended.
    """

    site_id = "contentrewards"
    display_name = "Content Rewards"
    listing_url = "https://contentrewards.com/discover"
    #: Unused - :meth:`entries` is overridden below, because the campaigns are
    #: not in the markup for any selector to address. Declared because the base
    #: class requires it, and left describing what the cards look like in a
    #: browser so the day this site serves them as HTML it is one deletion.
    selectors = SiteSelectors(
        container="a[href^='/discover/']",
        title="h3, h2, [class*='title']",
        link="self",
        description="[class*='reward'], [class*='payout'], p",
    )
    #: Fifty are on the listing. This is the ceiling on what one sweep takes,
    #: and each one costs a detail request at the 6/min this project undertook,
    #: so twenty-five is about four minutes and fifty is about eight. Raised
    #: from the default only once a sweep has run at this rate without
    #: complaint.
    max_campaigns = 25

    #: What the board prints beside each campaign, in the payload's own field
    #: names, mapped to the words the operator reads. **None of it decides
    #: anything** - see :attr:`~cros.campaign.discovery.sites.SiteEntry.facts`.
    #: The order is the order it is shown in, because a card is read top down
    #: and the rate is what a person looks for first.
    _FACTS: ClassVar[tuple[tuple[str, str], ...]] = (
        ("brand", "brand"),
        ("ratePer1kLabel", "rate per 1k"),
        ("type", "pays"),
        ("progressPercentage", "budget used"),
        ("budgetTotalLabel", "budget"),
        ("availableBudgetRaw", "left"),
        ("platforms", "platforms"),
        ("category", "category"),
        ("submissionCountRaw", "clips in"),
        ("creatorCountRaw", "clippers"),
        ("requiresApplication", "application"),
        ("isVerified", "verified"),
        ("fundedAgo", "funded"),
    )

    def entries(self, html: str, *, base_url: str | None = None) -> tuple[SiteEntry, ...]:
        """Every campaign in the page's streamed data, as a candidate.

        Overridden rather than expressed as a selector because there is nothing
        to select: this is the case the base class's docstring means by "a site
        genuinely does something no selector expresses".

        Each campaign is decoded as JSON rather than matched by pattern, so a
        title can never be paired with the neighbour's id - a brace inside a
        description or an escaped quote in a brand name is enough to make a
        regex span two campaigns, and the result is a campaign whose brief is
        somebody else's.
        """
        payload = flight_payload(html)
        if not payload:
            # Not the same as "found nothing": this site streams its data, and
            # a document that streams none is a redesign, an error page or a
            # consent wall - never a quiet market.
            logger.warning(
                "site.no_streamed_payload",
                site=self.site_id,
                chars=len(html),
                remediation=(
                    "this page streamed no server-component data; check it is still "
                    "the listing and not an interstitial"
                ),
            )
            return ()

        found: list[SiteEntry] = []
        seen: set[str] = set()
        blocks = json_objects_with(payload, "ratePer1kLabel")
        # Counted rather than derived from the ceiling: stopping at
        # ``max_campaigns`` leaves blocks unexamined, and calling those
        # "unusable" would report a healthy listing as half broken.
        unusable = 0
        for block in blocks:
            campaign_id = block.get("id")
            title = block.get("title")
            if not isinstance(campaign_id, str) or not isinstance(title, str):
                unusable += 1
                continue
            if campaign_id in seen:
                continue
            if not _UUID.fullmatch(campaign_id):
                unusable += 1
                # A campaign named twice in one payload - once in the grid and
                # once in a "featured" rail - is one campaign.
                continue
            seen.add(campaign_id)
            found.append(
                SiteEntry(
                    site_id=self.site_id,
                    # Verified 2026-09-19: this is the campaign's public page.
                    # ``/c/<id>`` also answers 200 and is the signed-in app -
                    # 1.4MB of shell with the campaign nowhere in it.
                    #
                    # **The apex, not ``www``.** ``consent.py`` matches a grant
                    # by exact host, deliberately, and the recorded grant is on
                    # ``contentrewards.com``. ``www`` would be NO_GRANT at the
                    # first hop - and it is a redirect to the apex anyway, so
                    # it would spend two requests to arrive where one does.
                    url=f"https://contentrewards.com/discover/{campaign_id}",
                    title=" ".join(title.split()),
                    facts=self._facts_of(block),
                )
            )
            if len(found) >= self.max_campaigns:
                break

        logger.info(
            "site.listing_read",
            site=self.site_id,
            blocks=len(blocks),
            candidates=len(found),
            unusable=unusable,
            ceiling=self.max_campaigns,
        )
        return tuple(found)

    def _facts_of(self, block: dict[str, object]) -> dict[str, str]:
        """The listing's own claims about one campaign, as strings to read."""
        facts: dict[str, str] = {}
        for field_name, label in self._FACTS:
            shown = _as_text(field_name, block.get(field_name))
            if shown:
                facts[label] = shown
        return facts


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
