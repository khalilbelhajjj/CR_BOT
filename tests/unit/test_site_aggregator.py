"""The aggregator: many clipping sites, declared in code, read under consent.

Three properties are worth a test here and the rest is the listing ingress's
suite, already written, still passing - which is the point of the extraction in
``guarded_read.py``.

* **A declaration is not a permission.** A site in the registry with no live
  grant is skipped, every sweep, and the sweep says so rather than returning an
  empty list that reads like a quiet market.
* **One bad site does not cost the others their sweep.** This is the whole
  reason an aggregator is worth building rather than eleven configurations.
* **Selectors find candidates; they never state terms.** What the parser gets is
  the campaign's own page, so a moved layout can only cost campaigns - it can
  never invent a rate.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime

import pytest

from cros.campaign.discovery.consent import FetchGrant
from cros.campaign.discovery.guarded_read import PageReader
from cros.campaign.discovery.site_source import (
    MIN_BRIEF_CHARS,
    SiteScrapeSource,
    listing_facts_of,
)
from cros.campaign.discovery.sites import (
    ClippingSiteScraper,
    SiteEntry,
    SiteSelectors,
    flight_payload,
    isolated_registry,
    looks_client_rendered,
    register_site,
    registered_sites,
    site,
)
from cros.campaign.discovery.trust import TrustLevel
from cros.core.clock import FrozenClock
from cros.core.errors import CrosError, UnsupportedCapabilityError

pytestmark = pytest.mark.unit

NOW = datetime(2026, 9, 18, 12, 0, tzinfo=UTC)

LISTING = """
<html><body>
  <div class="card"><h3>Gaming clips</h3><a href="/c/gaming">go</a>
    <p class="blurb">2 USD / 1k views</p></div>
  <div class="card"><h3>Gaming clips again</h3><a href="/c/gaming">image link</a>
    <p class="blurb">the same campaign, a second anchor</p></div>
  <div class="card"><h3>No link at all</h3><p class="blurb">unusable</p></div>
  <div class="card"><h3>Mail us</h3><a href="mailto:a@b.c">mail</a></div>
  <div class="card"><h3>Podcast clips</h3><a href="/c/podcast#terms">go</a>
    <p class="blurb">1 USD / 1k views</p></div>
  <div class="footer"><a href="/login">login</a></div>
