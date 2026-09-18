"""One page, read only if consent, ``robots.txt`` and the rate limit all allow.

Lifted out of ``listing_source.py`` unchanged when a second reader appeared
(``site_source.py``), and the extraction is the point rather than the tidying.
The four questions below are the whole reason automatic discovery is allowed to
exist in this system at all:

    is this URL fetchable -> does a live grant cover it -> does the site's
    robots.txt permit it -> has this host's promised rate elapsed

A second reader with its own copy of that sequence would be a second place the
answer could be wrong, and the failure mode is not a bug report: it is reading
somebody's site in a way nobody agreed to. This codebase has found the "second
copy of the wiring" defect often enough to stop writing the first one.

Nothing here decides *what* to read. That is a plan (:class:`CrawlPlan`) or a
site declaration (:class:`~cros.campaign.discovery.sites.ClippingSiteScraper`),
and keeping those out is what lets this object be handed to any reader without
learning anything about it.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlsplit

from cros.campaign.discovery.consent import FetchGrant, may_fetch
from cros.campaign.discovery.robots import RobotsCache
from cros.core.clock import Clock, SystemClock
from cros.core.errors import CrosError
from cros.core.logging import get_logger

logger = get_logger(__name__)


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


class GuardedReader:
    """Every automated page read in CROS goes through one of these."""

    def __init__(
        self,
        *,
        grants: Sequence[FetchGrant],
        reader: PageReader,
        clock: Clock | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._grants = {grant.domain: grant for grant in grants}
        self._reader = reader
        self._clock = clock or SystemClock()
        self._sleep = sleep
        self._robots = RobotsCache(reader=_RobotsThrough(reader, self._grants))
        #: One per host, and per instance: a rate promised to one platform is
        #: not spent by a sweep of another, and two sources running in one
        #: process do not share a clock they never agreed to share.
        self._budgets: dict[str, _Budget] = {}

    @property
    def grants(self) -> dict[str, FetchGrant]:
        """The grants this reader will honour, keyed by host."""
        return dict(self._grants)

    def now(self) -> datetime:
        return self._clock.now()

    def any_live_grant(self) -> bool:
        """Whether any recorded consent is in force right now.

        What ``supports_polling()`` is built on in every source that reads
        somebody else's pages: the flag exists to keep "we are reading a
        platform" visible in code review, and the fact that can make it true is
        a written permission on file rather than a decision taken in an adapter.
        """
        now = self._clock.now()
        return any(
            grant.live and (grant.expires_on is None or now.date() <= grant.expires_on)
            for grant in self._grants.values()
        )

    def refusal(self, url: str) -> str | None:
        """The sentence explaining why ``url`` may not be read, or ``None``.

        For the caller that wants to say *why* it read nothing from a site.
        "Nobody has recorded consent for this host" is something an operator
        can act on; an empty result is not.
        """
        decision = may_fetch(url, grants=self._grants, now=self._clock.now())
        return None if decision.allowed else decision.reason

    def read(self, url: str, *, log_prefix: str = "guarded") -> str | None:
        """One page, if consent, robots and the rate limit all allow it.

        ``None`` covers every refusal and every failure, deliberately: a caller
        able to tell "not permitted" from "timed out" would be tempted to retry
        one of them, and neither is retryable inside one sweep. Both are logged
        with the reason.
        """
        decision = may_fetch(url, grants=self._grants, now=self._clock.now())
        if not decision.allowed:
            # Info rather than warning: a link off the granted scope is the
            # ordinary shape of a listing page, not a fault.
            logger.info(
                log_prefix + ".not_permitted",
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
                logger.info(log_prefix + ".robots_disallowed", url=url, reason=verdict.reason)
                return None

        self._budget_for(grant).wait()
        try:
            return self._reader.read(url, user_agent=grant.user_agent)
        except CrosError as exc:
            logger.warning(log_prefix + ".unreadable", url=url, error=str(exc))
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
        grant = self.grants.get(host_of(robots_url))
        agent = grant.user_agent if grant is not None else "CROS"
        return self.reader.read(robots_url, user_agent=agent)


def host_of(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def path_of(url: str) -> str:
    return urlsplit(url).path or "/"


__all__ = ["GuardedReader", "PageReader", "host_of", "path_of"]
