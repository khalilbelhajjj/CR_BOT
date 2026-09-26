"""Reading a platform automatically, and the permission that makes it lawful.

This is the subsystem the project spent two milestones *not* building, and the
reason it exists now is a written consent rather than a change of mind about
scraping. So the tests are arranged around that: the default is that nothing is
fetched, every fetch traces to a record somebody transcribed from a reply, and
the constraints in that record bind CROS as much as they permit it.

The order below is the order a request travels: is the URL fetchable at all, is
there consent, does the site's own file allow it, and only then what the page
turns into.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime
from typing import Any

import pytest

from cros.campaign.discovery.consent import (
    MAX_REQUESTS_PER_MINUTE,
    ConsentVerdict,
    FetchGrant,
    may_fetch,
)
from cros.campaign.discovery.listing_source import (
    MIN_PAGE_CHARS,
    CrawlPlan,
    ListingIngestSource,
    PageReader,
)
from cros.campaign.discovery.robots import RobotsCache
from cros.campaign.discovery.trust import TrustLevel
from cros.campaign.discovery.web_text import (
    is_sitemap,
    links_in,
    locations_in,
    page_title,
    strip_html,
    without_site_name,
)
from cros.core.clock import FrozenClock
from cros.core.errors import UnsupportedCapabilityError

pytestmark = pytest.mark.unit

NOW = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)
HOST = "example.com"
LISTING = f"https://{HOST}/campaigns"


def _grant(**overrides: Any) -> FetchGrant:
    defaults: dict[str, Any] = {
        "domain": HOST,
        "granted_by": "legal@example.com",
        "granted_on": date(2026, 8, 30),
        "evidence": "message id <abc123@example.com>, archived 2026-08-30",
        "scope_prefixes": ("/campaigns", "/c/"),
        "requests_per_minute": 20,
        "user_agent": "CROS/1.0 (+mailto:operator@example.org)",
    }
    defaults.update(overrides)
    return FetchGrant(**defaults)


# =============================================================================
# The grant itself: what may be written down
# =============================================================================


def test_a_grant_records_what_was_agreed() -> None:
    grant = _grant()

    assert grant.live
    assert grant.covers("/campaigns/spring")
    assert not grant.covers("/account/settings")


def test_a_grant_with_no_evidence_is_refused() -> None:
    """The failure mode of a permission system is a permission nobody can
    produce afterwards. Requiring evidence is what stops a grant from being
    somebody's memory of a conversation."""
    with pytest.raises(ValueError, match="written consent can be read"):
        _grant(evidence="yes")


def test_a_grant_must_state_its_scope() -> None:
    """A whole-site grant is legitimate and has to be written out, so that it is
    a thing somebody decided rather than a default nobody noticed."""
    with pytest.raises(ValueError, match="which paths it covers"):
        _grant(scope_prefixes=())

    assert _grant(scope_prefixes=("/",)).covers("/anything")


def test_a_grant_cannot_authorise_more_than_our_own_ceiling() -> None:
    """A platform that wrote "no rate limit" was being generous, not issuing an
    instruction to hammer them."""
    with pytest.raises(ValueError, match="requests_per_minute"):
        _grant(requests_per_minute=MAX_REQUESTS_PER_MINUTE + 1)


def test_a_grant_must_name_the_client_the_platform_will_see() -> None:
    with pytest.raises(ValueError, match="user-agent"):
        _grant(user_agent="  ")


def test_a_grant_covers_a_host_and_not_a_url() -> None:
    with pytest.raises(ValueError, match="a host"):
        _grant(domain="https://example.com/campaigns")


def test_a_grant_cannot_expire_before_it_was_made() -> None:
    with pytest.raises(ValueError, match="cannot expire"):
        _grant(expires_on=date(2026, 8, 1))


# =============================================================================
# May we fetch this URL
# =============================================================================


def _decide(url: str, *, grants: tuple[FetchGrant, ...] = (), now: datetime = NOW) -> Any:
    return may_fetch(url, grants={grant.domain: grant for grant in grants}, now=now)


def test_a_host_nobody_recorded_consent_for_is_not_fetched() -> None:
    """The default state of every platform, and not an error."""
    decision = _decide(LISTING)

    assert decision.verdict is ConsentVerdict.NO_GRANT
    assert not decision.allowed
    assert "written consent" in decision.reason