</body></html>
"""

DETAIL = (
    "<html><title>From the page</title><body>"
    + ("Pays per thousand views. " * 20)
    + "</body></html>"
)


class _Site(ClippingSiteScraper):
    site_id = "example"
    display_name = "Example Clips"
    listing_url = "https://example.com/campaigns/"
    selectors = SiteSelectors(
        container="div.card", title="h3", link="a[href]", description="p.blurb"
    )


class _Ungranted(ClippingSiteScraper):
    site_id = "ungranted"
    display_name = "Nobody Asked Them"
    listing_url = "https://ungranted.example/campaigns/"
    selectors = SiteSelectors(container="div.card", title="h3", link="a[href]")


class _Exploding(ClippingSiteScraper):
    site_id = "exploding"
    display_name = "Moved Its Markup"
    listing_url = "https://exploding.example/campaigns/"
    selectors = SiteSelectors(container="div.card", title="h3", link="a[href]")

    def entries(self, html: str, *, base_url: str | None = None) -> tuple[SiteEntry, ...]:
        raise RuntimeError("this is what a redesigned site feels like")


class _ListingOnly(ClippingSiteScraper):
    site_id = "board"
    display_name = "A Board"
    listing_url = "https://board.example/"
    selectors = SiteSelectors(
        container="div.card", title="h3", link="a[href]", description="p.blurb"
    )
    reads_detail_pages = False


class _Rendered(ClippingSiteScraper):
    """A site whose campaigns are drawn after the document loads. Like Whop."""

    site_id = "rendered"
    display_name = "Drawn In A Browser"
    listing_url = "https://rendered.example/campaigns/"
    selectors = SiteSelectors(container="div.card", title="h3", link="a[href]")
    needs_javascript = True


def _grant(domain: str, **overrides: object) -> FetchGrant:
    defaults: dict[str, object] = {
        "domain": domain,
        "granted_by": "legal@example.com, 2026-09-01",
        "granted_on": date(2026, 9, 1),
        "evidence": "reply archived as message 1234",
        "scope_prefixes": ("/",),
        "requests_per_minute": 60,
        "user_agent": "CROS/1.0 (+contact)",
    }
    defaults.update(overrides)
    return FetchGrant(**defaults)  # type: ignore[arg-type]


def _reader(pages: dict[str, str] | None = None) -> PageReader:
    served = pages or {}

    def fetch(url: str, user_agent: str) -> str | None:
        if url.endswith("/robots.txt"):
            return ""
        if url in served:
            return served[url]
        if url.endswith("/campaigns/") or url.endswith("board.example/"):
            return LISTING
        return DETAIL

    return PageReader(fetch)


def _source(*scrapers: ClippingSiteScraper, grants: tuple[FetchGrant, ...]) -> SiteScrapeSource:
    return SiteScrapeSource(
        grants=grants,
        reader=_reader(),
        scrapers=scrapers,
        clock=FrozenClock(NOW),
        sleep=lambda _seconds: None,
    )


# --- The registry -----------------------------------------------------------


def test_a_site_is_added_by_declaring_it_and_nothing_else() -> None:
    """The extensibility claim, asserted rather than assumed."""
    with isolated_registry():

        @register_site
        class _New(ClippingSiteScraper):
            site_id = "brandnew"
            display_name = "Brand New"
            listing_url = "https://brandnew.example/jobs/"
            selectors = SiteSelectors(container="li", title="h4", link="a")

        assert [s.site_id for s in registered_sites()] == ["brandnew"]
        assert registered_sites()[0].domain == "brandnew.example"


def test_an_incomplete_declaration_is_refused_at_import_not_at_the_first_sweep() -> None:
    with pytest.raises(ValueError, match="site_id"):

        class _Nameless(ClippingSiteScraper):
            listing_url = "https://x.example/"
            selectors = SiteSelectors(container="li", title="h4", link="a")

    with pytest.raises(ValueError, match="https"):

        class _Insecure(ClippingSiteScraper):
            site_id = "insecure"
            listing_url = "http://x.example/"
            selectors = SiteSelectors(container="li", title="h4", link="a")


def test_two_sites_claiming_one_id_is_a_refusal_rather_than_a_silent_winner() -> None:
    with isolated_registry():

        @register_site
        class _First(ClippingSiteScraper):
            site_id = "clash"
            listing_url = "https://a.example/"
            selectors = SiteSelectors(container="li", title="h4", link="a")

        with pytest.raises(CrosError, match="claim site_id"):

            @register_site
            class _Second(ClippingSiteScraper):
                site_id = "clash"
                listing_url = "https://b.example/"
                selectors = SiteSelectors(container="li", title="h4", link="a")


# --- Selectors --------------------------------------------------------------


def test_selectors_find_candidates_and_drop_what_is_not_one() -> None:
    entries = _Site().entries(LISTING)

    assert [e.url for e in entries] == [
        "https://example.com/c/gaming",
        "https://example.com/c/podcast",
    ]
    # A card whose title and image both link to one campaign is one campaign;
    # a card with no link is not one; mailto: is not a page; a fragment names a
    # place on a page rather than a page.
    assert entries[0].title == "Gaming clips"
    assert entries[0].description == "2 USD / 1k views"


def test_a_moved_layout_finds_nothing_rather_than_finding_something_wrong() -> None:
    class _Moved(_Site):
        site_id = "moved"
        selectors = SiteSelectors(container="article.campaign", title="h1", link="a")

    assert _Moved().entries(LISTING) == ()


def test_a_site_may_drop_its_own_furniture() -> None:
    class _Picky(_Site):
        site_id = "picky"

        def accepts(self, entry: SiteEntry) -> bool:
            return "podcast" not in entry.url

    assert [e.url for e in _Picky().entries(LISTING)] == ["https://example.com/c/gaming"]


# --- The sweep --------------------------------------------------------------


def test_a_declared_site_with_no_grant_is_skipped_and_the_others_are_read() -> None:
    source = _source(_Site(), _Ungranted(), grants=(_grant("example.com"),))

    assert [s.site_id for s in source.permitted_sites()] == ["example"]
    found = source.fetch()
    assert {c.source for c in found} == {"site:example"}


def test_a_site_that_fails_does_not_cost_the_others_their_sweep() -> None:
    source = _source(
        _Exploding(),
        _Site(),
        grants=(_grant("exploding.example"), _grant("example.com")),
    )

    found = source.fetch()

    # The exploding site is first in the sweep order on purpose: a sweep that
    # aborted on its first bad host would return nothing at all here.
    assert len(found) == 2
    assert {c.title for c in found} == {"Gaming clips", "Podcast clips"}
    assert {c.source for c in found} == {"site:example"}


def test_the_brief_is_the_campaign_page_not_the_listing_blurb() -> None:
    """The property that stops a layout change from inventing a rate.

    The selectors choose which links to follow and what to call each campaign;
    the *terms* come from the page the link leads to, read verbatim and handed
    to the same brief parser every other ingress feeds. So a stale selector can
    only ever cost campaigns - it cannot produce one whose rate came from a
    blurb the layout moved.
    """
    found = _source(_Site(), grants=(_grant("example.com"),)).fetch()

    assert all("Pays per thousand views" in c.raw_brief for c in found)
    assert all("2 USD / 1k views" not in c.raw_brief for c in found)
    # The title does come from the listing, which is deliberate and different:
    # a card's heading is cleaner than a page <title> carrying site branding,
    # and a title decides nothing.
    assert {c.title for c in found} == {"Gaming clips", "Podcast clips"}


def test_a_listing_only_site_hands_over_the_blurb_it_declared_it_has() -> None:
    board = _ListingOnly()
    long_blurb = "x" * (MIN_BRIEF_CHARS + 10)

    entries = board.entries(
        f'<div class="card"><h3>Row</h3><a href="/c/1">go</a>'
        f'<p class="blurb">{long_blurb}</p></div>'
    )
    assert entries[0].has_brief

    source = SiteScrapeSource(
        grants=(_grant("board.example"),),
        reader=PageReader(
            lambda url, agent: (
                ""
                if url.endswith("robots.txt")
                else f'<div class="card"><h3>Row</h3><a href="/c/1">go</a>'
                f'<p class="blurb">{long_blurb}</p></div>'
            )
        ),
        scrapers=(board,),
        clock=FrozenClock(NOW),
        sleep=lambda _s: None,
    )
    found = source.fetch()
    assert len(found) == 1
    assert long_blurb in found[0].raw_brief


def test_a_campaign_read_from_the_platform_itself_is_verified() -> None:
    found = _source(_Site(), grants=(_grant("example.com"),)).fetch()

    assert found[0].metadata["trust"] == TrustLevel.VERIFIED
    assert "example.com" in found[0].metadata["trust_reason"]
    # Read by the Telegram alert, which names the site for a human.
    assert found[0].metadata["site_name"] == "Example Clips"


def test_the_listing_s_own_figures_are_carried_onto_the_campaign_in_order() -> None:
    """The write half of what a phone card and ``sites --show`` read.

    **A list, not thirteen keys.** ``extra`` is ``jsonb``, and Postgres sorts
    an object's keys by length then bytes - so under the old
    ``listing.<label>`` shape the figures came back "left, pays, brand, ...
    rate per 1k", with the one figure a person is looking for sorted to the
    bottom of thirteen. A board leads with the rate deliberately; that order is
    information and an array keeps it.
    """

    class _Board(_Site):
        site_id = "ordered"
        display_name = "Ordered Board"
        listing_url = "https://example.com/campaigns/"

        def entries(self, html: str, *, base_url: str | None = None) -> tuple[SiteEntry, ...]:
            return (
                SiteEntry(
                    site_id=self.site_id,
                    url="https://example.com/c/1",
                    title="Row",
                    facts={"rate per 1k": "$1.50", "left": "$4,200", "brand": "MrBeast"},
                ),
            )

    found = _source(_Board(), grants=(_grant("example.com"),)).fetch()

    assert found[0].metadata["listing_facts"] == [
        ["rate per 1k", "$1.50"],
        ["left", "$4,200"],
        ["brand", "MrBeast"],
    ]
    # And never as a figure CROS decided: the parser, the gates, the score and
    # the payout read the brief and the spec, never this.
    assert "rate" not in found[0].metadata


def test_a_row_written_in_the_old_shape_has_its_order_put_back() -> None:
    """The fifty-two campaigns already on file, read the way the board wrote them.

    ``jsonb`` re-sorted their keys by length, so "rate per 1k" - eleven
    characters and the first thing a person looks for - came back last of
    thirteen. The site still declares the order it prints them in, and that
    declaration is what recovers it.
    """
    legacy = {
        "site": "contentrewards",
        "listing.left": "$4,533",
        "listing.pays": "cpm",
        "listing.brand": "Yomi Denzel Clipping",
        "listing.budget used": "98%",
        "listing.rate per 1k": "$1",
    }

    assert [label for label, _value in listing_facts_of(legacy)] == [
        "brand",
        "rate per 1k",
        "pays",
        "budget used",
        "left",
    ]


def test_a_row_from_a_site_nobody_declares_any_more_keeps_its_figures() -> None:
    """Re-ordering is not filtering.

    A site removed from the registry, or a label it has stopped printing, has
    lost its order - which was already lost. Dropping the figures instead would
    be losing the campaign's only readable terms to a tidy-up.
    """
    facts = listing_facts_of({"site": "gone", "listing.rate per 1k": "$1", "listing.x": "y"})

    assert dict(facts) == {"rate per 1k": "$1", "x": "y"}

    known = listing_facts_of(
        {"site": "contentrewards", "listing.rate per 1k": "$1", "listing.mystery": "?"}
    )
    assert [label for label, _value in known] == ["rate per 1k", "mystery"]


def test_the_new_shape_is_never_re_sorted() -> None:
    """It arrived in the site's order and nothing has touched it since."""
    facts = listing_facts_of(
        {"site": "contentrewards", "listing_facts": [["left", "$1"], ["brand", "X"]]}
    )

    assert facts == (("left", "$1"), ("brand", "X"))


