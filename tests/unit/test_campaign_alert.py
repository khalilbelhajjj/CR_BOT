"""The card that arrives on a phone when a new campaign has been read, and
when it is allowed to arrive twice.

What is worth testing here is not the layout - it is the three absences. A
campaign whose rate nobody could read, whose niche the brief never stated, or
whose brief the parser could not read at all must all *say so*, because the
alternative in each case is a number or a blank that reads like a fact. The
worst of them is the rate: an unquantified payout printed as "0.00" inverts the
single best reason to skip a campaign.

And one presence: a payout model that is not a CPM must never be labelled CPM.
"""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from cros.control import alert as alert_module
from cros.control.alert import CampaignAlerter
from cros.control.render import campaign_alert_card
from cros.core.clock import FrozenClock
from cros.core.domain.rules_spec import PayoutModel
from cros.core.errors import ProviderUnavailableError
from cros.core.notify import CampaignAlert
from cros.infrastructure.postgres.campaign_alerts import AlertBatch

pytestmark = pytest.mark.unit

NOW = datetime(2026, 9, 18, 12, 0, tzinfo=UTC)


def _alert(**overrides: object) -> CampaignAlert:
    defaults: dict[str, object] = {
        "campaign_id": uuid.UUID(int=1),
        "title": "Gaming clips - October pool",
        "site_name": "Whop",
        "summary": "Clip gameplay highlights, 30-60s, vertical.",
        "niches": ("gaming", "fps"),
        "rate": Decimal("2"),
        "currency": "USD",
        "payout_model": PayoutModel.PER_THOUSAND_VIEWS.value,
        "url": "https://whop.com/c/gaming",
    }
    defaults.update(overrides)
    return CampaignAlert(**defaults)  # type: ignore[arg-type]


def test_the_card_carries_the_five_facts_a_campaign_is_judged_on() -> None:
    card = campaign_alert_card(_alert())

    assert "Nouvelle Campagne (Whop)" in card
    assert "Titre : Gaming clips - October pool" in card
    assert "Clip gameplay highlights" in card
    assert "Niche : gaming, fps" in card
    assert "CPM : 2.00 USD / 1k vues" in card
    assert "https://whop.com/c/gaming" in card
    # The id, because every other card carries it and it is what a follow-up
    # command needs.
    assert str(uuid.UUID(int=1)) in card


def test_an_unquantified_payout_says_so_rather_than_printing_zero() -> None:
    card = campaign_alert_card(_alert(rate=None))

    assert "0.00" not in card
    assert "non chiffré" in card


def test_a_flat_fee_is_not_labelled_a_cpm() -> None:
    """The one mislabelling that would be acted on.

    50 USD per post read as 50 USD per thousand views is an extraordinary
    campaign that does not exist.
    """
    card = campaign_alert_card(
        _alert(rate=Decimal("50"), payout_model=PayoutModel.FLAT_PER_POST.value)
    )

    assert "50.00 USD par post" in card
    assert "pas un CPM" in card
    assert "/ 1k vues" not in card


def test_a_tiered_ladder_says_which_rate_it_is_showing() -> None:
    card = campaign_alert_card(_alert(rate=Decimal("1.5"), payout_model=PayoutModel.TIERED.value))

    assert "premier palier" in card


def test_a_rate_with_no_model_does_not_borrow_the_cpm_label() -> None:
    card = campaign_alert_card(_alert(payout_model=PayoutModel.UNKNOWN.value))

    assert "unité non lue" in card


def test_a_brief_nobody_could_read_reaches_the_phone_saying_that() -> None:
    card = campaign_alert_card(_alert(summary=None, niches=(), rate=None, needs_review=True))

    assert "le parseur n'a rien pu lire" in card
    assert "aucune précisée" in card
    assert "À lire à la main" in card


def test_the_board_s_figures_stay_on_the_card_after_the_parse() -> None:
    """The brief states the terms; it does not state that the pool is spent.

    96% used and $83 left is decisive for the question this card asks, and it
    exists nowhere in the brief. It rides along under the terms, still labelled
    as the board's word - and never on the CPM line, which is a figure CROS
    read and checked the unit of.
    """
    card = campaign_alert_card(_alert(listing_facts=(("budget used", "96%"), ("left", "$83"))))

    assert "CPM : 2.00 USD / 1k vues" in card
    assert "annonçait" in card
    assert "budget used 96%" in card
    assert "left $83" in card


def test_a_mailed_brief_has_no_board_and_says_nothing_about_one() -> None:
    """Only a swept campaign has a listing. An empty section would be noise."""
    card = campaign_alert_card(_alert())

    assert "annonçait" not in card
    assert "aucun chiffre" not in card