def test_a_granted_url_inside_the_scope_is_allowed() -> None:
    decision = _decide(LISTING, grants=(_grant(),))

    assert decision.allowed
    assert decision.grant is not None
    assert decision.grant.user_agent.startswith("CROS/")


def test_permission_to_read_a_listing_is_not_permission_to_read_a_site() -> None:
    decision = _decide(f"https://{HOST}/account/billing", grants=(_grant(),))

    assert decision.verdict is ConsentVerdict.OUT_OF_SCOPE


def test_consent_for_one_host_does_not_extend_to_its_subdomains() -> None:
    """A permission system that widens a grant on its own is not recording what
    was agreed."""
    decision = _decide(f"https://api.{HOST}/campaigns", grants=(_grant(),))

    assert decision.verdict is ConsentVerdict.NO_GRANT


def test_an_expired_grant_stops_being_a_permission() -> None:
    grant = _grant(expires_on=date(2026, 8, 31))

    assert _decide(LISTING, grants=(grant,), now=datetime(2026, 8, 31, 23, 0, tzinfo=UTC)).allowed
    later = _decide(LISTING, grants=(grant,), now=NOW)
    assert later.verdict is ConsentVerdict.EXPIRED


def test_a_revoked_grant_says_so_rather_than_looking_absent() -> None:
    """ "Consent was withdrawn on the 3rd" is a far better answer for an operator
    than "nobody ever recorded consent for this host"."""
    grant = _grant(
        revoked_at=datetime(2026, 8, 31, 9, 0, tzinfo=UTC),
        revoked_reason="they asked us to stop",
    )

    decision = _decide(LISTING, grants=(grant,))

    assert decision.verdict is ConsentVerdict.REVOKED
    assert "they asked us to stop" in decision.reason


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com/campaigns",
        "https://user:secret@example.com/campaigns",
    ],
)
def test_a_url_a_grant_cannot_rescue_is_refused_before_the_grant_is_read(url: str) -> None:
    decision = _decide(url, grants=(_grant(),))

    assert decision.verdict is ConsentVerdict.UNFETCHABLE


# =============================================================================
# What the site itself says
# =============================================================================


class _Robots:
    def __init__(self, body: str | None, *, fail: Exception | None = None) -> None:
        self._body = body
        self._fail = fail
        self.reads = 0

    def read(self, robots_url: str) -> str | None:
        self.reads += 1
        if self._fail is not None:
            raise self._fail
        return self._body


def test_robots_disallow_stops_a_fetch_a_grant_would_have_allowed() -> None:
    cache = RobotsCache(reader=_Robots("User-agent: *\nDisallow: /campaigns\n"))

    verdict = cache.allows(LISTING, user_agent="CROS/1.0")

    assert not verdict.allowed
    assert "robots.txt disallows" in verdict.reason


def test_a_site_that_publishes_no_restrictions_allows_everything() -> None:
    """An empty robots.txt is a statement the site made, and the one case the
    web's convention and this module agree on."""
    cache = RobotsCache(reader=_Robots(None))

    assert cache.allows(LISTING, user_agent="CROS/1.0").allowed


def test_an_unreadable_robots_file_refuses_rather_than_permits() -> None:
    """The convention that a missing file means "no restrictions" is right for a
    crawler and wrong here: a timeout is evidence of nothing."""
    cache = RobotsCache(reader=_Robots(None, fail=TimeoutError("connect")))

    verdict = cache.allows(LISTING, user_agent="CROS/1.0")

    assert not verdict.allowed
    assert "could not be read" in verdict.reason


def test_robots_is_read_once_per_origin() -> None:
    """Per run, not per page: the extra request is one per origin per sweep,
    which is what a rate-limit promise assumes."""
    reader = _Robots("User-agent: *\nAllow: /\n")
    cache = RobotsCache(reader=reader)

    cache.allows(f"https://{HOST}/campaigns/a", user_agent="CROS/1.0")
    cache.allows(f"https://{HOST}/campaigns/b", user_agent="CROS/1.0")

    assert reader.reads == 1


# =============================================================================
# Reading a page
# =============================================================================