def test_a_page_that_changed_since_the_last_sweep_is_the_same_campaign() -> None:
    """The key is the URL, and on this ingress that is the right answer.

    It used to be the URL plus a hash of the brief, copied from the Drive and
    listing ingresses - where it is right, because an email is a fixed document
    and a changed one is genuinely a new offer.

    A campaign page fetched live is not a fixed document. Measured on
    contentrewards.com on 2026-09-19, two reads of one page twenty seconds
    apart differed in exactly two tokens: the budget spent and the budget
    remaining. Under the old key that was a new external_id, so a second sweep
    of twenty-five campaigns created eleven duplicates - eleven briefs somebody
    would be asked to decide about and pay to parse again.

    What is given up is stated in ``site_source.py`` and is real: a rate that
    really does change no longer arrives as a second row on its own. The
    content hash on the row is what notices that, and a re-parse is a human's
    dispatch either way, because it spends money.
    """
    first = _source(_Site(), grants=(_grant("example.com"),)).fetch()[0]

    moved_on = SiteScrapeSource(
        grants=(_grant("example.com"),),
        reader=_reader({"https://example.com/c/gaming": DETAIL.replace("Pays", "Now pays")}),
        scrapers=(_Site(),),
        clock=FrozenClock(NOW),
        sleep=lambda _s: None,
    ).fetch()[0]

    assert first.url == moved_on.url
    assert first.external_id == moved_on.external_id == first.url
    # Not lost, only demoted: the hash is on the row for whoever compares.
    assert first.metadata["content_sha256"] != moved_on.metadata["content_sha256"]


