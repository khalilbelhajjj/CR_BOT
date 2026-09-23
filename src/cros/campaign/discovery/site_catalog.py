"""The clipping sites CROS knows about.

This is the file that grows. Everything needed to add a platform is here, in
one block per site, and nothing else in the codebase has to change.

**Every selector below is a guess until somebody checks it.** They were written
without the live markup in front of them, and a site's DOM is not something to
take on faith from a source file. Check one before recording a grant for it:

    python -m cros.cli.sites --check contentrewards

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


def _dig(block: dict[str, object], path: str) -> object:
    """One value out of a nested payload, by dotted path. ``None`` if absent.

    A missing field is a field this board did not print for this campaign, not
    a fault: a card shows what it has.
    """
    value: object = block
    for step in path.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(step)
    return value


# ``whop`` removed 2026-09-19, at the operator's word: "oublie whop".
#
# Not a permission problem - Whop's Legal & Trust Team authorised automated
# access in writing on 2026-09-18, and that authorisation stands and is still
# on file at ``docs/consent/2026-09-18-whop-authorisation.md``. The problem is
# that there is nothing to read: ``/discover/content-rewards/`` fetches as
# 1,042,075 characters containing zero occurrences of the word "campaign", the
# sitemap is 27 marketing URLs and the RSS feed lists stores. Reading it needs
# a renderer CROS does not have, and a renderer now buys one site.
#
# The grant is not revoked, because nothing about it turned out to be wrong.
# If a headless browser is ever added, this block comes back from git.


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
    #: **Fifty, because fifty is all a fetch can reach.** The payload carries a
    #: ``nextCursor``, so there are more - but page two is fetched by the app
    #: from ``/api/``, which this site's ``robots.txt`` disallows and no grant
    #: covers. Passing the cursor as a query parameter was tried on 2026-09-19
    #: and the server ignores it: the same fifty come back.
    #:
    #: Raised from twenty-five on 2026-09-19, after two sweeps had run at the
    #: promised 6/min without complaint. Each candidate costs one detail
    #: request, so a full sweep is about eight and a half minutes.
    max_campaigns = 50

    #: **Where this site stops describing the offer.** Everything from "Top
    #: clippers" on is a leaderboard of what other people have earned and the
    #: axis labels of a views chart - checked against all 59 campaigns stored
    #: on 2026-09-23, and in every one of them the page ends there. See
    #: :attr:`~cros.campaign.discovery.sites.ClippingSiteScraper.brief_ends_at`
    #: for why that mattered enough to write down.
    brief_ends_at: ClassVar[tuple[str, ...]] = ("Top clippers",)
    #: The header, in the order the page prints it: a framework artefact, a
    #: back link, the join button and the sign-in link. Cut at the last of
    #: them, which leaves the advertiser and the title standing in front of the
    #: brief - both worth handing to the parser, because on this site the title
    #: routinely carries the rate.
    brief_starts_after: ClassVar[tuple[str, ...]] = ("[object Object]", "Sign in")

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

    #: The same order, as the base class declares it. Derived rather than
    #: retyped so the two cannot drift - a hand-kept copy of a thirteen-item
    #: list is a copy that is wrong within a month.
    fact_labels: ClassVar[tuple[str, ...]] = tuple(label for _field, label in _FACTS)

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


@register_site
class Vyro(ClippingSiteScraper):
    """The best inventory in the survey, and the one nobody may read yet.

    MrBeast, Mark Rober, Unwell; 3.00 USD per thousand was the best flat rate
    found anywhere. Technically it is also the *easiest* of the three: checked
    2026-09-19, ``/campaigns`` renders server-side with ten real campaign
    anchors in the markup, and the payload beside them is the cleanest of any
    board here. It even publishes ``sitemap/campaigns.xml``, a crawler-ready
    list of live campaigns, which neither of the others does.

    **None of that is why it is not swept.** ``robots.txt`` names ``ClaudeBot``,
    ``GPTBot``, ``CCBot`` and ``Google-Extended`` with ``Allow: /``. The Terms
    at ``/terms``, re-read 2026-09-19 and unchanged from the 2026-09-08 survey,
    forbid in the same breath: *"engage in data mining, scraping, AI/LLM-training
    or other unauthorized data collection"*. One organisation saying both
    things is what ``consent.py`` says a person resolves and writes down, never
    something code infers - so no grant exists, and this entry is therefore
    **declared and never fetched**. That is not a limitation to work around; it
    is the module doing its job, and it is why writing this block first is safe.

    **The asymmetry is the operator's opening, and it is worth understanding.**
    Those Terms bind whoever accepts them. The operator has no Vyro account, so
    they are not bound today - and **opening one accepts them and settles this
    permanently as NO**. So the order matters: ask first, register never, or
    ask and accept the answer.

    **What to do about it is known and has worked once.** Whop's ToS carried a
    clause of exactly this kind - "scraping our services without our written
    consent" - and a written authorisation arrived on 2026-09-18 in reply to a
    plain request. See ``docs/consent/2026-09-18-whop-authorisation.md``. The
    same letter to Vyro is the whole remaining distance between this entry and
    the best-paying campaigns CROS knows about.

    The selectors below are unchecked and would very likely work, because this
    site has real anchors. They are unused all the same: :meth:`entries` reads
    the payload, which carries the brand, the model and the rate the board
    prints beside each campaign.
    """

    site_id = "vyro"
    display_name = "Vyro"
    listing_url = "https://vyro.com/campaigns"
    selectors = SiteSelectors(
        container="a[href^='/campaigns/']",
        title="h3, h2, [class*='title']",
        link="self",
        description="[class*='payout'], [class*='rate'], p",
    )
    max_campaigns = 25

    #: As for Content Rewards: the board's own claims, read by a human and by
    #: nothing else. ``payoutModel`` and ``budget`` are nested, hence the paths.
    _FACTS: ClassVar[tuple[tuple[str, str], ...]] = (
        ("workspace.name", "brand"),
        ("payoutModel.payRate", "rate per 1k"),
        ("payoutModel.model", "pays"),
        ("budget.remaining", "left"),
        ("budget.value", "budget"),
        ("targeting.platforms", "platforms"),
        ("goal", "goal"),
        ("type", "type"),
    )

    def entries(self, html: str, *, base_url: str | None = None) -> tuple[SiteEntry, ...]:
        """Every campaign the board streamed, as a candidate.

        Identified by ``payoutModel`` - the field only a campaign carries. The
        rate inside it is shown and never read into anything that decides, for
        the reason at the top of ``sites.py``.
        """
        payload = flight_payload(html)
        if not payload:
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
        unusable = 0
        blocks = json_objects_with(payload, "payoutModel")
        for block in blocks:
            slug = block.get("slug")
            name = block.get("name")
            if not isinstance(slug, str) or not isinstance(name, str) or not slug.strip():
                unusable += 1
                continue
            if slug in seen:
                continue
            seen.add(slug)
            found.append(
                SiteEntry(
                    site_id=self.site_id,
                    url=f"https://vyro.com/campaigns/{slug}",
                    title=" ".join(name.split()),
                    facts={
                        label: shown
                        for path, label in self._FACTS
                        if (shown := _as_text(path.rsplit(".", 1)[-1], _dig(block, path)))
                    },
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


__all__ = ["ContentRewards", "Vyro"]