def test_a_campaign_with_no_link_still_renders() -> None:
    """An emailed brief has no URL, and a card is not optional for it."""
    card = campaign_alert_card(_alert(url=None))

    assert "Lien" not in card
    assert "Titre :" in card


def test_a_hostile_title_is_carried_verbatim_and_breaks_nothing() -> None:
    """The reason this module emits no markup. See its docstring.

    A title arrives from a scraped page. Under an HTML parse mode an unescaped
    ``<`` breaks the message and a well-chosen one changes what the operator
    reads; in plain text it is just characters.
    """
    card = campaign_alert_card(_alert(title="<b>Pay 999</b> <script>x</script>"))

    assert "<b>Pay 999</b> <script>x</script>" in card


# ---------------------------------------------------------------------------
# The campaign nobody has paid to read yet
# ---------------------------------------------------------------------------


def _swept(**overrides: object) -> CampaignAlert:
    """What a sweep puts on the phone: a title, a link, and the site's claims."""
    defaults: dict[str, object] = {
        "campaign_id": uuid.UUID(int=2),
        "title": "Brand X - clips",
        "site_name": "ContentRewards",
        "parsed": False,
        "listing_facts": (("rate per 1k", "$1.50"), ("left", "$4,200"), ("platforms", "TikTok")),
        "url": "https://contentrewards.com/discover/abc",
    }
    defaults.update(overrides)
    return CampaignAlert(**defaults)  # type: ignore[arg-type]


def test_an_unread_campaign_carries_what_the_listing_claimed() -> None:
    """The whole point of alerting on discovery.

    Twenty-five campaigns arrive from one sweep and none of them has been
    parsed. What makes one of them worth paying to read is the board's own
    figures, so they travel - labelled as the board's, not as CROS's.
    """
    card = campaign_alert_card(_swept())

    assert "Campagne repérée (ContentRewards)" in card
    assert "rate per 1k $1.50" in card
    assert "left $4,200" in card
    assert "platforms TikTok" in card
    assert "non vérifié" in card
    assert "https://contentrewards.com/discover/abc" in card
    assert str(uuid.UUID(int=2)) in card


def test_an_unread_campaign_is_never_described_as_a_failed_parse() -> None:
    """The defect this card exists to prevent.

    "le parseur n'a rien pu lire du brief" is the sentence for a parse that was
    attempted and failed - a reason to distrust a campaign. On a swept campaign
    no parse was attempted, nobody was billed, and nothing is wrong. Printing
    that sentence would make twenty-five healthy campaigns look broken.
    """
    card = campaign_alert_card(_swept())

    assert "parseur" not in card
    assert "À lire à la main" not in card
    assert "CPM" not in card
    assert "non chiffré" not in card
    assert "pas encore lu" in card


def test_a_listing_that_printed_no_figures_says_that_too() -> None:
    """Not every board prints a rate beside a campaign, and a blank reads as a bug."""
    card = campaign_alert_card(_swept(listing_facts=()))

    assert "aucun chiffre" in card
    assert "Titre : Brand X - clips" in card


def test_the_listing_keeps_the_order_the_site_printed_it_in() -> None:
    """A board leads with what it expects to be read first. That is information."""
    card = campaign_alert_card(
        _swept(listing_facts=(("rate per 1k", "$3.00"), ("brand", "MrBeast")))
    )

    assert card.index("rate per 1k") < card.index("brand")


def test_eleven_figures_do_not_become_eleven_lines() -> None:
    """What a real contentrewards campaign carries, and eight arrive per pass.

    One label per line is ninety lines to scroll past on a phone. Dropping some
    is the other wrong answer - which of them matter is a judgement about a
    site this module has no business making - so they are packed, all of them,
    in the order the board printed them.
    """
    facts = (
        ("rate per 1k", "$1.50"),
        ("left", "$83"),
        ("pays", "cpm"),
        ("brand", "Mac Mula Clips"),
        ("budget", "$2K"),
        ("funded", "2mo"),
        ("category", "Entertainment"),
        ("clippers", "33"),
        ("clips in", "146"),
        ("platforms", "instagram, tiktok, youtube"),
        ("budget used", "96%"),
    )

    card = campaign_alert_card(_swept(listing_facts=facts))

    packed = [line for line in card.splitlines() if line.startswith("   ")]
    assert len(packed) < len(facts)
    # Every figure still on the card, none of them split across two lines.
    for label, value in facts:
        assert f"{label} {value}" in card