def test_no_live_grant_anywhere_refuses_rather_than_returning_nothing() -> None:
    source = _source(_Site(), grants=())

    assert source.supports_polling() is False
    with pytest.raises(UnsupportedCapabilityError, match="No live written consent"):
        source.fetch()


def test_a_revoked_grant_stops_a_site_being_read_at_the_next_sweep() -> None:
    revoked = _grant(
        "example.com",
        revoked_at=datetime(2026, 9, 10, tzinfo=UTC),
        revoked_reason="they asked us to stop",
    )
    source = _source(_Site(), grants=(revoked,))

    assert source.permitted_sites() == ()


# --- Listings that only exist in a browser ----------------------------------
#
# The fourth property, added 2026-09-19 after the shipped catalogue was checked
# against the live sites for the first time: **"found nothing" and "cannot be
# read at all" are different answers, and the registry has to be able to say
# which.** Whop's content-rewards listing fetched as 1,042,075 characters with
# no anchor to any campaign in it - the written consent of 2026-09-18 permits
# reading a page whose campaigns are not in the document. A sweep that kept
# fetching it every night would spend a promised rate limit to confirm that.


def _recording_reader(pages: dict[str, str]) -> tuple[PageReader, list[str]]:
    """A reader that remembers every URL it was asked for."""
    asked: list[str] = []

    def fetch(url: str, user_agent: str) -> str | None:
        asked.append(url)
        if url.endswith("/robots.txt"):
            return ""
        return pages.get(url, DETAIL)

    return PageReader(fetch), asked


