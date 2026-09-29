"""Reading a platform's own campaign listing, under its own written consent.

The third ingress, and the first that reads something the operator does not own.
The mailbox and the Drive folder poll the operator's property; this polls a
platform's, which is why every line of it is arranged around one question that
the other two never had to ask - *are we allowed* - and why the answer is a
record somebody wrote down rather than a setting somebody enabled. See
``consent.py``.

    listing page -> the links on it -> each campaign page -> a RawCampaign

**Why this shape and not an API client.** Because there is no API. This was
researched before any of it was written (2026-08-27): the platforms that list
clipping campaigns expose company-scoped endpoints for brands to manage their
own bounties and nothing a clipper can enumerate work from. The listing page is
the product, and reading it is the thing their terms make conditional on written
consent rather than the thing they make impossible.

**What it does not do, in order of how much it would have cost to add.**

*It does not log in.* Every page it reads is one anybody can read without an
account. A consent to read public pages is not a consent to automate a session,
and a system that held credentials for a platform would be one account
suspension away from losing everything on it.

*It does not solve anything.* No CAPTCHA, no challenge, no fingerprint evasion.
A page that will not serve a plainly identified client that says who it is has
declined, and a declined request is a result: ``UNSUPPORTED`` is a normal answer
in this codebase and this is one of the places it comes from.

*It does not parse the campaign.* What comes out is the page's text, verbatim,
handed to the same brief parser every other ingress feeds. A bespoke extractor
per platform would be a second thing to maintain per site and would silently rot
the day a layout changed - and worse, would rot into *wrong* rates rather than
into no rates.

*It does not decide anything.* Everything here ends at ``DISCOVERED``. The
gates, the scoring and the human all still happen, exactly as they do for a
brief the operator pasted in by hand.

**The rate limit is a promise, not a throttle.** It comes from the grant, which
records what the operator undertook when asking - and asking is how the consent
was obtained. Exceeding it would not merely be rude; it would be doing something
other than what was agreed, which is the thing the whole module exists to
prevent.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from cros.campaign.discovery.consent import FetchGrant
from cros.campaign.discovery.guarded_read import GuardedReader, PageReader, host_of, path_of
from cros.campaign.discovery.site_source import MATERIALS
from cros.campaign.discovery.trust import TrustLevel, truncate
from cros.campaign.discovery.web_text import (
    is_sitemap,
    listing_links,
    material_links,
    page_title,
    readable_text,
)
from cros.core.clock import Clock, SystemClock
from cros.core.errors import CrosError, UnsupportedCapabilityError
from cros.core.logging import get_logger
from cros.core.ports.campaign_source import RawCampaign
from cros.core.services.idempotency import content_hash

logger = get_logger(__name__)

SOURCE_PREFIX: Final[str] = "listing"

#: A page shorter than this is not a brief. Listing sites serve interstitials,
#: consent walls and "this campaign has ended" stubs with status 200, and each
#: one would otherwise become a campaign, be parsed at a real price, and reach a
#: human as a decision to take about nothing.
MIN_PAGE_CHARS: Final[int] = 200


@dataclass(frozen=True, slots=True)
class CrawlPlan:
    """Which page to read on one host, and which of its links are campaigns.

    Deliberately separate from the :class:`~cros.campaign.discovery.consent.FetchGrant`
    it runs under, even though both are about the same host. A grant is what
    somebody at the platform agreed to and is evidence in a disagreement; a plan
    is what CROS chooses to do with that permission, and is ours to change on a
    Tuesday because a menu moved. Conflating them would put our navigation
    choices inside a record whose value is that nobody edits it.
    """

    listing_url: str
    #: Applied to a link's path. A listing page also links to the site's terms,
    #: its login, its blog and every other campaign platform it is friends with,
    #: and following all of them would spend a promised rate limit on furniture.
    campaign_path_pattern: str
    #: The most campaign pages one sweep will read from this listing, and the
    #: reason it is per plan rather than global: a rate limit is per host, and
    #: two hosts do not share one.
    max_campaigns: int = 25

    def __post_init__(self) -> None:
        if self.max_campaigns < 1:
            raise ValueError(f"max_campaigns must be at least 1, got {self.max_campaigns}")
        try:
            re.compile(self.campaign_path_pattern)
        except re.error as exc:
            raise ValueError(f"campaign_path_pattern is not a regular expression: {exc}") from exc

    @property
    def matcher(self) -> re.Pattern[str]:
        return re.compile(self.campaign_path_pattern)


class ListingIngestSource:
    """A :class:`~cros.core.ports.campaign_source.CampaignSource` over listings."""

    def __init__(
        self,
        *,
        grants: Sequence[FetchGrant],
        plans: Sequence[CrawlPlan],
        reader: PageReader,
        clock: Clock | None = None,
        sleep: Callable[[float], None] = time.sleep,
        known_urls: Callable[[], Collection[str]] | None = None,
    ) -> None:
        self._plans = tuple(plans)
        self._clock = clock or SystemClock()
        #: Every campaign URL already on file, asked for once per sweep. Unset
        #: means "assume nothing is known", which is what every caller did
        #: before :attr:`CrawlPlan.max_campaigns` learned to count new pages -
        #: and is still the right default for a source with no database behind
        #: it, such as the ones in the tests.
        self._known_urls = known_urls
        #: Consent, robots and the promised rate, in one object shared with
        #: every other reader in this package. See ``guarded_read.py`` for why
        #: this is not four checks written out here any more.
        self._guard = GuardedReader(grants=grants, reader=reader, clock=self._clock, sleep=sleep)

    @property
    def source_id(self) -> str:
        return SOURCE_PREFIX

    def supports_polling(self) -> bool:
        """True only while some grant is live, and that is the whole point.

        The port's docstring says this flag exists to keep "we are scraping"
        visible in code review rather than buried in an adapter. It still does:
        what changed is that there is now a fact that can make it true, and the
        fact is a written permission on file rather than a decision taken here.
        """
        return self._guard.any_live_grant()

    def fetch(self, since: datetime | None = None) -> list[RawCampaign]:
        """Every campaign the granted listings point at, as raw briefs.

        ``since`` is accepted and not used, and that is not an oversight: a
        listing page carries no per-entry timestamp CROS can trust, so filtering
        by one would mean inventing it. De-duplication still happens where it
        always did - on the content hash, at ingestion - which gets the same
        result from a fact rather than from a guess.

        What ``known_urls`` adds is earlier and cheaper, and is about the
        ceiling rather than about duplicates: a URL already on file is not
        fetched at all, so :attr:`CrawlPlan.max_campaigns` limits how many *new*
        pages one sweep reads. See :meth:`_sweep` for what that fixed.
        """
        if not self._plans:
            return []
        if not self.supports_polling():
            raise UnsupportedCapabilityError(
                "No live written consent covers any configured listing",
                remediation=(
                    "record the platform's written permission with `cros.cli.consent "
                    "--grant`, or leave discovery manual - which is a legitimate "
                    "answer and the one this system shipped with"
                ),
            )

        # Asked once for the whole sweep rather than once per plan: it is one
        # question with one answer, and two plans on one host would otherwise
        # ask it twice for nothing.
        known = frozenset(self._known_urls()) if self._known_urls is not None else frozenset()

        found: list[RawCampaign] = []
        for plan in self._plans:
            try:
                found.extend(self._sweep(plan, known))
            except CrosError as exc:
                # One platform refusing is not the others failing. A sweep that
                # aborted on the first bad host would make discovery as fragile
                # as its least reliable site.
                logger.warning("listing.plan_failed", listing_url=plan.listing_url, error=str(exc))
        return found

    # --- One listing --------------------------------------------------------

    def _sweep(self, plan: CrawlPlan, known: frozenset[str] = frozenset()) -> list[RawCampaign]:
        listing = self._read(plan.listing_url)
        if listing is None:
            return []

        matcher = plan.matcher
        # A sitemap and a page are both listings and neither is a special case:
        # the document says which it is, and the same pattern filters both.
        found = listing_links(listing, base_url=plan.listing_url)
        candidates = [link for link in found if matcher.search(path_of(link))]
        # **The ceiling counts pages we do not have, and the difference is not
        # cosmetic.** It used to slice the raw candidate list, which is right
        # for a listing page - ``/discover`` is newest-first, so its top 25 are
        # the 25 newest and tomorrow's arrivals push in at the top. A sitemap
        # has no such order and does not change between fetches, so the same 25
        # URLs were re-read every sweep and entry 26 was not discovered late,
        # it was unreachable. Found on 2026-09-24: clipping.net's active plan
        # is its sitemap, and it had ingested exactly 25 campaigns.
        #
        # Skipping a page we already hold costs nothing, because there is
        # nothing to learn by re-reading it: this ingress claims on the URL
        # alone (see :meth:`_campaign_from`), so a second read of one has always
        # been discarded as a duplicate - after paying for the fetch. Now it
        # does not pay for it either, which leaves that much more of a promised
        # rate limit for pages that are actually new.
        fresh = [link for link in candidates if link not in known]
        logger.info(
            "listing.read",
            listing_url=plan.listing_url,
            kind="sitemap" if is_sitemap(listing) else "page",
            links=len(candidates),
            known=len(candidates) - len(fresh),
            new=len(fresh),
            ceiling=plan.max_campaigns,
            # The one an operator needs and cannot infer: a sweep that stopped
            # at its ceiling has more waiting, and says so rather than looking
            # like a listing that happened to hold exactly that many.
            capped=len(fresh) > plan.max_campaigns,
        )

        campaigns: list[RawCampaign] = []
        for link in fresh[: plan.max_campaigns]:
            page = self._read(link)
            if page is None:
                continue
            campaign = self._campaign_from(page, url=link, listing_url=plan.listing_url)
            if campaign is not None:
                campaigns.append(campaign)
        return campaigns

    def _campaign_from(self, html: str, *, url: str, listing_url: str) -> RawCampaign | None:
        # ``readable_text`` rather than ``strip_html``: on the six clipping.net
        # pages measured, five sixths of the stripped page was the site's own
        # navigation and footer, repeated identically on every campaign - and a
        # parser handed that summarised it as if it were the offer. The floor
        # below now reads the offer rather than the offer plus 1340 characters of
        # padding, which is what it was always meant to measure; the measured
        # briefs are 246-474 characters, so 200 still clears every campaign on
        # file and an interstitial stripped of its furniture has nothing left.
        text = readable_text(html)
        if len(text) < MIN_PAGE_CHARS:
            logger.info("listing.page_too_thin", url=url, chars=len(text))
            return None

        body = truncate(text)
        digest = content_hash(body)
        return RawCampaign(
            source=f"{SOURCE_PREFIX}:{host_of(url)}",
            # **The URL alone.** This line carried the content hash too, copied
            # from the Drive ingress, whose reasoning is sound for what it
            # reads: a file is a fixed document, so an edited one is genuinely
            # a new brief and has to reach a human.
            #
            # A campaign page fetched live is not a fixed document, and this is
            # the line that proved it. On 2026-09-08 an hourly sweep spent
            # **1.80 USD in one hour** out of a 4.83 USD balance, almost all of
            # it re-parsing offers already on file: a marketing page whose
            # remaining budget ticks gets a new digest every sweep, so the same
            # campaign is ingested and parsed again at about 0.05 USD a time.
            # ForgeGUI entered three times in six hours - same URL, same parsed
            # rate. That is what put discovery back on a manual trigger.
            #
            # Measured again on 2026-09-19 on contentrewards.com: two reads of
            # one page twenty seconds apart differ in exactly two tokens, the
            # budget spent and the budget remaining. Nothing about the offer
            # moves.
            #
            # **What is given up, said plainly.** A campaign whose rate really
            # does change no longer arrives as a second row on its own. The
            # brief first stored stays the brief, and ``content_hash`` on the
            # row is what a later comparison reads - the same column
            # ``actions.py`` already compares a fresh parse against. A worse
            # automatic property and a much better bill, and a re-parse is a
            # human's dispatch either way, because it spends money.
            external_id=url,
            url=url,
            title=page_title(html, url=url) or url,
            raw_brief=body,
            discovered_at=self._clock.now(),
            metadata={
                "trust": TrustLevel.VERIFIED,
                # The strongest provenance any ingress in this system has, and
                # worth saying why: this text was served by the platform itself
                # over TLS, under a consent recorded against that same host.
                # A mailbox can be spoofed and a Drive folder can be shared with
                # a stranger; an origin cannot be either.
                "trust_reason": (
                    f"Read from {host_of(url)} itself, under recorded written consent."
                ),
                "listing_url": listing_url,
                "content_sha256": digest,
                # Where the page said its footage and its rules are. Read off
                # the HTML, because turning the page into text is precisely
                # what drops an address: the words "Google Drive" reach the
                # brief and the folder they linked to does not.
                MATERIALS: [[label, href] for label, href in material_links(html, base_url=url)],
            },
        )

    def _read(self, url: str) -> str | None:
        """One page, through the shared gate. See ``guarded_read.py``."""
        return self._guard.read(url, log_prefix="listing")


__all__ = [
    "SOURCE_PREFIX",
    "CrawlPlan",
    "ListingIngestSource",
    "PageReader",
]