def test_links_are_absolutised_and_de_fragmented() -> None:
    html = """
    <a href="/c/one">one</a>
    <a href="/c/one#terms">the same page</a>
    <a href="https://other.example/c/two">two</a>
    <a href="mailto:hi@example.com">not a page</a>
    <a href="javascript:void(0)">nor this</a>
    """

    links = links_in(html, base_url=LISTING)

    assert links == (f"https://{HOST}/c/one", "https://other.example/c/two")


_SITEMAP = f"""<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>https://{HOST}/c/spring</loc><lastmod>2026-09-01</lastmod></url>
  <url><loc>https://{HOST}/c/spring#terms</loc></url>
  <url><loc>https://{HOST}/terms</loc></url>
  <url><loc>/c/summer</loc></url>
  <url><loc></loc></url>
</urlset>
"""


def test_a_sitemap_is_recognised_by_its_root_element_not_its_url() -> None:
    """The extension is a convention; the element is the document saying what it
    is."""
    assert is_sitemap(_SITEMAP)
    assert is_sitemap('<?xml version="1.0"?><sitemapindex><sitemap/></sitemapindex>')
    assert not is_sitemap(_LISTING_PAGE)


def test_prose_quoting_a_sitemap_tag_is_not_one() -> None:
    """A page that mentions `<urlset` a hundred kilobytes down is prose about
    sitemaps, and reading its `<loc>`s would find links nobody can see."""
    page = "<html><body>" + ("padding " * 500) + "&lt;urlset&gt; explained</body></html>"

    assert not is_sitemap(page)


def test_locations_are_absolutised_and_de_fragmented_like_links() -> None:
    found = locations_in(_SITEMAP, base_url=f"https://{HOST}/sitemap.xml")

    assert found == (
        f"https://{HOST}/c/spring",
        f"https://{HOST}/terms",
        f"https://{HOST}/c/summer",
    )


def test_a_sitemap_yields_no_links_through_the_html_reader() -> None:
    """The reason these are two functions rather than one wider regex: an
    extractor that matched both would find links on documents that carry none of
    the kind it was asked for."""
    assert links_in(_SITEMAP, base_url=f"https://{HOST}/sitemap.xml") == ()


def test_scripts_and_styles_are_dropped_whole() -> None:
    """A minified stylesheet inlined into a brief is a thousand tokens of noise
    a model will try to make sense of."""
    text = strip_html("<style>.a{color:red}</style><p>Pays $1.20 per 1,000 views</p>")

    assert "color" not in text
    assert "Pays $1.20 per 1,000 views" in text


def test_a_page_with_no_title_says_so_by_being_empty() -> None:
    """Empty rather than a placeholder: a campaign whose title is unknown should
    reach a human looking unknown, not looking like one called "Untitled"."""
    assert page_title("<html><body>no head</body></html>") == ""
    assert page_title("<title> Spring  campaign </title>") == "Spring campaign"


class TestTheSiteNameInTheTitle:
    """Every clipping.net campaign reached the board as "Join Drake Campaign |
    CLIPPING | CLIPPING" - the site's own boilerplate, twice, on the line the
    operator reads first and beside a card that already names the site."""

    def test_the_sites_own_name_comes_off_the_end(self) -> None:
        assert (
            without_site_name(
                "Join Drake Campaign | CLIPPING | CLIPPING", url="https://clipping.net/c/drake"
            )
            == "Join Drake Campaign"
        )

    def test_a_trailing_word_that_is_not_the_site_stays(self) -> None:
        """The trim is "the site said its own name again", not "shorten this"."""
        title = "Sky: Children of the Light - Dear Van Gogh Clip"

        assert without_site_name(title, url="https://contentrewards.com/discover/x") == title

    def test_a_title_that_is_only_the_site_name_is_left_alone(self) -> None:
        """A poor title is still the one the page gave. An empty one is invented."""
        assert without_site_name("CLIPPING", url="https://clipping.net/c/x") == "CLIPPING"
        assert without_site_name("A | CLIPPING", url="https://clipping.net/c/x") == "A"

    def test_a_dash_inside_a_word_is_not_a_separator(self) -> None:
        assert (
            without_site_name("Top-tier clips-whop", url="https://whop.com/discover/a")
            == "Top-tier clips-whop"
        )
        assert (
            without_site_name("Top-tier clips - Whop", url="https://whop.com/discover/a")
            == "Top-tier clips"
        )

    def test_a_dash_in_the_middle_does_not_shield_the_site_name_at_the_end(self) -> None:
        """Two titles of seventy-nine survived the repair pass, and this was why:
        the scan runs left to right, so a spaced hyphen inside the title matched
        before the trailing pipe did and offered everything after it - pipes
        included - as the "trailing segment". That is not the site's name, so the
        trim stopped one separator too early and the boilerplate stayed."""
        for title, expected in (
            (
                "Join Clix & Lacy - TapCap x Clipping Campaign | CLIPPING | CLIPPING",
                "Join Clix & Lacy - TapCap x Clipping Campaign",
            ),
            (
                "Join JT - TikTok x Clipping Campaign | CLIPPING | CLIPPING",
                "Join JT - TikTok x Clipping Campaign",
            ),
        ):
            assert without_site_name(title, url="https://clipping.net/c/x") == expected

    def test_the_url_is_what_says_which_name_is_the_sites(self) -> None:
        """Without one, nothing is trimmed - the function has no opinion about
        which words are decoration, only about which one the host is called."""
        title = "Join Drake Campaign | CLIPPING"

        assert page_title(f"<title>{title}</title>") == title
        assert page_title(f"<title>{title}</title>", url="https://clipping.net/c/d") == (
            "Join Drake Campaign"
        )