def test_a_site_drawn_by_javascript_is_skipped_before_its_request_is_spent() -> None:
    """Declared, granted, and still never fetched - which is the point.

    The grant below is live. A sweep that read the listing anyway would be
    obeying consent and wasting it: the campaigns are not in the document, and
    the request comes off a rate limit somebody promised a platform in writing.
    """
    reader, asked = _recording_reader({})
    source = SiteScrapeSource(
        grants=(_grant("rendered.example"),),
        reader=reader,
        scrapers=(_Rendered(),),
        clock=FrozenClock(NOW),
        sleep=lambda _seconds: None,
    )

    assert source.fetch() == []
    assert asked == []


def test_a_site_drawn_by_javascript_does_not_cost_the_readable_ones_their_sweep() -> None:
    reader, asked = _recording_reader({"https://example.com/campaigns/": LISTING})
    source = SiteScrapeSource(
        grants=(_grant("rendered.example"), _grant("example.com")),
        reader=reader,
        scrapers=(_Rendered(), _Site()),
        clock=FrozenClock(NOW),
        sleep=lambda _seconds: None,
    )

    campaigns = source.fetch()

    assert [c.source for c in campaigns] == ["site:example", "site:example"]
    assert not any("rendered.example" in url for url in asked)


def test_an_application_shell_is_told_apart_from_a_page_that_moved_its_markup() -> None:
    """The signal is a large document whose every link goes to a bundle.

    A redesigned site still links to its campaigns; a shell links to its
    JavaScript. The two need different repairs - an inspector, or a renderer -
    so the warning has to name the right one.
    """
    shell = (
        "<html><head>"
        + "".join(f'<script src="/_next/static/chunk-{n}.js"></script>' for n in range(2000))
        + '</head><body><div id="root"></div>'
        + '<a href="/_next/asset.js">bundle</a><a href="#top">top</a>'
        + "</body></html>"
    )
    assert len(shell) > 50_000
    assert looks_client_rendered(shell) is True

    redesigned = shell.replace(
        '<div id="root"></div>',
        "".join(f'<a href="/campaigns/{n}">Campaign {n}</a>' for n in range(20)),
    )
    assert looks_client_rendered(redesigned) is False


def test_a_short_document_is_never_called_a_shell() -> None:
    """An error page, a redirect body, a 404 stub - all small, none a shell.

    Without this floor the detector would answer "client-rendered" for every
    tiny response, and the remediation printed to the operator would send them
    after a headless browser for a site that was merely down.
    """
    assert looks_client_rendered("<html><body>Service unavailable</body></html>") is False


