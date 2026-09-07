"""What the money page is allowed to say, and what it must refuse to say.

The arithmetic here is trivial and is not what these tests are for. What they
hold down is the honesty of the presentation, which is where a dashboard
usually goes wrong: an estimate quietly counted as a receipt, a claim added to
a payment, an unmeasured post rendered as a post measured at zero. Each of
those produces a number that looks authoritative and is not, and each has its
own test below.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import pytest

from cros.core.economics.ledger import CampaignLedger, Ledger, Spend
from cros.core.ports.usage import Money

pytestmark = pytest.mark.unit

NOW = datetime(2026, 9, 7, 12, 0, tzinfo=UTC)


def _usd(value: str) -> Money:
    return Money(Decimal(value))


def _line(**kwargs: object) -> CampaignLedger:
    defaults: dict[str, object] = {
        "campaign_id": uuid4(),
        "title": "A campaign",
        "state": "ACTIVE",
    }
    defaults.update(kwargs)
    return CampaignLedger(**defaults)  # type: ignore[arg-type]


class TestSpend:
    """Billed and predicted are two numbers, and they stay two numbers."""

    def test_an_estimate_is_not_a_receipt(self) -> None:
        spend = Spend(actual=_usd("1.00"), estimated=_usd("0.50"))

        assert spend.actual == _usd("1.00")
        assert spend.estimated == _usd("0.50")
        assert not spend.is_measured

    def test_a_spend_with_no_estimate_is_measured(self) -> None:
        """Zero recorded as an *actual* is honest for a local render: nothing
        was billed. It is not the same as nothing being known."""
        assert Spend(actual=_usd("0.00")).is_measured

    def test_the_total_carries_both_halves(self) -> None:
        """The pessimistic reading. An estimate that turns out low costs money,
        and a total that dropped the unconfirmed half would be wrong in the
        expensive direction."""
        assert Spend(actual=_usd("1.00"), estimated=_usd("0.50")).total == _usd("1.50")

    def test_spends_add_half_by_half(self) -> None:
        total = Spend(actual=_usd("1.00"), estimated=_usd("0.50")) + Spend(
            actual=_usd("2.00"), estimated=_usd("0.25")
        )

        assert total.actual == _usd("3.00")
        assert total.estimated == _usd("0.75")


class TestCampaignLedger:
    def test_outstanding_is_claimed_minus_paid(self) -> None:
        line = _line(expected=_usd("40.00"), received=_usd("15.00"))

        assert line.outstanding == _usd("25.00")

    def test_overpayment_reads_as_negative_rather_than_zero(self) -> None:
        """More arriving than was claimed is a fact worth seeing, and clamping
        it at zero would hide a campaign paying for something nobody billed."""
        line = _line(expected=_usd("10.00"), received=_usd("12.00"))

        assert line.outstanding == _usd("-2.00")

    def test_net_is_what_arrived_minus_everything_spent(self) -> None:
        line = _line(
            spend=Spend(actual=_usd("3.00"), estimated=_usd("1.00")),
            received=_usd("10.00"),
        )

        assert line.net == _usd("6.00")

    def test_expected_never_counts_towards_net(self) -> None:
        """The single most tempting mistake on a dashboard: a campaign that owes
        40.00 and has paid nothing is not a campaign that has earned 40.00."""
        line = _line(spend=Spend(actual=_usd("3.00")), expected=_usd("40.00"))

        assert line.net == _usd("-3.00")

    def test_a_campaign_nobody_measured_has_no_views(self) -> None:
        """``None``, not zero. "Nobody watched" and "nobody looked" are the
        distinction M7 exists to preserve."""
        assert _line().views is None
        assert not _line().is_measured

    def test_measured_at_zero_is_a_measurement(self) -> None:
        """A private video genuinely got zero views, and that is a reading."""
        line = _line(views=0, spend=Spend(actual=_usd("1.00")))

        assert line.views == 0
        assert line.is_measured

    def test_an_estimated_cost_marks_the_row_unmeasured(self) -> None:
        line = _line(views=100, spend=Spend(actual=_usd("1.00"), estimated=_usd("0.10")))

        assert not line.is_measured


class TestLedger:
    def test_an_empty_ledger_says_nothing_rather_than_zero_views(self) -> None:
        assert Ledger(at=NOW).views is None
        assert Ledger(at=NOW).cost_per_thousand_views is None

    def test_unattributed_spend_is_in_the_total_and_in_no_row(self) -> None:
        """Footage indexed before a brief claimed it cost real money. Folding it
        into a campaign would invent an attribution; folding it out of the total
        would understate what the operation costs."""
        ledger = Ledger(
            at=NOW,
            campaigns=(_line(spend=Spend(actual=_usd("2.00"))),),
            unattributed=Spend(actual=_usd("0.50")),
        )

        assert ledger.spend.actual == _usd("2.50")
        assert sum(line.spend.actual.amount for line in ledger.campaigns) == Decimal("2.00")

    def test_totals_sum_the_rows(self) -> None:
        ledger = Ledger(
            at=NOW,
            campaigns=(
                _line(expected=_usd("40.00"), received=_usd("15.00"), posts=2, live_posts=1),
                _line(expected=_usd("10.00"), received=_usd("10.00"), posts=1, live_posts=1),
            ),
        )

        assert ledger.expected == _usd("50.00")
        assert ledger.received == _usd("25.00")
        assert ledger.outstanding == _usd("25.00")
        assert ledger.posts == 3
        assert ledger.live_posts == 2

    def test_views_stay_absent_until_something_is_measured(self) -> None:
        ledger = Ledger(at=NOW, campaigns=(_line(), _line()))

        assert ledger.views is None

    def test_one_measured_campaign_gives_the_portfolio_a_view_total(self) -> None:
        ledger = Ledger(at=NOW, campaigns=(_line(views=1200), _line()))

        assert ledger.views == 1200

    def test_cost_per_thousand_views_is_undefined_at_zero_views(self) -> None:
        """Not infinite: nothing was bought, so nothing has a price. A
        dashboard printing a divide-by-zero as a big number would be inventing
        the worst possible figure out of an absence."""
        ledger = Ledger(at=NOW, campaigns=(_line(views=0, spend=Spend(actual=_usd("5.00"))),))

        assert ledger.views == 0
        assert ledger.cost_per_thousand_views is None

    def test_cost_per_thousand_views_uses_every_penny_spent(self) -> None:
        ledger = Ledger(
            at=NOW,
            campaigns=(_line(views=2000, spend=Spend(actual=_usd("3.00"))),),
            unattributed=Spend(actual=_usd("1.00")),
        )

        assert ledger.cost_per_thousand_views == Decimal("2.0000")

    def test_views_seen_and_views_credited_are_two_numbers(self) -> None:
        """The publisher counts an audience; the campaign platform counts what
        it will pay for. Adding them, or letting one stand in for the other,
        produces a figure that is neither."""
        line = _line(observed_views=195, views=40)

        assert line.observed_views == 195
        assert line.views == 40

    def test_a_measured_post_is_not_hidden_by_an_uncredited_one(self) -> None:
        """The defect this pair exists for: three posts read every ten minutes
        for a fortnight, and a page that said "nothing measured yet" because no
        campaign platform had credited anything."""
        ledger = Ledger(at=NOW, campaigns=(_line(observed_views=235),))

        assert ledger.observed_views == 235
        assert ledger.views is None

    def test_views_seen_stay_absent_until_somebody_looks(self) -> None:
        assert Ledger(at=NOW).observed_views is None
        assert Ledger(at=NOW, campaigns=(_line(), _line())).observed_views is None

    def test_the_seen_rate_is_answerable_when_the_credited_one_is_not(self) -> None:
        ledger = Ledger(
            at=NOW,
            campaigns=(_line(observed_views=2000, spend=Spend(actual=_usd("3.00"))),),
            unattributed=Spend(actual=_usd("1.00")),
        )

        assert ledger.cost_per_thousand_views is None
        assert ledger.cost_per_thousand_observed_views == Decimal("2.0000")

    def test_the_seen_rate_is_undefined_at_zero_views(self) -> None:
        ledger = Ledger(
            at=NOW, campaigns=(_line(observed_views=0, spend=Spend(actual=_usd("5.00"))),)
        )

        assert ledger.observed_views == 0
        assert ledger.cost_per_thousand_observed_views is None

    def test_net_over_the_portfolio_ignores_what_is_merely_owed(self) -> None:
        ledger = Ledger(
            at=NOW,
            campaigns=(
                _line(spend=Spend(actual=_usd("3.00")), expected=_usd("40.00")),
                _line(spend=Spend(actual=_usd("1.00")), received=_usd("2.00")),
            ),
        )

        # Four spent, two arrived: down two, whatever the first campaign owes.
        assert ledger.net == _usd("-2.00")
        # And 38, not 40: the second campaign paid 2.00 against a claim of
        # nothing, and the portfolio's outstanding is one subtraction over the
        # whole book rather than a sum of per-campaign shortfalls. A campaign
        # that overpays really does reduce what is owed overall.
        assert ledger.outstanding == _usd("38.00")