# =============================================================================
# The source end to end
# =============================================================================

_CAMPAIGN_PAGE = (
    "<title>Spring clipping campaign</title>"
    "<p>" + ("Pay is $1.20 per 1,000 views, minimum 10,000. " * 8) + "</p>"
)
_LISTING_PAGE = (
    '<a href="/c/spring">Spring</a>'
    '<a href="/c/summer">Summer</a>'
    '<a href="/terms">Terms</a>'
    '<a href="/account/billing">Billing</a>'
)


class _Pages:
    """A site, and a record of what was asked of it."""

    def __init__(self, pages: dict[str, str]) -> None:
        self._pages = pages
        self.requested: list[str] = []
        self.agents: list[str] = []

    def __call__(self, url: str, user_agent: str) -> str | None:
        self.requested.append(url)
        self.agents.append(user_agent)
        if url.endswith("/robots.txt"):
            return self._pages.get(url)
        return self._pages.get(url)


def _site(**extra: str) -> _Pages:
    pages = {
        f"https://{HOST}/robots.txt": "User-agent: *\nAllow: /\n",
        LISTING: _LISTING_PAGE,
        f"https://{HOST}/c/spring": _CAMPAIGN_PAGE,
        f"https://{HOST}/c/summer": _CAMPAIGN_PAGE,
    }
    pages.update(extra)
    return _Pages(pages)


def _source(
    site: _Pages,
    *,
    grants: tuple[FetchGrant, ...] = (),
    plans: tuple[CrawlPlan, ...] | None = None,
    waits: list[float] | None = None,
    known: tuple[str, ...] | None = None,
) -> ListingIngestSource:
    return ListingIngestSource(
        grants=grants or (_grant(),),
        plans=plans
        if plans is not None
        else (CrawlPlan(listing_url=LISTING, campaign_path_pattern=r"^/c/"),),
        reader=PageReader(site),
        clock=FrozenClock(NOW),
        sleep=(waits if waits is not None else []).append,
        known_urls=None if known is None else lambda: known,
    )


def test_nothing_is_fetched_without_a_live_grant() -> None:
    """The whole subsystem's default, and the reason it cannot be turned on by
    accident."""
    site = _site()
    source = _source(site, grants=(_grant(revoked_at=NOW, revoked_reason="withdrawn"),))

    assert not source.supports_polling()
    with pytest.raises(UnsupportedCapabilityError):
        source.fetch()
    assert site.requested == []


def test_a_sweep_follows_only_the_links_the_plan_names() -> None:
    """A listing page also links to the terms, the login and the billing page,
    and following those would spend a promised rate limit on furniture."""
    site = _site()

    campaigns = _source(site).fetch()

    assert [campaign.url for campaign in campaigns] == [
        f"https://{HOST}/c/spring",
        f"https://{HOST}/c/summer",
    ]
    assert f"https://{HOST}/terms" not in site.requested