# --- Campaigns that are in the document but not in the markup ---------------
#
# The correction to the section above, made the same day (2026-09-19).
# contentrewards.com was declared unreadable on the evidence that its listing
# has five anchors, all navigation. That evidence was real and the conclusion
# was wrong: its fifty campaigns are in the document, streamed as React
# server-component data inside script tags. "No anchors" is not "no campaigns",
# and a check that looks only where a CSS selector can see cannot tell the two
# apart.


def _streamed(*objects: str) -> str:
    """A page that streams its data the way a Next.js app does."""
    chunks = "".join(
        f"<script>self.__next_f.push([1,{json.dumps(obj)}])</script>" for obj in objects
    )
    return f"<html><head>{chunks}</head><body><div id=root></div></body></html>"


def _campaign_json(campaign_id: str, title: str, *, rate: str = "$$2") -> str:
    """One campaign as the real payload shapes it, rate and all."""
    return (
        f'{{"organizationId":"org-{campaign_id}","id":"{campaign_id}",'
        f'"isVerified":true,"platforms":["tiktok"],"submissionCountRaw":17023,'
        f'"title":{json.dumps(title)},"ratePer1kLabel":"{rate}","type":"cpm"}}'
    )


def test_a_page_that_streams_its_data_gives_it_up_and_one_that_does_not_gives_nothing() -> None:
    payload = flight_payload(_streamed('{"hello":"world"}'))

    assert payload == '{"hello":"world"}'
    # An application shell streams nothing, and neither does a plain page.
    assert flight_payload("<html><body><p>a page</p></body></html>") == ""


def test_a_streamed_title_keeps_its_accents() -> None:
    """The reason each chunk is decoded as JSON rather than by unicode_escape.

    ``unicode_escape`` decodes byte-by-byte and turns every multi-byte
    character into mojibake, which would corrupt exactly the campaigns whose
    titles say where they are from - and corrupt them silently, into a title
    that still looks like a title.
    """
    payload = flight_payload(_streamed('{"title":"FR Yomi Denzel Campagne Principale éà"}'))

    assert "Campagne Principale éà" in payload


def test_a_streamed_campaign_is_paired_with_its_own_id_never_the_neighbours() -> None:
    """The failure worth a test: a campaign whose brief is somebody else's.

    Every object in this payload carries an ``id``, and the campaigns' ids are
    outnumbered by the organisation and asset ids around them. A title is the
    one that follows its own id with no other id in between.
    """
    first = "11111111-1111-4111-8111-111111111111"
    second = "22222222-2222-4222-8222-222222222222"
    listing = _streamed(
        "["
        + _campaign_json(first, "Gaming clips")
        + ","
        + _campaign_json(second, "Podcast clips")
        + "]"
    )

    entries = site("contentrewards").entries(listing)

    assert [(e.title, e.url) for e in entries] == [
        ("Gaming clips", f"https://contentrewards.com/discover/{first}"),
        ("Podcast clips", f"https://contentrewards.com/discover/{second}"),
    ]


def test_a_streamed_rate_is_read_by_nothing() -> None:
    """The line the whole registry is built around, on the one site that could cross it.

    The rate is right there in the payload, beside the title, free. It stays
    there: what a candidate carries is where the campaign is, and the terms
    come from the campaign's own page through the same parser as every other
    ingress.
    """
    listing = _streamed(
        "[" + _campaign_json("33333333-3333-4333-8333-333333333333", "Ad", rate="$$9") + "]"
    )

    (entry,) = site("contentrewards").entries(listing)

    assert "9" not in entry.description
    assert entry.description == ""


def test_a_listing_that_streams_nothing_is_not_reported_as_a_quiet_market() -> None:
    assert site("contentrewards").entries("<html><body>maintenance</body></html>") == ()


