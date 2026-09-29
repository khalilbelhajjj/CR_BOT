"""Every registered clipping site, swept in turn, under each one's own consent.

The aggregator. ``listing_source.py`` reads listings a person configured one at
a time in the database; this reads the ones *declared in code* by
``sites.py``, which is the difference between "the operator pointed CROS at a
page" and "CROS knows about this market". Both end in the same place - a
``RawCampaign`` at ``DISCOVERED``, parsed by the same parser, scored by the same
engine, decided by the same human.

    registered sites -> each listing -> its candidates -> each campaign page
    -> a RawCampaign

**Consent is not relaxed because the site list moved into code.** A declaration
in ``sites.py`` says *how* to read a site; it says nothing about whether we
may, and that answer is still a :class:`~cros.campaign.discovery.consent.FetchGrant`
somebody recorded against the host. A site with no live grant is skipped, with
the reason logged, and the sweep says how many were skipped that way - so
"CROS found nothing on eleven sites" and "nobody has asked those eleven sites
yet" cannot be confused for each other.

**One bad site never costs the others their sweep.** Every failure mode a site
has - moved markup, a 500, a consent that lapsed overnight, a selector that
matches the footer - is caught per site and counted. This is the property the
whole module is for: an aggregator that stops at its least reliable source is
worth less than the one site that still works.

**It costs nothing to run.** Nothing here calls a model. Ingestion stops at
``DISCOVERED`` and the walk that parses a brief - the step that spends money -
is a separate, explicit dispatch. That is deliberate and it is the operator's
standing rule: nothing on a timer may spend money.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Final

from cros.campaign.discovery.consent import FetchGrant
from cros.campaign.discovery.guarded_read import GuardedReader, PageReader, host_of
from cros.campaign.discovery.sites import (
    ClippingSiteScraper,
    SiteEntry,
    registered_sites,
    site,
)
from cros.campaign.discovery.trust import TrustLevel, truncate
from cros.campaign.discovery.web_text import material_links, page_title, readable_text
from cros.core.clock import Clock, SystemClock
from cros.core.errors import CrosError, UnsupportedCapabilityError
from cros.core.logging import get_logger
from cros.core.ports.campaign_source import RawCampaign
from cros.core.services.idempotency import content_hash

logger = get_logger(__name__)

SOURCE_PREFIX: Final[str] = "site"

#: Key on ``Campaign.extra`` holding the listing's own claims, in the order
#: the board printed them: ``[[label, value], ...]``.
LISTING_FACTS: Final[str] = "listing_facts"

#: How the same facts were written before 2026-09-21 - one ``listing.<label>``
#: key each. Still read, because the rows a sweep already brought in carry it
#: and they are the campaigns the operator is looking at this week. What
#: ``jsonb`` gives back is sorted by key length, which is the defect that ended
#: the format; the site's own :attr:`~cros.campaign.discovery.sites.
#: ClippingSiteScraper.fact_labels` is what puts the order back.
LISTING_PREFIX: Final[str] = "listing."

#: Key on ``Campaign.extra`` holding where the campaign's own page says its
#: footage and its rules are: ``[[label, url], ...]``, in page order.
#:
#: Beside the facts above and read the same way - **by a person, and by nothing
#: that decides.** The difference is that a fact is a claim and this is an
#: address: the operator cannot start a campaign without it, because that folder
#: is the brand's brief for the clip itself. Text extraction destroys it (the
#: words "Google Drive" survive, the ``href`` does not), which is why it is read
#: off the HTML and carried here rather than left in the brief.
MATERIALS: Final[str] = "materials"

#: A brief shorter than this is not a brief. The same floor the listing ingress
#: uses and for the same reason: sites serve interstitials, consent walls and
#: "this campaign has ended" stubs with status 200, and each one would
#: otherwise become a campaign, be parsed at a real price, and reach a human as
#: a decision to take about nothing.
MIN_BRIEF_CHARS: Final[int] = 200


class SiteScrapeSource:
    """A :class:`~cros.core.ports.campaign_source.CampaignSource` over the registry."""

    def __init__(
        self,
        *,
        grants: Sequence[FetchGrant],
        reader: PageReader,
        scrapers: Sequence[ClippingSiteScraper] | None = None,
        clock: Clock | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        #: ``None`` means "whatever is registered", which is what production
        #: wants and what a test never does. Passed explicitly, a test declares
        #: two sites and sweeps exactly those.
        self._scrapers = tuple(scrapers) if scrapers is not None else registered_sites()
        self._clock = clock or SystemClock()
        self._guard = GuardedReader(grants=grants, reader=reader, clock=self._clock, sleep=sleep)

    @property
    def source_id(self) -> str:
        return SOURCE_PREFIX

    def supports_polling(self) -> bool:
        """True only while some grant is live.

        Same answer as the listing ingress, for the same reason: the port's
        docstring says this flag keeps "we are reading somebody's site" visible
        in code review rather than buried in an adapter, and the fact that can
        make it true is a written permission on file.
        """
        return self._guard.any_live_grant()

    def sites(self) -> tuple[ClippingSiteScraper, ...]:
        """What would be swept, for anything that has to say so out loud."""
        return self._scrapers

    def permitted_sites(self) -> tuple[ClippingSiteScraper, ...]:
        """The subset a live grant actually covers."""
        return tuple(s for s in self._scrapers if self._guard.refusal(s.listing_url) is None)

    def read_listing(self, scraper: ClippingSiteScraper) -> str | None:
        """One site's listing page, through this source's own gate.

        Public for the ``--check`` command, which previews what a sweep would
        find. It goes through the same guard deliberately: a preview that read
        the page more freely than the sweep it previews - skipping robots, or
        the promised rate - would be worse than no preview, because it would
        report campaigns the sweep is never allowed to fetch.
        """
        return self._guard.read(scraper.listing_url, log_prefix="site")

    def fetch(self, since: datetime | None = None) -> list[RawCampaign]:
        """Every campaign the permitted sites are advertising.

        ``since`` is accepted and not used, exactly as in the listing ingress:
        a listing page carries no per-entry timestamp CROS can trust, so
        filtering by one would mean inventing it. De-duplication happens where
        it already does - on the content hash, at ingestion.
        """
        if not self._scrapers:
            return []
        if not self.supports_polling():
            raise UnsupportedCapabilityError(
                "No live written consent covers any registered clipping site",
                sites=", ".join(s.site_id for s in self._scrapers),
                remediation=(
                    "record a platform's written permission with `python -m "
                    "cros.cli.discover --grant`, or leave discovery manual - which is "
                    "a legitimate answer and the one this system shipped with"
                ),
            )

        found: list[RawCampaign] = []
        skipped: list[str] = []
        unreadable: list[str] = []
        failed: list[str] = []
        for scraper in self._scrapers:
            if scraper.needs_javascript:
                # Before the guard, because this costs a promised request to
                # learn nothing. The declaration says a person has already
                # fetched this listing and found the application shell; the
                # sweep repeating that every night is a rate limit spent
                # against a platform's goodwill on a known answer.
                unreadable.append(scraper.site_id)
                logger.info(
                    "site.needs_javascript",
                    site=scraper.site_id,
                    listing_url=scraper.listing_url,
                    remediation=(
                        "this listing exists only after JavaScript runs; reading it "
                        "needs a renderer, which CROS does not have"
                    ),
                )
                continue
            refusal = self._guard.refusal(scraper.listing_url)
            if refusal is not None:
                skipped.append(scraper.site_id)
                logger.info("site.skipped", site=scraper.site_id, reason=refusal)
                continue
            try:
                found.extend(self._sweep(scraper))
            except Exception as exc:
                # **Broad, and that is the whole design.** A site can fail in
                # ways nothing here predicts - malformed markup that trips the
                # parser, a selector that matches a script tag, an encoding no
                # library likes. Whatever it is, the other ten sites are still
                # worth reading, and the failure is counted rather than raised.
                failed.append(scraper.site_id)
                logger.warning(
                    "site.sweep_failed",
                    site=scraper.site_id,
                    listing_url=scraper.listing_url,
                    error=str(exc),
                    error_type=type(exc).__name__,
                )

        logger.info(
            "site.sweep_done",
            sites=len(self._scrapers),
            campaigns=len(found),
            skipped_for_consent=len(skipped),
            skipped_for_javascript=len(unreadable),
            failed=len(failed),
        )
        return found

    # --- One site -----------------------------------------------------------

    def _sweep(self, scraper: ClippingSiteScraper) -> list[RawCampaign]:
        listing = self.read_listing(scraper)
        if listing is None:
            return []

        campaigns: list[RawCampaign] = []
        for entry in scraper.entries(listing, base_url=scraper.listing_url):
            campaign = self._campaign_from(entry, scraper)
            if campaign is not None:
                campaigns.append(campaign)
        return campaigns

    def _campaign_from(self, entry: SiteEntry, scraper: ClippingSiteScraper) -> RawCampaign | None:
        """One candidate, as a brief - from its own page where there is one."""
        html: str | None = None
        if scraper.reads_detail_pages:
            html = self._guard.read(entry.url, log_prefix="site")

        if html is not None:
            # Trimmed twice, and the order matters: the site's furniture comes
            # off first, then the site's own declaration cuts what is left.
            #
            # ``readable_text`` rather than ``strip_html``, for the reason
            # ``listing_source.py`` gives at the same point - on the six
            # clipping.net pages measured, five sixths of the stripped page was
            # navigation and footer repeated identically on every campaign.
            # **That fix landed on the generic listing path on 2026-09-27 and
            # not on this one**, so for two days a declared scraper handed the
            # parser the furniture its generic sibling had stopped sending. It
            # is the same shape as the bumped parser that reached nothing and
            # the trimmed title that reached only new campaigns: two ingresses,
            # one repair. When either of these two lines changes, check the
            # other.
            #
            # The floor below is unchanged at 200 and still clears every brief
            # on file: the measured offers are 246-474 characters, and it was
            # always meant to measure the offer rather than the offer plus 1340
            # characters of padding.
            #
            # Then ``brief_from``: the page's leaderboard and nav bar are not
            # terms of the offer, and a parser handed them records them as
            # clauses it could not parse, which is a human tap spent on a
            # scoreboard. See ``ClippingSiteScraper.brief_ends_at``.
            materials = material_links(html, base_url=entry.url)
            text = scraper.brief_from(readable_text(html))
            title = entry.title or page_title(html) or entry.url
        elif scraper.reads_detail_pages:
            # The page was refused, timed out or is off the granted scope. The
            # blurb is not promoted to a brief in that case: a site declared as
            # having detail pages says its terms are *on* those pages, and
            # parsing a one-line teaser as if it were the offer is how a rate
            # gets invented. Nothing is stored and the operator is not asked to
            # decide about a campaign nobody could read.
            logger.info("site.detail_unreadable", site=scraper.site_id, url=entry.url)
            return None
        else:
            # A site whose listing *is* the brief. The title is part of the
            # text handed to the parser, because on these sites it routinely
            # carries the rate and the platform.
            text = f"{entry.title}\n\n{entry.description}".strip()
            title = entry.title
            # No page was read, so there is no page to have linked anything.
            materials = ()

        if len(text) < MIN_BRIEF_CHARS:
            logger.info(
                "site.brief_too_thin",
                site=scraper.site_id,
                url=entry.url,
                chars=len(text),
            )
            return None

        body = truncate(text)
        digest = content_hash(body)
        return RawCampaign(
            source=f"{SOURCE_PREFIX}:{scraper.site_id}",
            # **The URL alone, and this ingress is the one where that is
            # right.** It carried the content hash too, copied from the Drive
            # and listing ingresses, whose reasoning is sound for what they
            # read: an email or a pasted blurb is a fixed document, so a
            # changed one is genuinely a new offer and has to reach a human.
            #
            # A campaign page fetched live is not a fixed document. Measured on
            # contentrewards.com, 2026-09-19: two reads of one page twenty
            # seconds apart differ in exactly two tokens - the budget spent and
            # the budget remaining, 145,860 -> 145,863 and $9,640 -> $9,637.
            # Nothing about the offer moved. Under the old key that was a new
            # external_id, so a second sweep of twenty-five campaigns created
            # eleven duplicates, and each duplicate is a brief somebody would
            # be asked to decide about and pay to parse a second time. This is
            # the defect that burned 1.80 USD in an hour on 2026-09-08.
            #
            # **What is given up, said plainly.** A campaign whose rate really
            # does change no longer arrives as a second row on its own. The
            # brief first stored stays the brief, and ``content_hash`` on the
            # row is what a later comparison reads to notice it moved - the
            # same column ``actions.py`` already compares a fresh parse
            # against. That is a worse automatic property and a much better
            # bill, and the trade is the operator's standing rule: a re-parse
            # spends money, so it is a human's dispatch either way.
            external_id=entry.url,
            url=entry.url,
            title=title,
            raw_brief=body,
            discovered_at=self._clock.now(),
            metadata={
                "trust": TrustLevel.VERIFIED,
                "trust_reason": (
                    f"Read from {host_of(entry.url)} itself, under recorded written consent."
                ),
                # Read by the Telegram alert, which names the site a campaign
                # came from. A display name rather than the id, because the
                # operator reads it and "Whop" is not "whop".
                "site": scraper.site_id,
                "site_name": scraper.name,
                "listing_url": scraper.listing_url,
                "content_sha256": digest,
                # **What the listing claimed, kept beside the brief.** Under
                # one key so nothing can confuse one of these with a figure
                # CROS decided: every pair here is the site's word, and the
                # parser, the gates, the score and the payout all read the
                # brief and the spec, never this. It exists so a person can
                # look at twenty-five campaigns on a phone - rate, how much of
                # the pool is left, which platforms - and choose which one is
                # worth paying to parse. See ``SiteEntry.facts``.
                #
                # **A list, because a dict would lose the order.** These were
                # thirteen ``listing.<label>`` keys until 2026-09-21, and
                # ``extra`` is a ``jsonb`` column: Postgres sorts an object's
                # keys by length and then by bytes, so what came back was
                # "left, pays, brand, ... rate per 1k" - the one figure a
                # person is looking for, sorted to the bottom. A board leads
                # with the rate on purpose, and that ordering is information.
                # A JSON array keeps it.
                LISTING_FACTS: [[label, value] for label, value in entry.facts.items()],
                # Where the brand put the footage and the rules for it. A list
                # of pairs for the same ordering reason as the facts above, and
                # read off ``html`` rather than ``text`` because stripping tags
                # is exactly what loses an address.
                MATERIALS: [[label, url] for label, url in materials],
            },
        )


def materials_of(extra: Mapping[str, object] | None) -> tuple[tuple[str, str], ...]:
    """Where a campaign's page said its footage and rules are, for a reader.

    Pairs of ``(label, url)``. Only ``http`` and ``https`` survive here as well
    as at extraction, because a row can be older than the extractor that wrote
    it and this is what a browser is handed.
    """
    extra = extra or {}
    found = extra.get(MATERIALS)
    if not isinstance(found, list):
        return ()
    return tuple(
        (str(pair[0]), str(pair[1]))
        for pair in found
        if isinstance(pair, (list, tuple))
        and len(pair) == 2
        and str(pair[1]).strip().lower().startswith(("http://", "https://"))
    )


def listing_facts_of(extra: Mapping[str, object] | None) -> tuple[tuple[str, str], ...]:
    """What the board printed beside a campaign, for a reader of the row.

    Shared by the phone card and the ``sites`` CLI so the two cannot drift on
    which keys count as the site's claim - the distinction the prefix and the
    key exist to protect.

    **A row in the old shape has its order put back.** ``jsonb`` re-sorted
    those keys by length, so what came back was "left, pays, brand, ... rate
    per 1k" - the figure a person looks for, last of thirteen. The site still
    declares the order it prints them in, so a legacy row is re-read through
    that declaration rather than shown as Postgres happens to return it. A site
    that declares nothing, or a label it no longer prints, keeps the order it
    came back in: putting a figure somewhere on the card beats dropping it.
    """
    extra = extra or {}
    facts = extra.get(LISTING_FACTS)
    if isinstance(facts, list):
        return tuple(
            (str(pair[0]), str(pair[1]))
            for pair in facts
            if isinstance(pair, (list, tuple)) and len(pair) == 2 and str(pair[1]).strip()
        )
    legacy = tuple(
        (key[len(LISTING_PREFIX) :], str(value))
        for key, value in extra.items()
        if key.startswith(LISTING_PREFIX) and str(value).strip()
    )
    return _in_declared_order(legacy, str(extra.get("site") or ""))


def _in_declared_order(
    facts: tuple[tuple[str, str], ...], site_id: str
) -> tuple[tuple[str, str], ...]:
    """Re-sort ``facts`` into the order ``site_id`` says it prints them in."""
    if not site_id or len(facts) < 2:
        return facts
    try:
        declared = site(site_id).fact_labels
    except CrosError:
        # A row from a site that has since been removed from the registry. Its
        # figures are still true and still worth reading; only their order is
        # lost, and it was already lost.
        return facts
    if not declared:
        return facts
    # A label the site no longer declares sorts to the end rather than out of
    # the card: this function re-orders, it never filters.
    rank = {label: position for position, label in enumerate(declared)}
    return tuple(sorted(facts, key=lambda fact: rank.get(fact[0], len(rank))))


__all__ = [
    "LISTING_FACTS",
    "LISTING_PREFIX",
    "MIN_BRIEF_CHARS",
    "SOURCE_PREFIX",
    "SiteScrapeSource",
    "listing_facts_of",
]