def test_a_plan_may_point_at_a_sitemap_and_follows_its_locations() -> None:
    """The listing the site publishes for machines, and on some platforms the
    only one that works: their campaign pages are linked by client-side
    JavaScript, so a fetched page carries no `href` to them at all."""
    sitemap_url = f"https://{HOST}/sitemap.xml"
    site = _site(**{sitemap_url: _SITEMAP})
    plan = CrawlPlan(listing_url=sitemap_url, campaign_path_pattern=r"^/c/")
    source = _source(
        site,
        grants=(_grant(scope_prefixes=("/c/", "/sitemap.xml")),),
        plans=(plan,),
    )

    campaigns = source.fetch()

    assert [campaign.url for campaign in campaigns] == [
        f"https://{HOST}/c/spring",
        f"https://{HOST}/c/summer",
    ]
    assert f"https://{HOST}/terms" not in site.requested


def test_a_sitemap_listing_outside_the_grant_is_refused_like_any_other_page() -> None:
    """Reading the index is a fetch too. A grant that covers the campaigns and
    not the sitemap does not quietly cover the sitemap."""
    sitemap_url = f"https://{HOST}/sitemap.xml"
    site = _site(**{sitemap_url: _SITEMAP})
    source = _source(
        site,
        grants=(_grant(scope_prefixes=("/c/",)),),
        plans=(CrawlPlan(listing_url=sitemap_url, campaign_path_pattern=r"^/c/"),),
    )

    assert source.fetch() == []
    assert sitemap_url not in site.requested


def test_a_link_outside_the_granted_scope_is_not_fetched_even_if_it_matches() -> None:
    """The pattern is ours and the scope is theirs, and theirs wins."""
    site = _site()
    narrow = _grant(scope_prefixes=("/campaigns",))

    campaigns = _source(site, grants=(narrow,)).fetch()

    assert campaigns == []
    assert f"https://{HOST}/c/spring" not in site.requested


def test_the_ceiling_bounds_one_sweep() -> None:
    site = _site()
    plan = CrawlPlan(listing_url=LISTING, campaign_path_pattern=r"^/c/", max_campaigns=1)

    campaigns = _source(site, plans=(plan,)).fetch()

    assert len(campaigns) == 1


def test_a_page_already_on_file_is_not_fetched_at_all() -> None:
    """Not merely discarded downstream: never asked for. This ingress claims on
    the URL alone, so a second read of one has nothing to teach - and the fetch
    it skips is that much more of a promised rate limit left for new pages."""
    site = _site()

    campaigns = _source(site, known=(f"https://{HOST}/c/spring",)).fetch()

    assert [campaign.url for campaign in campaigns] == [f"https://{HOST}/c/summer"]
    assert f"https://{HOST}/c/spring" not in site.requested


def test_the_ceiling_counts_pages_we_do_not_have() -> None:
    """The sitemap defect, as a test. A listing page is newest-first, so slicing
    the raw candidate list reads the newest 25 and tomorrow's arrivals push in
    at the top. A sitemap has no such order and does not change between fetches,
    so the old slice re-read the same first 25 URLs every sweep and entry 26 was
    not discovered late - it was unreachable. With the ceiling counting new
    pages, each sweep advances."""
    plan = CrawlPlan(listing_url=LISTING, campaign_path_pattern=r"^/c/", max_campaigns=1)

    first = _source(_site(), plans=(plan,)).fetch()
    assert [campaign.url for campaign in first] == [f"https://{HOST}/c/spring"]

    second = _source(_site(), plans=(plan,), known=(f"https://{HOST}/c/spring",)).fetch()

    assert [campaign.url for campaign in second] == [f"https://{HOST}/c/summer"]


def test_every_request_identifies_itself_as_the_grant_promised() -> None:
    """Consent is granted to an identifiable reader. A request that will not say
    who it is has not been authorised by anybody, whatever a record claims."""
    site = _site()

    _source(site).fetch()

    assert site.agents
    assert set(site.agents) == {_grant().user_agent}


def test_the_promised_rate_is_waited_for() -> None:
    """A rate limit here is a promise somebody made to obtain the consent, not a
    throttle protecting us."""
    waits: list[float] = []
    site = _site()

    _source(site, waits=waits).fetch()

    assert waits, "no wait was asked for between requests"
    # 20 a minute is one every three seconds.
    assert max(waits) <= 3.0