def _vyro_json(slug: str, name: str, *, rate: float = 1.5, brand: str = "Unwell") -> str:
    """One Vyro campaign, nested the way the real payload nests it.

    Shaped from the listing saved on 2026-09-19: the rate and the budget each
    live one level down, which is the only thing about this board that needs
    more than a key lookup.
    """
    return json.dumps(
        {
            "id": "6aa43a7f316260ea7b860d7f",
            "slug": slug,
            "name": name,
            "type": "clipping",
            "goal": "views",
            "workspace": {"name": brand, "image": "https://cdn.vyro.com/x.png"},
            "targeting": {"languages": ["en"], "platforms": ["tiktok", "youtube"]},
            "payoutModel": {"model": "CPM", "payRate": rate},
            "budget": {"value": 15000, "spent": 573, "remaining": 14427},
        }
    )


def test_a_vyro_campaign_carries_the_nested_facts_the_board_prints() -> None:
    """The board's own claims, dug out of a payload that nests half of them."""
    listing = _streamed("[" + _vyro_json("fx-adults-s2-lgHLBft0", "FX: Adults") + "]")

    (entry,) = site("vyro").entries(listing)

    assert entry.title == "FX: Adults"
    assert entry.url == "https://vyro.com/campaigns/fx-adults-s2-lgHLBft0"
    assert entry.facts["brand"] == "Unwell"
    assert entry.facts["rate per 1k"] == "1.5"
    assert entry.facts["pays"] == "CPM"
    assert entry.facts["platforms"] == "tiktok, youtube"
    assert entry.facts["budget"] == "15,000"


def test_a_vyro_fact_the_board_did_not_print_is_absent_rather_than_empty() -> None:
    """A card shows what it has; a missing branch of the payload is not a fault."""
    listing = _streamed(
        '[{"slug":"bare-abc","name":"Bare","payoutModel":{"model":"CPM","payRate":2}}]'
    )

    (entry,) = site("vyro").entries(listing)

    assert entry.facts == {"rate per 1k": "2", "pays": "CPM"}
    assert "brand" not in entry.facts


def test_a_vyro_rate_is_read_by_nothing_either() -> None:
    """Same line as Content Rewards, on the board with the best rates in the survey."""
    listing = _streamed("[" + _vyro_json("rich-xyz", "Rich", rate=9.0) + "]")

    (entry,) = site("vyro").entries(listing)

    assert entry.description == ""


def test_vyro_is_declared_and_never_fetched_because_nobody_asked_yet() -> None:
    """The property the whole consent subsystem is for, on the site it costs most.

    Vyro is the best inventory in the survey and its ``robots.txt`` allows
    ``ClaudeBot`` outright - and its Terms forbid scraping in the same breath.
    One organisation saying both things is a question for a person, so until a
    grant exists this entry finds nothing, and the sweep says *why* it found
    nothing rather than reporting a quiet market.
    """
    source = _source(site("vyro"), grants=())

    assert source.permitted_sites() == ()
    with pytest.raises(UnsupportedCapabilityError):
        source.fetch()


def test_the_shipped_catalogue_is_registered_and_covers_no_host_by_default() -> None:
    """Importing the package declares sites; it grants nothing.

    Last in the file on purpose: it is also the check that the registry
    isolation above put the real catalogue back.
    """
    declared = registered_sites()

    assert {"contentrewards", "vyro"} <= {s.site_id for s in declared}
    # Both are readable by a plain fetch; neither is a renderer problem.
    assert {s.site_id for s in declared if s.needs_javascript} == set()
    # Removed 2026-09-19 and asserted so neither comes back without this line:
    # clipradar.io serves a parked GoDaddy page rather than a board, and whop's
    # listing exists only after JavaScript runs - its written authorisation of
    # 2026-09-18 is untouched and still on file, which is why the removal is
    # recorded here as an absence and not as a revocation.
    assert {"clipradar", "whop"}.isdisjoint({s.site_id for s in declared})
    # Declared and unreadable, which is the state this ships in.
    assert (
        SiteScrapeSource(grants=(), reader=_reader(), clock=FrozenClock(NOW)).permitted_sites()
        == ()
    )


