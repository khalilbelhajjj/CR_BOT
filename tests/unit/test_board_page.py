"""What the board says, with no database in sight.

The board is a *rendering* of things the control plane already produced, so
what is worth holding down here is the rendering's own judgements - the ones a
person reads and acts on:

* **an absent rate is words, never a zero.** "Not read yet" and "no rate
  stated" are opposite facts about a campaign and only one of them is a reason
  to skip it; a ``0.00`` in that slot would say the worst thing about the best
  case.
* **every string on the page came from somebody else's web page**, so the
  escaping is asserted against a title that is an attempt.
* **a question is found by its flag**, not by being last. A press can say
  several things and only one of them is the thing the operator has to answer.

The store and the routes are in ``tests/integration/test_board.py``: buckets
are a ``WHERE`` clause and a press is a transaction, and neither can be
honestly tested against a fake.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from fastapi import HTTPException

from cros.api import board as page
from cros.control.views import BoardPage, BoardPulse, BoardRow, CampaignView
from cros.control.web import WEB_CHAT_ID, WebNotifier
from cros.core.domain.enums import (
    CampaignState,
    ConfidenceLevel,
    ContentType,
    SaturationLevel,
    ScoreVerdict,
)
from cros.core.domain.rules_spec import PayoutModel
from cros.core.economics.models import CampaignScore
from cros.core.ports.notification import ActionButton, DeliveredMessage, OutboundMessage
from cros.core.ports.usage import Money
from cros.core.scoring.models import Blocker, BlockerKind, Recommendation, ScoreCard

NOW = datetime(2026, 9, 22, 12, 0, tzinfo=UTC)


def _row(**kwargs: object) -> BoardRow:
    view_fields = {
        "campaign_id": uuid.uuid4(),
        "title": "A campaign",
        "state": "REVIEW_REQUIRED",
    }
    for key in (
        "campaign_id",
        "title",
        "state",
        "url",
        "state_reason",
        "ends_at",
        "unparsed_clauses",
        "score",
        "score_is_estimate",
    ):
        if key in kwargs:
            view_fields[key] = kwargs.pop(key)  # type: ignore[assignment]
    return BoardRow(
        view=CampaignView(**view_fields),  # type: ignore[arg-type]
        site_name=str(kwargs.pop("site_name", "Content Rewards")),
        source=str(kwargs.pop("source", "listing:contentrewards.com")),
        discovered_at=kwargs.pop("discovered_at", NOW - timedelta(days=1)),  # type: ignore[arg-type]
        **kwargs,  # type: ignore[arg-type]
    )


# =============================================================================
# The rate, and the two absences it can have
# =============================================================================


def test_an_unread_brief_says_so_rather_than_showing_a_zero() -> None:
    cell = page._rate_cell(_row(parsed=False))
    assert "not read yet" in cell
    assert "0.00" not in cell


def test_a_brief_that_quantified_nothing_is_a_different_sentence() -> None:
    """The loud one. Somebody paid to read this and it states no rate."""
    cell = page._rate_cell(_row(parsed=True))
    assert "no rate stated" in cell
    assert "not read yet" not in cell


def test_a_rate_is_printed_with_its_currency_and_its_unit() -> None:
    cell = page._rate_cell(
        _row(parsed=True, rate=Decimal("1.75"), currency="USD", payout_model="PER_THOUSAND_VIEWS")
    )
    assert "1.75" in cell
    assert "USD" in cell
    # The unit is a phrase, not the constant's name. The card printed
    # "per_thousand_views" on every clipping campaign until 2026-09-25.
    assert "per 1k views" in cell
    assert "per_thousand_views" not in cell


def test_a_campaign_paying_different_amounts_is_shown_as_a_range() -> None:
    """``row.rate`` is the lowest platform rate by ``PayoutTerms``' own rule,
    which is right for a gate pricing the worst case and wrong as a headline.

    Measured on the campaigns on file 2026-09-29: 118 carry more than one
    platform rate and 16 of those differ, the widest by a factor of ten - so the
    card read "0.10" in its largest type for a campaign paying 1.00 on
    Instagram, and an operator scanning the board skips it.
    """
    cell = page._rate_cell(
        _row(
            parsed=True,
            rate=Decimal("0.10"),
            payout_model="PER_THOUSAND_VIEWS",
            platform_rates=(
                ("tiktok", Decimal("0.30")),
                ("instagram", Decimal("1.00")),
                ("youtube", Decimal("0.10")),
            ),
        )
    )

    assert "0.10&ndash;1.00" in cell
    # And the platforms still stand underneath, because the range says how far
    # apart they are and not which platform is which.
    assert "instagram 1.00" in cell


def test_platforms_that_all_pay_the_same_keep_the_single_figure() -> None:
    """A range where both ends are equal is a worse way of printing one number."""
    cell = page._rate_cell(
        _row(
            parsed=True,
            rate=Decimal("1.50"),
            payout_model="PER_THOUSAND_VIEWS",
            platform_rates=(("tiktok", Decimal("1.50")), ("youtube", Decimal("1.50"))),
        )
    )

    assert "&ndash;" not in cell
    assert "1.50" in cell


def test_one_platform_is_not_a_range_either() -> None:
    cell = page._rate_cell(
        _row(
            parsed=True,
            rate=Decimal("2.00"),
            payout_model="PER_THOUSAND_VIEWS",
            platform_rates=(("tiktok", Decimal("2.00")),),
        )
    )

    assert "&ndash;" not in cell


def test_every_payout_model_has_words_of_its_own() -> None:
    """Each one reaches the card, so each one has to read as something a person
    would say. An unmapped model is the interesting case - see below."""
    units = {
        model: page._rate_cell(_row(parsed=True, rate=Decimal("2"), payout_model=model))
        for model in ("PER_THOUSAND_VIEWS", "FLAT_PER_POST", "PER_ACCEPTED_SUBMISSION", "TIERED")
    }

    assert all("_" not in cell.split('class="unit">')[1].split("<")[0] for cell in units.values())
    assert len({cell.split('class="unit">')[1] for cell in units.values()}) == len(units)


def test_a_payout_model_nobody_wrote_a_phrase_for_reads_awkwardly_rather_than_wrongly() -> None:
    """The fallback must not quietly borrow another model's words: a rate whose
    unit is unknown is a rate an operator should look twice at."""
    cell = page._rate_cell(_row(parsed=True, rate=Decimal("2"), payout_model="PER_FORTNIGHT"))

    assert "per fortnight" in cell


def test_per_platform_rates_are_shown_beside_the_one_the_card_leads_with() -> None:
    """A clipping campaign pays three numbers and the card leads with the
    lowest - ``PayoutTerms``' own rule. Showing only that one would read as the
    campaign paying 1.50 everywhere, which is wrong about two platforms."""
    cell = page._rate_cell(
        _row(
            parsed=True,
            rate=Decimal("1.50"),
            payout_model="PER_THOUSAND_VIEWS",
            platform_rates=(
                ("tiktok", Decimal("1.75")),
                ("instagram", Decimal("1.50")),
                ("youtube", Decimal("1.75")),
            ),
        )
    )
    assert "tiktok 1.75" in cell
    assert "instagram 1.50" in cell


# =============================================================================
# Everything here came from a web page somebody else controls
# =============================================================================


def test_a_hostile_title_cannot_close_the_card() -> None:
    row = _row(title='</h2><script>alert(1)</script><h2 class="', parsed=False)
    card = page._card(row, NOW)
    assert "<script>" not in card
    assert "&lt;script&gt;" in card


def test_a_hostile_listing_label_is_escaped_too() -> None:
    row = _row(parsed=False, listing_facts=(("<img src=x onerror=1>", "83 left"),))
    card = page._card(row, NOW)
    assert "<img" not in card
    assert "&lt;img" in card


def test_a_url_that_is_not_a_url_cannot_break_out_of_the_attribute() -> None:
    row = _row(url='" onmouseover="steal()', parsed=False)
    card = page._card(row, NOW)
    assert 'onmouseover="steal()"' not in card


# =============================================================================
# The materials, on the face of the card
#
# Where the footage and the rules are. The card cannot be approved honestly by
# somebody who has not opened them, so they are printed in the card body rather
# than behind the Decide button - once, not twice: the panel drew them over the
# buttons for a day and put the same link on screen two ways.
# =============================================================================

MATS = (("Google Drive", "https://drive.google.com/drive/folders/ABC123"),)


def test_the_materials_are_printed_without_anything_having_to_be_opened() -> None:
    card = page._card(_row(parsed=True, materials=MATS), NOW)
    assert "https://drive.google.com/drive/folders/ABC123" in card
    assert ">Google Drive</a>" in card


def test_the_materials_come_before_the_figures_and_before_the_decision() -> None:
    """Read the folder, then decide - so the link is above both the site's
    figures and the button that opens the panel, not below them."""
    card = page._card(_row(parsed=True, materials=MATS, listing_facts=(("Spots", "83 left"),)), NOW)
    assert card.index('class="mats"') < card.index('class="listing"') < card.index("<footer>")


def test_a_material_link_opens_away_from_the_board_and_tells_it_nothing() -> None:
    """These addresses come off a page nobody here controls."""
    card = page._card(_row(parsed=True, materials=MATS), NOW)
    assert 'target="_blank"' in card
    assert 'rel="noopener noreferrer"' in card


def test_a_hostile_material_url_cannot_break_out_of_the_attribute() -> None:
    row = _row(parsed=True, materials=(("Folder", '" onmouseover="steal()'),))
    card = page._card(row, NOW)
    assert 'onmouseover="steal()"' not in card


def test_a_campaign_with_nothing_attached_prints_no_materials_row() -> None:
    """Not an empty row with a heading over it - a heading saying "materials"
    above nothing reads as materials that failed to load."""
    card = page._card(_row(parsed=True), NOW)
    assert 'class="mats"' not in card


# =============================================================================
# The pill, the window, and what the card says when it knows nothing
# =============================================================================


def test_a_campaign_waiting_on_a_person_is_marked_differently_from_a_dead_one() -> None:
    waiting = page._pill(_row(state="REVIEW_REQUIRED"))
    dead = page._pill(_row(state="HUMAN_REJECTED"))
    assert "pill wait" in waiting
    assert "pill dead" in dead


def test_an_unparsed_deadline_says_it_is_unknown_rather_than_showing_none() -> None:
    card = page._card(_row(parsed=False), NOW)
    assert "no end date" in card


def test_a_deadline_is_counted_in_whole_days() -> None:
    card = page._card(_row(parsed=True, ends_at=NOW + timedelta(days=3, hours=2)), NOW)
    assert "3d left" in card


def test_the_card_says_when_the_campaign_was_found_to_the_minute() -> None:
    found = datetime(2026, 9, 20, 7, 5, tzinfo=UTC)
    card = page._card(_row(discovered_at=found), NOW)
    assert f'<time class="found" datetime="{found.isoformat()}">' in card
    # The server's text is the UTC fallback; the page repaints it locally.
    assert "20 Sep 2026, 07:05 UTC" in card


def test_a_campaign_found_today_is_marked_new_and_an_older_one_is_not() -> None:
    fresh = page._card(_row(discovered_at=NOW - timedelta(hours=3)), NOW)
    old = page._card(_row(discovered_at=NOW - timedelta(days=2)), NOW)
    assert 'class="new"' in fresh
    assert 'class="new"' not in old


def test_the_new_badge_is_re_judged_in_the_viewer_clock() -> None:
    # A tab left open overnight must stop calling yesterday's campaigns new.
    served = page._page(BoardPage(rows=(), total=0, counts={}), BoardPulse())
    assert f">= {page._NEW_FOR_MS}" in served
    assert "time.found[datetime]" in served


def test_a_campaign_nobody_has_read_says_so_on_its_face() -> None:
    card = page._card(_row(parsed=False), NOW)
    assert "Nobody has read this brief yet" in card


def test_a_brief_with_extra_clauses_is_flagged_by_count_not_as_a_failure() -> None:
    """Not "not fully understood" - the parser mapped every field it has a
    schema slot for (rate included, right here) and is only naming what is
    left over. Saying "not understood" would read as a parsing failure on
    nearly every real brief, since almost all of them have at least one
    clause outside the schema (a bio link, an overlay, a pinned comment)."""
    card = page._card(
        _row(parsed=True, needs_review=True, rate=Decimal("1"), unparsed_clauses=("a", "b")),
        NOW,
    )
    assert "not fully understood" not in card
    assert "2 extra clauses to read" in card


def test_a_single_extra_clause_is_not_pluralised() -> None:
    card = page._card(
        _row(parsed=True, needs_review=True, rate=Decimal("1"), unparsed_clauses=("a",)),
        NOW,
    )
    assert "1 extra clause to read" in card


def test_needs_review_with_no_unparsed_clause_means_the_payout_itself_is_unclear() -> None:
    """The other way ``requires_human_review()`` can be true: no leftover
    clause, but the payout was never quantified - a different problem, so a
    different sentence, not the same flag reused for two different facts."""
    card = page._card(_row(parsed=True, needs_review=True), NOW)
    assert "no rate stated in the brief" in card


# =============================================================================
# The page shell
# =============================================================================


def test_the_headline_counts_what_is_waiting_on_the_operator() -> None:
    html = page._page(
        BoardPage(rows=(_row(),), total=1, counts={"waiting": 4, "open": 9, "all": 9}),
        BoardPulse(),
    )
    assert "4 campaigns waiting on you" in html


def test_one_waiting_campaign_is_not_called_campaigns() -> None:
    html = page._page(BoardPage(rows=(_row(),), total=1, counts={"waiting": 1}), BoardPulse())
    assert "1 campaign waiting on you" in html


def test_an_empty_board_says_what_fills_it() -> None:
    html = page._page(BoardPage(rows=(), total=0, counts={}), BoardPulse())
    assert "No campaign matches" in html
    assert "Refresh" in html


def test_the_token_reaches_the_page_so_the_page_can_act() -> None:
    html = page._page(BoardPage(rows=(), total=0, counts={}), BoardPulse())
    assert page.board_token() in html


# =============================================================================
# New campaigns, appearing without anybody pressing anything
#
# The operator asked for a button that goes and looks, and for what it finds to
# turn up on its own. The button is half of that; the other half is the tab
# knowing it has gone stale, which is what the fingerprint is for.
# =============================================================================


def test_the_page_carries_a_button_that_goes_and_looks_now() -> None:
    html = page._page(BoardPage(rows=(), total=0, counts={}), BoardPulse())

    assert 'id="look"' in html
    assert "/board/refresh" in html


def test_the_page_is_served_with_the_fingerprint_of_the_board_it_shows() -> None:
    """The comparison the reload rests on. A page rendered without it would
    either reload for ever or never notice a campaign arriving."""
    beat = BoardPulse(
        counts={"all": 3, "open": 3},
        newest_discovery=NOW,
        latest_change=NOW - timedelta(hours=1),
    )

    html = page._page(BoardPage(rows=(), total=0, counts={}), beat)

    assert f"const SEEN = {json.dumps(beat.fingerprint)}" in html
    assert "/board/pulse" in html


def test_the_tab_does_not_reload_out_from_under_an_open_card() -> None:
    """One of those inputs is a clearance reason, which is the only record of
    why a flag was released. The board waits rather than discarding a sentence
    somebody is in the middle of writing."""
    html = page._page(BoardPage(rows=(), total=0, counts={}), BoardPulse())

    assert "function busy()" in html
    assert "if (!busy()) { location.reload(); return; }" in html


class TestTheBoardsFingerprint:
    """What "the board changed" means, in one place both the page and the
    polling endpoint read."""

    def test_a_campaign_arriving_changes_it(self) -> None:
        before = BoardPulse(counts={"all": 2, "unread": 0}, newest_discovery=NOW)
        after = BoardPulse(
            counts={"all": 3, "unread": 1}, newest_discovery=NOW + timedelta(minutes=1)
        )

        assert before.fingerprint != after.fingerprint

    def test_a_campaign_being_read_changes_it_without_the_count_moving(self) -> None:
        """The case a count alone misses: the sweeper parsed a campaign and the
        gate parked it again. Same total, same bucket, a rate on the row where
        there was none - which is the whole reason the operator is watching."""
        before = BoardPulse(counts={"all": 3, "waiting": 1}, latest_change=NOW)
        after = BoardPulse(
            counts={"all": 3, "waiting": 1}, latest_change=NOW + timedelta(minutes=2)
        )

        assert before.fingerprint != after.fingerprint

    def test_an_unchanged_board_has_an_unchanged_fingerprint(self) -> None:
        """The other half: a fingerprint that moved on its own would reload the
        page every fifteen seconds for ever."""
        counts = {"all": 3, "open": 2, "waiting": 1, "unread": 0}

        assert (
            BoardPulse(counts=counts, newest_discovery=NOW, latest_change=NOW).fingerprint
            == BoardPulse(counts=counts, newest_discovery=NOW, latest_change=NOW).fingerprint
        )

    def test_an_empty_board_has_one_too(self) -> None:
        assert BoardPulse().fingerprint


class TestWhatARefreshSays:
    """A press reports both halves - what is being read and what is not.

    "Refresh found nothing" and "nothing was looked at, because the mailbox is
    switched off" are different facts, and an operator who cannot tell them
    apart presses the button all afternoon.
    """

    def test_it_names_what_is_being_read(self) -> None:
        message = page._refresh_message(["the listing pages"], [])

        assert "the listing pages" in message
        assert "by themselves" in message

    def test_it_names_what_is_switched_off_as_well(self) -> None:
        message = page._refresh_message(
            ["the listing pages"],
            [{"what": "the brief mailbox", "why": "CROS_DISCOVERY_POLL_ENABLED is off"}],
        )

        assert "the listing pages" in message
        assert "the brief mailbox" in message
        assert "CROS_DISCOVERY_POLL_ENABLED is off" in message

    def test_a_deployment_watching_nothing_says_so_rather_than_looking_busy(self) -> None:
        message = page._refresh_message(
            [], [{"what": "the aggregator sites", "why": "CROS_SITE_SCRAPE_ENABLED is off"}]
        )

        assert "Nothing is being watched" in message
        assert "CROS_SITE_SCRAPE_ENABLED is off" in message


# =============================================================================
# The notifier: a page is not a chat
# =============================================================================


def test_every_message_gets_its_own_address_to_be_answered_at() -> None:
    notifier = WebNotifier()
    first = notifier.send(OutboundMessage(text="one"))
    second = notifier.send(OutboundMessage(text="two"))
    assert first.message_id != second.message_id
    assert first.chat_id == second.chat_id == WEB_CHAT_ID


def test_an_edit_replaces_the_message_it_names() -> None:
    notifier = WebNotifier()
    delivered = notifier.send(OutboundMessage(text="with buttons"))
    notifier.edit(delivered, OutboundMessage(text="buttons stripped"))
    assert notifier.texts() == ("buttons stripped",)


def test_an_edit_of_a_message_from_another_request_is_kept_not_dropped() -> None:
    """The ordinary case: the card was drawn by an earlier HTTP request, so
    this process never sent it. What the control plane said about it is still
    the thing the operator needs to read."""
    notifier = WebNotifier()
    notifier.edit(DeliveredMessage(chat_id=WEB_CHAT_ID, message_id=404), OutboundMessage(text="x"))
    assert notifier.texts() == ("x",)


def test_a_browser_is_handed_links_rather_than_bytes() -> None:
    assert WebNotifier().fetches_media_urls is True


# =============================================================================
# Reading the control plane's answer
# =============================================================================


def test_the_card_is_the_last_message_and_the_rest_is_context() -> None:
    """``present`` sends the unparsed clauses first and the card last. Folding
    them together would bury the buttons under a page of obligations."""
    notifier = WebNotifier()
    notifier.send(OutboundMessage(text="clause one"))
    notifier.send(
        OutboundMessage(text="the card", buttons=(ActionButton(uuid.uuid4(), "Re-run gates"),))
    )
    spoken = page._spoken(notifier)
    assert spoken["card"] == "the card"
    assert spoken["notes"] == ["clause one"]
    assert [button["label"] for button in spoken["buttons"]] == ["Re-run gates"]


def test_a_question_is_found_by_its_flag_not_by_being_last() -> None:
    notifier = WebNotifier()
    notifier.send(OutboundMessage(text="why?", force_reply=True, input_placeholder="a reason"))
    notifier.send(OutboundMessage(text="a later, unrelated message"))
    question = page._question(notifier)
    assert question is not None
    assert question["text"] == "why?"
    assert question["placeholder"] == "a reason"


def test_a_press_that_asked_nothing_reports_no_question() -> None:
    notifier = WebNotifier()
    notifier.send(OutboundMessage(text="moved"))
    assert page._question(notifier) is None


def test_nothing_said_is_not_an_error() -> None:
    assert page._spoken(WebNotifier())["card"] is None


# =============================================================================
# One navigation bar, on every page
# =============================================================================


class TestTheNavigationIsTheSameEverywhere:
    """Pressing a link in a nav must move you within the site, not hand you a
    different site.

    It did the second thing: the clip queue drew "Campaigns / Money / JSON" -
    three links, its own names for two of the four pages, and no way at all to
    reach Accounts - while the board and the accounts page drew four and the
    ledger drew four somewhere else on the screen. Reported 2026-09-25 in
    exactly those terms: pressing Clips gives you a new navbar.
    """

    def test_every_page_offers_the_same_pages_in_the_same_order(self) -> None:
        bars = [page._nav(path) for path, _ in page.NAV_PAGES]

        for bar in bars:
            for path, label in page.NAV_PAGES:
                assert f'href="{path}"' in bar
                assert f">{label}</a>" in bar

    def test_each_page_marks_itself_and_only_itself(self) -> None:
        for path, _ in page.NAV_PAGES:
            bar = page._nav(path)
            assert bar.count('class="on"') == 1
            assert f'<a class="on" href="{path}">' in bar

    def test_a_page_that_is_not_in_the_bar_marks_nothing(self) -> None:
        """A sub-page borrowing the bar should show no false "you are here"."""
        assert 'class="on"' not in page._nav("/board/clips")

    @staticmethod
    def _rendered() -> dict[str, str]:
        """Every page that draws the bar, rendered, with no database in sight.

        All four ``_page`` functions are pure - they take what the route already
        read - which is what makes this assertable here rather than against a
        live board.
        """
        from datetime import UTC
        from datetime import datetime as dt

        from cros.api import account, accounts, clips, dashboard, make, montage
        from cros.core.attention import Attention
        from cros.core.economics.ledger import Ledger
        from cros.infrastructure.postgres.users import ADMIN, MAKER, SignedIn

        return {
            "/board": page._page(BoardPage(rows=(), total=0, counts={}), BoardPulse()),
            "/montage": montage._page([], [], ()),
            "/clips": clips._page({"total": 0, "clips": [], "offset": 0, "next_offset": None}),
            "/dashboard": dashboard._page(Ledger(at=dt.now(UTC)), Attention()),
            "/accounts": accounts._page([]),
            "/make": make._page(
                [],
                viewer=SignedIn(uuid.uuid4(), "sami@x.invalid", "Sami", MAKER),
                makers=[],
                own_pc_online=False,
            ),
            "/account/agent": account._page(
                [],
                viewer=SignedIn(uuid.uuid4(), "boss@x.invalid", "Boss", ADMIN),
                now=dt.now(UTC),
            ),
        }

    def test_every_page_draws_the_bar_in_the_document_and_not_in_its_stylesheet(self) -> None:
        """The failure this catches was invisible to every test above, because
        every test above called ``_nav`` directly.

        The board interpolated it *inside* its ``<style>`` block - one line too
        early, in the middle of a CSS rule - so the page that matters most drew
        no navigation at all while the other three drew theirs, and the rule it
        landed in stopped applying. Asserting the bar is in the body is the only
        version of "the nav is on every page" that could have noticed.
        """
        for path, html in self._rendered().items():
            assert '<nav class="cros">' in html, f"{path} draws no navigation bar"
            body = html.split("</style>", 1)[-1]
            assert '<nav class="cros">' in body, (
                f"{path} has its navigation bar inside the stylesheet, where a "
                "browser draws nothing"
            )

    def test_each_page_marks_its_own_entry_when_rendered(self) -> None:
        """And it is *its own* bar, not a copy of somebody else's - the second
        half of the same defect, where a page draws a bar that says you are
        somewhere you are not."""
        for path, html in self._rendered().items():
            assert f'<a class="on" href="{path}">' in html

    def test_the_raw_endpoints_are_named_for_the_documents_they_answer(self) -> None:
        """ "Status" used to sit between "Accounts" and "JSON" reading exactly
        like the pages beside it, and dropped whoever pressed it into a raw
        document on a white background."""
        bar = page._nav("/board", ("/board.json?bucket=open", "board.json"))

        assert 'class="raw" href="/status">status.json</a>' in bar
        assert 'class="raw" href="/board.json?bucket=open">board.json</a>' in bar
        assert ">Status</a>" not in bar


# =============================================================================
# The verdict on the card, and whether it is the gate's or an estimate
# =============================================================================


def _score(
    *,
    verdict: ScoreVerdict = ScoreVerdict.VIABLE,
    break_even: int | None = 1167,
) -> CampaignScore:
    return CampaignScore(
        verdict=verdict,
        content_type=ContentType.CREATIVE_CLIP,
        payout_model=PayoutModel.PER_THOUSAND_VIEWS,
        currency="USD",
        cost_per_clip=Money(Decimal("0.42"), "USD"),
        revenue_per_unit=Money(Decimal("2.00"), "USD"),
        margin_per_unit=None,
        break_even_views=break_even,
        brief_minimum_views=None,
        capacity_posts=18,
        saturation=SaturationLevel.UNKNOWN,
        confidence=ConfidenceLevel.NO_DATA,
        observation_count=0,
        expected_value=None,
        factors=(),
        policy_version="test+000000000000",
        scored_at=NOW,
    )


class TestTheVerdictOnTheCard:
    """Reported 2026-09-25 as "y a pas tous des scores sur eux", and it was
    true of 81 of the 82 campaigns then sitting at REVIEW_REQUIRED: the board
    read the scoring gate's stored row, and a campaign parked before that gate
    has none. The number was always computable from the spec already on file.
    """

    def test_a_campaign_nobody_has_read_shows_no_verdict(self) -> None:
        """There is no spec to price, and the rate cell above already says so."""
        assert page._score_cell(_row(parsed=False)) == ""

    def test_the_verdict_is_words_and_a_threshold(self) -> None:
        cell = page._score_cell(_row(parsed=True, score=_score()))

        assert "worth doing" in cell
        assert "1,167 views to break even" in cell
        # Never the enum's own name, for the reason the rate's unit is not one.
        assert "VIABLE" not in cell

    def test_the_three_verdicts_do_not_read_alike(self) -> None:
        """ "Decided against" and "could not decide" lead to different actions,
        which is why ScoreVerdict keeps them apart - so the board must too."""
        words = {
            verdict: page._score_cell(_row(parsed=True, score=_score(verdict=verdict)))
            for verdict in ScoreVerdict
        }

        assert "not worth it" in words[ScoreVerdict.NOT_WORTHWHILE]
        assert "cannot price it" in words[ScoreVerdict.UNSCOREABLE]
        assert len({w.split('class="v ')[1].split(">")[1] for w in words.values()}) == len(words)

    def test_a_stored_score_is_not_labelled_an_estimate(self) -> None:
        assert "estimate" not in page._score_cell(_row(parsed=True, score=_score()))

    def test_an_estimate_says_so_on_its_face(self) -> None:
        """The whole risk of pricing a parked campaign: the figure is real and
        it is not the gate's verdict, and a board that printed both the same
        way would invite exactly the wrong conclusion."""
        cell = page._score_cell(_row(parsed=True, score=_score(), score_is_estimate=True))

        assert "estimate" in cell
        assert "worth doing" in cell

    def test_a_score_with_no_threshold_still_shows_its_verdict(self) -> None:
        cell = page._score_cell(_row(parsed=True, score=_score(break_even=None)))

        assert "worth doing" in cell
        assert "break even" not in cell

    def test_the_verdict_reaches_the_rendered_card(self) -> None:
        """Placement, not just the fragment: the cell is only useful if _card
        actually draws it."""
        card = page._card(_row(parsed=True, score=_score(), score_is_estimate=True), NOW)

        assert "worth doing" in card
        assert "estimate" in card


def test_the_json_says_whether_a_score_was_stored_or_priced_just_now() -> None:
    """A script reading the board is the reader most likely to treat a number as
    settled: it never sees the caveat the card prints above the figures."""
    stored = page._score_json(_row(parsed=True, score=_score()))
    priced = page._score_json(_row(parsed=True, score=_score(), score_is_estimate=True))

    assert stored is not None and stored["estimate"] is False
    assert priced is not None and priced["estimate"] is True


def test_a_question_with_a_default_answer_offers_it_prefilled() -> None:
    """Approve on a flagged campaign asks one thing, and asks it with the
    sentence already written: `clear_findings` refuses an empty reason on
    purpose, and the operator asked for Approve to be a single press. In the box
    rather than behind the button, so what reaches the audit trail is a sentence
    they saw."""
    notifier = WebNotifier()
    notifier.send(
        OutboundMessage(
            text="Reply with what you checked.",
            force_reply=True,
            input_placeholder="what you checked",
            suggested_reply="I looked at the brief and this flag does not fit it.",
        )
    )

    question = page._question(notifier)

    assert question is not None
    assert question["prefill"] == "I looked at the brief and this flag does not fit it."


def test_a_question_asking_for_a_fact_is_not_prefilled() -> None:
    """A prefilled URL or view count is a guess wearing the operator's
    authority. Only a question whose answer is a sentence gets a default."""
    notifier = WebNotifier()
    notifier.send(
        OutboundMessage(text="Reply with the URL.", force_reply=True, input_placeholder="https://…")
    )

    question = page._question(notifier)

    assert question is not None
    assert question["prefill"] is None


class TestTheJsonCarriesTheFloorThePageShows:
    """``/board.json`` is not a lesser view of the board, and this is the field
    where it had become one.

    The page prints ``required_views`` - the harder of covering the cost and
    clearing whatever the brief pays nothing below. The JSON sent only
    ``break_even_views``, so a campaign paying nothing under 100,000 views went
    out as ``break_even_views: 22`` and a script reading it would conclude a
    clip needed twenty-two views to be worth making.
    """

    def test_the_binding_floor_is_the_one_the_page_prints(self) -> None:
        score = _score(break_even=22)
        score = replace(score, brief_minimum_views=100_000)
        row = _row(parsed=True, score=score)

        sent = page._row_json(row)["score"]

        assert sent["break_even_views"] == 22
        assert sent["brief_minimum_views"] == 100_000
        assert sent["required_views"] == 100_000
        assert sent["binding_floor"] == "brief_minimum"
        # And the page and the JSON agree, which is the actual property.
        assert f"{score.required_views:,}" in page._score_cell(row)

    def test_a_campaign_with_no_brief_threshold_is_bounded_by_its_cost(self) -> None:
        row = _row(parsed=True, score=_score(break_even=1167))

        sent = page._row_json(row)["score"]

        assert sent["required_views"] == 1167
        assert sent["binding_floor"] == "break_even"


class TestTheRefusalNamesSomethingSettable:
    """A 503 that names a dead variable is an operator told to configure nothing.

    ``telegram_allowed_user_ids`` became ``control_operator_ids`` when the
    transport went on the 29th, and this refusal kept printing the old name for
    a day. The assert is against the settings model rather than a string
    literal, so the message cannot outlive the next rename either.
    """

    def test_the_unconfigured_refusal_names_a_variable_settings_read(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cros.core.config import Settings

        monkeypatch.setattr(page, "board_token", lambda: "a-real-token")
        monkeypatch.setattr(page, "board_user_id", lambda *_a, **_k: None)

        with pytest.raises(HTTPException) as caught:
            page._authorise("a-real-token")

        assert caught.value.status_code == 503
        detail = str(caught.value.detail)
        named = [w.strip(".,'\"") for w in detail.split() if w.startswith("CROS_")]
        assert named, detail
        for variable in named:
            assert variable.removeprefix("CROS_").lower() in Settings.model_fields


# =============================================================================
# A gate walk in flight, which was twenty-five minutes of nothing on screen
#
# Measured on 2026-10-02: Approve on a real campaign applied, dispatched, and
# ran 37 local `llama3.1` calls over twenty-five minutes - and the board drew a
# neutral pill, `buttons: []` and no other word for the whole of it. On screen
# that is indistinguishable from a button that did nothing, which is what the
# operator reported. What is held down here is the difference.
# =============================================================================


def test_a_running_gate_walk_is_not_drawn_like_a_campaign_nobody_has_touched() -> None:
    running = page._pill(_row(state="ETHICAL_REVIEW"))
    idle = page._pill(_row(state="PARSED"))
    assert "pill run" in running
    assert "pill run" not in idle
    assert "pill calm" in idle


def test_every_state_is_classified_so_a_new_gate_cannot_be_silently_neutral() -> None:
    """The test that stops this regressing the next time a state is added.

    ``_RUNNING_LOOK`` exists because ``ETHICAL_REVIEW`` fell through to the
    neutral pill, and a sixth gate state added to the enum would fall through
    exactly the same way. So every member of ``CampaignState`` is accounted
    for by name here: adding one means choosing its look, in the same commit.
    """
    calm = {
        "DISCOVERED",
        "DEDUPED",
        "PARSED",
        "ACTIVE",
        "COMPLETED",
    }
    classified = set(page._WAITING_LOOK) | set(page._RUNNING_LOOK) | set(page._DEAD_LOOK) | calm
    assert {state.value for state in CampaignState} == classified


def test_every_running_state_has_a_word_for_what_it_is_doing() -> None:
    for state in page._RUNNING_LOOK:
        assert page.STATE_WORDS[state] != state.replace("_", " ").lower()
        assert page._GATE_STEPS[state]


def test_the_card_says_which_step_is_running_and_since_when() -> None:
    since = NOW - timedelta(minutes=12)
    card = page._card(_row(state="ETHICAL_REVIEW", last_update=since), NOW)
    assert "checking the ethics" in card
    # The moment, as a machine-readable attribute rather than a baked-in
    # "12m ago" - a walk is minutes long, which is exactly how long a rendered
    # duration stays true on a tab nobody has touched.
    assert f'datetime="{since.isoformat()}"' in card
    # And it inherits the painter that turns that into words, which selects on
    # this class. A <time> with no class would render as an empty element.
    assert 'class="updated"' in card


def test_the_card_says_there_is_nothing_to_press_rather_than_just_going_quiet() -> None:
    """The actual complaint: the press worked and the card looked broken."""
    card = page._card(_row(state="SCORING", last_update=NOW), NOW)
    assert "Nothing to press until it finishes" in card
    assert "minutes, not seconds" in card


def test_a_card_with_no_walk_running_prints_no_walk_line() -> None:
    for state in ("REVIEW_REQUIRED", "PARSED", "ACTIVE", "HUMAN_REJECTED"):
        card = page._card(_row(state=state, last_update=NOW), NOW)
        assert 'class="walk"' not in card, state


def test_the_walk_is_one_answer_the_card_and_the_panel_both_read() -> None:
    """The panel prints ``says``; it does not compose a sentence of its own.

    Every other thing on this page is rendered once, on the server - the rate
    and its unit, the pill, the estimate caveat - and a client that re-derived
    the walk from ``state`` and ``last_update`` would be the second renderer
    this page has never had.
    """
    row = _row(state="LEGAL_REVIEW", last_update=NOW - timedelta(minutes=3))
    walk = page._walk(row)
    assert walk is not None
    assert walk["step"] == "checking the law"
    assert walk["since"] == (NOW - timedelta(minutes=3)).isoformat()
    assert walk["says"].startswith("Checking the law.")
    assert "Nothing to press" in walk["says"]
    assert page._row_json(row)["running"] == walk


def test_a_walk_is_timed_from_the_step_not_from_the_press() -> None:
    """``last_update`` is ``state_changed_at``, so it moves at every gate.

    Which is the more useful of the two while a five-step walk advances: "the
    ethics gate has been running four minutes" is actionable and "you pressed
    Approve twenty minutes ago" is not. The press is in the audit log.
    """
    row = _row(state="RISK_REVIEW", last_update=NOW - timedelta(minutes=4))
    walk = page._walk(row)
    assert walk is not None
    assert walk["since"] == (NOW - timedelta(minutes=4)).isoformat()


def test_a_campaign_that_has_never_moved_dates_its_walk_from_discovery() -> None:
    """Rather than crashing on ``None``, or printing an empty ``datetime``."""
    walk = page._walk(_row(state="SCORING", last_update=None))
    assert walk is not None
    assert walk["since"] == (NOW - timedelta(days=1)).isoformat()


def test_the_board_json_says_nothing_is_running_rather_than_omitting_the_key() -> None:
    """A reader polling the board has to be able to tell the two apart."""
    assert page._row_json(_row(state="REVIEW_REQUIRED"))["running"] is None


def test_an_open_card_redraws_itself_while_a_walk_runs() -> None:
    """The board refuses to reload over an open panel, on purpose - see
    ``busy()``. That is also the position the operator is in right after
    pressing Approve, so the open card has to re-ask for itself."""
    html = page._page(BoardPage(rows=[], counts={}, bucket="open", total=0), BoardPulse())
    assert "walkTimers" in html
    assert "stopWalk(card)" in html
    # And an applied press polls eagerly for long enough to cover a walk,
    # rather than the fifteen seconds the idle poll would take to notice.
    assert "eagerUntil = Date.now() + 1800000" in html


def test_a_redraw_does_not_reopen_a_card_the_operator_just_closed() -> None:
    """``draw`` un-hides the panel, so a timer armed after a Close would put
    the card back on screen twenty seconds later with the button still reading
    "Decide". The close handler clears the timers that exist; this is the one
    it cannot reach - armed by a fetch that resolved after the close."""
    html = page._page(BoardPage(rows=[], counts={}, bucket="open", total=0), BoardPulse())
    armed = html.index("walkTimers.set(card")
    guard = html.rindex("if (!panel.hidden) {", 0, armed)
    assert guard < armed


# =============================================================================
# The 0-100 decision: three figures, and the reason behind the one word
# =============================================================================


def _card(**kwargs: object) -> ScoreCard:
    """A ScoreCard holding only what a test is asserting on.

    Hand-built rather than produced by ``score_campaign``: this file is the
    page's renderer and the engine's arithmetic is held down beside the engine.
    A card assembled here cannot fail because a weight changed.
    """
    fields: dict[str, object] = {
        "campaign_id": uuid.uuid4(),
        "score": 73,
        "raw": 80,
        "confidence": 73,
        "coverage": 0,
        "recommendation": Recommendation.REVIEW,
        "dimensions": (),
        "confidence_parts": (),
    }
    fields.update(kwargs)
    return ScoreCard(**fields)  # type: ignore[arg-type]


def test_a_campaign_with_no_spec_draws_no_decision_at_all() -> None:
    """Rather than a block of anchors, which would read as a verdict.

    The rate cell already says "nobody has read this brief yet" two lines above,
    and that is the whole of what is known about it.
    """
    assert page._decision_cell(_row(parsed=False)) == ""


def test_all_three_figures_are_on_the_card_and_each_one_is_labelled() -> None:
    """The distinction the operator asked to be extremely clear on screen.

    79/85/100% and 73/73/0% are two different situations - a campaign worth
    doing, and a campaign whose rules nobody has opened - and a single number
    cannot say both. So the card prints three figures and names each one.
    """
    cell = page._decision_cell(_row(decision=_card(score=79, confidence=85, coverage=100)))
    assert ">79<" in cell
    assert ">85<" in cell
    assert ">100<" in cell
    for label in ("score", "confidence", "rule coverage"):
        assert f">{label}</span>" in cell


def test_zero_coverage_is_a_sentence_as_well_as_a_figure() -> None:
    """A bare 0% invites the reading that a third value exists.

    It does not: the engine is binary on purpose, because two of three documents
    read is not two thirds of the rules when the unread one may be the one that
    says *only creators located in Mexico*.
    """
    cell = page._decision_cell(_row(decision=_card(coverage=0)))
    assert "a governing document has not been read" in cell
    assert ">0<" in cell


def test_full_coverage_says_the_opposite_in_the_same_slot() -> None:
    cell = page._decision_cell(_row(decision=_card(coverage=100)))
    assert "every governing document is read" in cell
    assert "has not been read" not in cell


def test_the_recommendation_does_not_repeat_the_state_it_is_drawn_beside() -> None:
    """Every campaign in this bucket is already at REVIEW_REQUIRED.

    Printing "REVIEW" beside that pill says nothing twice. "not approvable yet"
    says the thing the operator needs: Approve is not available, and why.
    """
    cell = page._decision_cell(_row(decision=_card(recommendation=Recommendation.REVIEW)))
    assert "not approvable yet" in cell
    assert ">REVIEW<" not in cell


def test_a_blocker_puts_its_own_sentence_on_the_card() -> None:
    """A verdict with no reason after it is the shape of a dead button.

    That is the complaint the walk line below this block was built for, and it
    applies to a recommendation exactly as it applied to an empty button row.
    """
    cell = page._decision_cell(
        _row(
            decision=_card(
                blockers=(
                    Blocker(
                        code="EXTERNAL_RULES_UNREAD",
                        kind=BlockerKind.REVIEW,
                        detail="2 governing document(s) are not read: Google Docs, Discord.",
                    ),
                )
            )
        )
    )
    assert "2 governing document(s) are not read" in cell
    assert "EXTERNAL_RULES_UNREAD" not in cell


def test_a_veto_is_printed_ahead_of_a_wait() -> None:
    """A REJECT is not a longer REVIEW.

    If one exists it is the only sentence worth the operator's attention,
    whatever order the engine happened to append the blockers in.
    """
    cell = page._decision_cell(
        _row(
            decision=_card(
                recommendation=Recommendation.REJECT,
                blockers=(
                    Blocker(code="SPEC_INCOMPLETE", kind=BlockerKind.REVIEW, detail="a wait"),
                    Blocker(code="ETHICS_REJECT", kind=BlockerKind.REJECT, detail="a veto"),
                ),
            )
        )
    )
    assert "a veto" in cell
    assert "a wait" not in cell
    assert "refuse it" in cell


def test_the_remaining_blockers_are_counted_rather_than_listed() -> None:
    """179 campaigns on the live base carry SPEC_INCOMPLETE as well as the rest.

    A card listing eight blockers is a card nobody reads, so one is named and
    the others are a number.
    """
    cell = page._decision_cell(
        _row(
            decision=_card(
                blockers=tuple(
                    Blocker(code=f"B{n}", kind=BlockerKind.REVIEW, detail=f"reason {n}")
                    for n in range(4)
                )
            )
        )
    )
    assert "reason 0" in cell
    assert "+3 more" in cell
    assert "reason 3" not in cell


def test_a_blocker_detail_off_somebody_elses_page_is_escaped() -> None:
    """A blocker's detail is composed from ruleset labels.

    A ruleset label is 80 characters of a brief, which is hostile input like
    every other string on this page.
    """
    cell = page._decision_cell(
        _row(
            decision=_card(
                blockers=(
                    Blocker(
                        code="EXTERNAL_RULES_UNREAD",
                        kind=BlockerKind.REVIEW,
                        detail='not read: <img src=x onerror="alert(1)">',
                    ),
                )
            )
        )
    )
    assert "<img" not in cell
    assert "&lt;img" in cell


def test_the_decision_block_sits_above_the_materials_link() -> None:
    """The figures first, the evidence for them directly after.

    Approving is a claim to have read what the campaign asks for; the decision
    is that claim and the link is what backs it. Both are in the card body.
    """
    html = page._card(
        _row(decision=_card(), materials=(("Google Drive", "https://drive.google.com/x"),)),
        NOW,
    )
    assert html.index('class="decide"') < html.index('class="mats"')


def test_board_json_carries_the_whole_card_rather_than_a_summary() -> None:
    """One renderer.

    The page draws its three figures off the same payload the JSON sends, so a
    script reading the board and a person reading the card cannot disagree.
    """
    card = _card(score=79, confidence=85, coverage=100)
    payload = page._row_json(_row(decision=card))["decision"]
    assert payload == card.payload()
    assert payload["score"] == 79
    assert payload["coverage"] == 100


def test_board_json_says_there_is_no_decision_rather_than_sending_zeroes() -> None:
    """Nothing to judge, and judged and bad, are different facts.

    That distinction is what this whole subsystem is built around, so a reader
    must be able to tell them apart without consulting a second field.
    """
    assert page._row_json(_row(parsed=False))["decision"] is None


def test_every_recommendation_has_a_word_so_a_fourth_cannot_print_an_enum() -> None:
    """The same shape as the pill's four looks.

    A recommendation nobody has chosen wording for fails here rather than
    reaching the operator spelled as its enum.
    """
    for member in Recommendation:
        assert member.value in page._ADVICE_WORDS


def test_at_phone_width_every_page_in_the_bar_stays_reachable() -> None:
    """Measured 2026-10-22 at 390px: Earnings, Accounts and Sign out were cut
    off the end of a single row. The bar wraps below 52rem."""
    assert "@media (max-width:52rem)" in page._NAV_CSS
    assert "flex-wrap:wrap" in page._NAV_CSS


def test_the_panel_draws_reject_apart_from_approve() -> None:
    served = page._page(BoardPage(rows=(), total=0, counts={}), BoardPulse())
    assert "? 'go no' : 'go'" in served
    assert ".panel button.go.no" in served