def test_a_thin_page_is_not_a_campaign() -> None:
    """Listing sites serve interstitials and "this campaign has ended" stubs
    with status 200, and each one would otherwise be parsed at a real price."""
    site = _site(**{f"https://{HOST}/c/summer": "<title>Gone</title><p>Ended</p>"})

    campaigns = _source(site).fetch()

    assert len(campaigns) == 1
    assert len(campaigns[0].raw_brief) >= MIN_PAGE_CHARS


def test_a_campaign_read_from_the_platform_itself_is_verified() -> None:
    """The strongest provenance any ingress here has: a mailbox can be spoofed
    and a Drive folder can be shared with a stranger; an origin cannot."""
    campaigns = _source(_site()).fetch()

    assert campaigns[0].metadata["trust"] == TrustLevel.VERIFIED
    assert HOST in campaigns[0].metadata["trust_reason"]
    assert campaigns[0].source == f"listing:{HOST}"


def test_a_listing_entry_that_changed_is_the_same_campaign() -> None:
    """The identity is the URL, and this is the line that cost real money.

    It was the URL plus a hash of the fetched page, copied from the Drive
    ingress - where it is right, because a file is a fixed document and an
    edited one is genuinely a new brief.

    A campaign page fetched live is not a fixed document. On 2026-09-08 an
    hourly sweep of these listings spent 1.80 USD in one hour out of a 4.83 USD
    balance, almost all of it re-parsing offers already on file: a page whose
    remaining budget ticks gets a fresh digest every sweep, so the same
    campaign is ingested and parsed again at about 0.05 USD a time. ForgeGUI
    entered three times in six hours, same URL, same parsed rate. That is what
    put discovery back behind a typed command.

    What is given up is stated in the code and is real: a rate that really does
    change no longer arrives as a second row on its own. ``content_sha256`` is
    what notices, and a re-parse spends money, so it is a human's call anyway.
    """
    first = _source(_site()).fetch()
    cheaper = _site(**{f"https://{HOST}/c/spring": _CAMPAIGN_PAGE.replace("$1.20", "$0.80")})

    second = _source(cheaper).fetch()

    assert first[0].url == second[0].url
    assert first[0].external_id == second[0].external_id == first[0].url
    # Not lost, only demoted: the hash is on the row for whoever compares.
    assert first[0].metadata["content_sha256"] != second[0].metadata["content_sha256"]


def test_a_disallowed_path_is_skipped_even_under_a_grant() -> None:
    site = _site(**{f"https://{HOST}/robots.txt": "User-agent: *\nDisallow: /c/\n"})

    campaigns = _source(site).fetch()

    assert campaigns == []


def test_a_grant_may_supersede_robots_when_somebody_recorded_that_it_does() -> None:
    """Two instructions from one organisation disagreeing is something a person
    resolves and writes down, never something the code infers."""
    site = _site(**{f"https://{HOST}/robots.txt": "User-agent: *\nDisallow: /c/\n"})

    campaigns = _source(site, grants=(_grant(overrides_robots=True),)).fetch()

    assert len(campaigns) == 2


def test_one_failing_listing_does_not_end_the_sweep() -> None:
    """A sweep that aborted on the first bad host would make discovery as
    fragile as its least reliable site."""
    other = _grant(domain="second.example", scope_prefixes=("/",))
    site = _site(
        **{
            "https://second.example/robots.txt": "User-agent: *\nAllow: /\n",
            "https://second.example/list": '<a href="/c/x">x</a>',
            "https://second.example/c/x": _CAMPAIGN_PAGE,
        }
    )
    plans = (
        CrawlPlan(listing_url="https://second.example/missing", campaign_path_pattern=r"^/c/"),
        CrawlPlan(listing_url="https://second.example/list", campaign_path_pattern=r"^/c/"),
    )

    campaigns = _source(site, grants=(other,), plans=plans).fetch()

    assert [campaign.url for campaign in campaigns] == ["https://second.example/c/x"]


def test_a_plan_refuses_a_pattern_that_is_not_a_regular_expression() -> None:
    """Caught at the keyboard of whoever typed it, rather than in a worker at
    three in the morning."""
    with pytest.raises(ValueError, match="regular expression"):
        CrawlPlan(listing_url=LISTING, campaign_path_pattern="^/c/[")

    assert re.compile(CrawlPlan(listing_url=LISTING, campaign_path_pattern=r"^/c/").matcher.pattern)