# --- The brief, with the page's own furniture off ---------------------------
#
# The defect these cover, in one line: a campaign page's leaderboard is not a
# term of the offer, and a parser handed one records it as a clause it could
# not parse - which asks the operator to rule on somebody else's earnings.
# Measured on 2026-09-23 against the 59 contentrewards campaigns then stored:
# 61 of 127 unparsed clauses were page furniture.


_PAGE = (
    "Gaming Clips by Acme | Content Rewards [object Object] Back Join Campaign Sign in "
    "Acme Gaming Clips " + ("Post the clip and keep it live. " * 8) + "Budget $5,000 "
    "Top clippers Clippers in this campaign earn $29.83 on average. "
    "Rank 1 / 33 someone $833.69 Rank 2 / 33 another $604.06 "
    "12.2M views Views Views Submissions Submissions Sep 13 Sep 15"
)


class _Trimmed(_Site):
    site_id = "trimmed"
    brief_ends_at = ("Top clippers",)
    brief_starts_after = ("[object Object]", "Sign in")


def test_a_page_keeps_its_offer_and_loses_its_leaderboard() -> None:
    brief = _Trimmed().brief_from(_PAGE)

    assert brief.startswith("Acme Gaming Clips")
    assert "Post the clip and keep it live." in brief
    assert "Budget $5,000" in brief
    assert "Top clippers" not in brief
    assert "$833.69" not in brief
    assert "Submissions Sep 13" not in brief


def test_the_advertiser_and_the_title_survive_the_header_cut() -> None:
    """Cut at the *last* chrome landmark, not the first.

    Both are worth handing to the parser - on these sites the title routinely
    carries the rate - and they sit between the nav bar and the brief.
    """
    brief = _Trimmed().brief_from(_PAGE)

    assert "Join Campaign" not in brief
    assert "[object Object]" not in brief
    assert "Acme" in brief


def test_a_site_that_declares_no_landmarks_stores_the_page_whole() -> None:
    """The default, and what every site did before the hook existed."""
    assert _Site().brief_from(_PAGE) == _PAGE.strip()


def test_a_landmark_inside_the_brief_is_refused_rather_than_obeyed() -> None:
    """The failure mode that matters is a brief cut in half, not noise kept.

    A scoreboard on the end costs a person one glance. A trim that takes the
    terms with it costs them the offer, and nothing downstream would say so.
    """

    class _Greedy(_Site):
        site_id = "greedy"
        brief_ends_at = ("Post the clip",)

    assert _Greedy().brief_from(_PAGE) == _PAGE.strip()


def test_chrome_words_deeper_in_a_brief_are_the_brief_talking() -> None:
    """A "Sign in" a page down is a term of the offer, not a nav bar."""

    class _Header(_Site):
        site_id = "header"
        brief_starts_after = ("Sign in",)

    page = ("You must post daily. " * 20) + "Sign in to the sponsor portal before submitting."
    brief = _Header().brief_from(page)

    assert brief.startswith("You must post daily.")
    assert "sponsor portal" in brief


def test_an_ingested_brief_is_the_trimmed_one() -> None:
    """End to end: what reaches ``RawCampaign.raw_brief`` has no furniture."""
    source = SiteScrapeSource(
        grants=(_grant("example.com"),),
        reader=_reader({"https://example.com/c/gaming": f"<html><body>{_PAGE}</body></html>"}),
        scrapers=(_Trimmed(),),
        clock=FrozenClock(NOW),
        sleep=lambda _seconds: None,
    )

    briefs = {c.url: c.raw_brief for c in source.fetch()}

    assert "Top clippers" not in briefs["https://example.com/c/gaming"]
    assert "Post the clip and keep it live." in briefs["https://example.com/c/gaming"]


def test_content_rewards_declares_where_its_page_stops_being_a_brief() -> None:
    """The shipped declaration, against the shape a real page has."""
    scraper = site("contentrewards")

    assert scraper.brief_ends_at == ("Top clippers",)
    brief = scraper.brief_from(_PAGE)
    assert "Rank 1 / 33" not in brief
    assert "Post the clip and keep it live." in brief