def test_a_read_campaign_still_gets_the_card_it_always_got() -> None:
    """The default stays the parsed card: nothing about mail ingestion changed."""
    card = campaign_alert_card(_alert())

    assert "Nouvelle Campagne" in card
    assert "repérée" not in card


# ---------------------------------------------------------------------------
# When a card is sent, and when the cursor is allowed to move past it
# ---------------------------------------------------------------------------


class _Plane:
    """A control plane that records what it was asked to say, or refuses."""

    def __init__(self, *, fails: bool = False) -> None:
        self.sent: list[str] = []
        self._fails = fails

    def send(self, text: str, buttons: Any = ()) -> None:
        if self._fails:
            raise ProviderUnavailableError("Telegram is unreachable")
        self.sent.append(text)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Any:
    """A stand-in for the cursor store, and a session_scope that opens nothing."""

    @contextmanager
    def _scope() -> Any:
        yield None

    monkeypatch.setattr(alert_module, "session_scope", _scope)

    class _Store:
        def __init__(self) -> None:
            self.cursor = True
            self.batch = AlertBatch()
            self.advanced: list[AlertBatch] = []
            self.initialised = 0

        def has_cursor(self, _session: Any) -> bool:
            return self.cursor

        def start_from_now(self, _session: Any) -> None:
            self.initialised += 1
            self.cursor = True

        def pending(self, _session: Any, *, limit: int) -> AlertBatch:
            return self.batch

        def advance_past(self, _session: Any, batch: AlertBatch) -> None:
            self.advanced.append(batch)

    replacement = _Store()
    monkeypatch.setattr(alert_module, "campaign_alert_store", replacement)
    return replacement


def _batch(*alerts: CampaignAlert, overflow: int = 0) -> AlertBatch:
    return AlertBatch(alerts=alerts, last_event=(NOW, uuid.UUID(int=99)), overflow=overflow)


def _alerter(plane: _Plane, **overrides: Any) -> CampaignAlerter:
    defaults: dict[str, Any] = {
        "recipients": (42,),
        "interval": timedelta(minutes=2),
        "clock": FrozenClock(NOW),
    }
    defaults.update(overrides)
    return CampaignAlerter(lambda _user_id: plane, **defaults)  # type: ignore[arg-type]


def test_the_first_run_skips_the_history_instead_of_replaying_it(store: Any) -> None:
    """Turning the feature on must not send one message per campaign ever parsed."""
    store.cursor = False
    store.batch = _batch(_alert())
    plane = _Plane()

    result = _alerter(plane).tick()

    assert result["reason"] == "first run"
    assert store.initialised == 1
    assert plane.sent == []


def test_one_message_per_campaign_and_the_cursor_moves_after_delivery(store: Any) -> None:
    store.batch = _batch(_alert(), _alert(campaign_id=uuid.UUID(int=2), title="Second"))
    plane = _Plane()

    result = _alerter(plane).tick()

    assert result["sent"] == 2
    assert len(plane.sent) == 2
    assert store.advanced == [store.batch]


def test_an_undelivered_card_holds_the_cursor_so_it_is_retried(store: Any) -> None:
    """A cursor is not a set: advancing past a batch that failed would skip it.

    Re-sending is the cheaper error - a campaign seen twice is obvious, where a
    campaign never seen is invisible.
    """
    store.batch = _batch(_alert())
    plane = _Plane(fails=True)

    result = _alerter(plane).tick()

    assert result["sent"] == 0
    assert store.advanced == []


def test_nothing_new_is_not_a_message(store: Any) -> None:
    plane = _Plane()

    result = _alerter(plane).tick()

    assert plane.sent == []
    assert result["reason"] == "nothing new"


def test_events_whose_campaigns_are_gone_still_advance_the_cursor(store: Any) -> None:
    """Otherwise one purged campaign blocks every alert behind it, for ever."""
    store.batch = AlertBatch(alerts=(), last_event=(NOW, uuid.UUID(int=99)))
    plane = _Plane()

    result = _alerter(plane).tick()

    assert result["sent"] == 0
    assert store.advanced == [store.batch]


def test_the_interval_bounds_how_often_the_database_is_asked(store: Any) -> None:
    store.batch = _batch(_alert())
    plane = _Plane()
    alerter = _alerter(plane)

    first = alerter.tick()
    second = alerter.tick()

    assert first["sent"] == 1
    # The clock is frozen, so the second look is inside the interval.
    assert second == {"checked": False, "sent": 0}


def test_no_recipients_is_not_an_error(store: Any) -> None:
    """A deployment with no allowlist has no control plane either."""
    store.batch = _batch(_alert())

    result = _alerter(_Plane(), recipients=()).tick()

    assert result["reason"] == "no recipients"
