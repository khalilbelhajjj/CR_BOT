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
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Final
from urllib.parse import urlsplit

from cros.campaign.discovery.consent import FetchGrant, may_fetch
from cros.campaign.discovery.robots import RobotsCache
from cros.campaign.discovery.trust import TrustLevel, truncate
from cros.campaign.discovery.web_text import (
    is_sitemap,
    listing_links,
    page_title,
    strip_html,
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


class PageReader:
    """Reads one page as text, through whatever guarded client the caller has.

    A class rather than a function because the robots checker needs the same
    reading with a different answer for "not found" - ``None`` there, a raised
    error here - and having both come from one object is how they stay the same
    request with the same protections.
    """

    def __init__(self, fetch: Callable[[str, str], str | None]) -> None:
        #: ``(url, user_agent) -> text``, and ``None`` for "there is no such
        #: page". The distinction matters exactly once, in ``robots.py``: a
        #: 404 is a site saying it publishes no restrictions, where a timeout
        #: is a site saying nothing at all, and those cannot both be ``None``
        #: or the second reads as permission.
        self._fetch = fetch

    def read(self, url: str, *, user_agent: str) -> str | None:
        return self._fetch(url, user_agent)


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


@dataclass
class _Budget:
    """One host's promised rate, spent in real time.

    ``time.sleep`` is injectable because a test that honoured a real rate limit
    would take a minute per request, and because the thing worth asserting is
    that the wait *was asked for* rather than that it elapsed.
    """

    requests_per_minute: int
    sleep: Callable[[float], None]
    _last: float | None = None
    _clock: Callable[[], float] = time.monotonic

    def wait(self) -> None:
        gap = 60.0 / self.requests_per_minute
        now = self._clock()
        if self._last is not None:
            remaining = gap - (now - self._last)
            if remaining > 0:
                self.sleep(remaining)
        self._last = self._clock()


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
    ) -> None:
        self._grants = {grant.domain: grant for grant in grants}
        self._plans = tuple(plans)
        self._reader = reader
        self._clock = clock or SystemClock()
        self._sleep = sleep
        self._robots = RobotsCache(reader=_RobotsThrough(reader, self._grants))
        #: One per host, and per instance: a rate promised to one platform is
        #: not spent by a sweep of another, and two sources running in one
        #: process do not share a clock they never agreed to share.
        self._budgets: dict[str, _Budget] = {}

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
        now = self._clock.now()
        return any(
            grant.live and (grant.expires_on is None or now.date() <= grant.expires_on)
            for grant in self._grants.values()
        )

    def fetch(self, since: datetime | None = None) -> list[RawCampaign]:
        """Every campaign the granted listings point at, as raw briefs.

        ``since`` is accepted and not used, and that is not an oversight: a
        listing page carries no per-entry timestamp CROS can trust, so filtering
        by one would mean inventing it. De-duplication happens where it already
        does - on the content hash, at ingestion - which gets the same result
        from a fact rather than from a guess.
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

        found: list[RawCampaign] = []
        for plan in self._plans:
            try:
                found.extend(self._sweep(plan))
            except CrosError as exc:
                # One platform refusing is not the others failing. A sweep that
                # aborted on the first bad host would make discovery as fragile
                # as its least reliable site.
                logger.warning(
                    "listing.plan_failed", listing_url=plan.listing_url, error=str(exc)
                )
        return found

    # --- One listing --------------------------------------------------------

    def _sweep(self, plan: CrawlPlan) -> list[RawCampaign]:
        listing = self._read(plan.listing_url)
        if listing is None:
            return []

        matcher = plan.matcher
        # A sitemap and a page are both listings and neither is a special case:
        # the document says which it is, and the same pattern filters both.
        found = listing_links(listing, base_url=plan.listing_url)
        candidates = [link for link in found if matcher.search(_path_of(link))]
        logger.info(
            "listing.read",
            listing_url=plan.listing_url,
            kind="sitemap" if is_sitemap(listing) else "page",
            links=len(candidates),
            ceiling=plan.max_campaigns,
        )

        campaigns: list[RawCampaign] = []
        for link in candidates[: plan.max_campaigns]:
            page = self._read(link)
            if page is None:
                continue
            campaign = self._campaign_from(page, url=link, listing_url=plan.listing_url)
            if campaign is not None:
                campaigns.append(campaign)
        return campaigns

    def _campaign_from(self, html: str, *, url: str, listing_url: str) -> RawCampaign | None:
        text = strip_html(html)
        if len(text) < MIN_PAGE_CHARS:
            logger.info("listing.page_too_thin", url=url, chars=len(text))
            return None

        body = truncate(text)
        digest = content_hash(body)
        return RawCampaign(
            source=f"{SOURCE_PREFIX}:{_host_of(url)}",
            # The URL *and* the content, for the reason the Drive ingress
            # settled: a listing entry that has been edited is a different brief
            # and becomes a second campaign, which is the only way a changed rate
            # ever reaches a human. The URL alone would silently keep the first.
            external_id=f"{url}#{digest[:12]}",
            url=url,
            title=page_title(html) or url,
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
                    f"Read from {_host_of(url)} itself, under recorded written consent."
                ),
                "listing_url": listing_url,
                "content_sha256": digest,
            },
        )

    def _read(self, url: str) -> str | None:
        """One page, if consent, robots and the rate limit all allow it."""
        decision = may_fetch(url, grants=self._grants, now=self._clock.now())
        if not decision.allowed:
            # Info rather than warning: a link off the granted scope is the
            # ordinary shape of a listing page, not a fault.
            logger.info(
                "listing.not_permitted",
                url=url,
                verdict=decision.verdict.value,
                reason=decision.reason,
            )
            return None
        # ALLOWED always carries the grant it was allowed by; see may_fetch.
        grant = decision.grant
        if grant is None:  # pragma: no cover - unreachable by construction
            return None

        if not grant.overrides_robots:
            verdict = self._robots.allows(url, user_agent=grant.user_agent)
            if not verdict.allowed:
                logger.info("listing.robots_disallowed", url=url, reason=verdict.reason)
                return None

        self._budget_for(grant).wait()
        try:
            return self._reader.read(url, user_agent=grant.user_agent)
        except CrosError as exc:
            logger.warning("listing.unreadable", url=url, error=str(exc))
            return None

    def _budget_for(self, grant: FetchGrant) -> _Budget:
        budget = self._budgets.get(grant.domain)
        if budget is None:
            budget = _Budget(requests_per_minute=grant.requests_per_minute, sleep=self._sleep)
            self._budgets[grant.domain] = budget
        return budget


@dataclass
class _RobotsThrough:
    """Reads ``robots.txt`` with the user-agent the host's own grant named.

    The file is fetched before consent is checked for the page it governs, which
    sounds backwards and is not: ``robots.txt`` is the one document every site
    publishes *for* automated readers, and reading it is what the site asked a
    machine to do first. The grant still supplies the identity, because a
    request that will not say who it is should not be made at all.
    """

    reader: PageReader
    grants: dict[str, FetchGrant]

    def read(self, robots_url: str) -> str | None:
        grant = self.grants.get(_host_of(robots_url))
        agent = grant.user_agent if grant is not None else "CROS"
        return self.reader.read(robots_url, user_agent=agent)


def _host_of(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def _path_of(url: str) -> str:
    return urlsplit(url).path or "/"


__all__ = [
    "SOURCE_PREFIX",
    "CrawlPlan",
    "ListingIngestSource",
    "PageReader",
]
