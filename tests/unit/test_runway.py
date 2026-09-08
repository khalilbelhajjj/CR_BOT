"""How long the money lasts, and when to say so.

The arithmetic is one division. What these hold down is when the division is
allowed to happen at all, because every way this feature fails is a way of
producing a confident number out of not enough data:

* a balance typed in ten minutes ago has no burn rate behind it;
* a provider nobody has recorded a balance for is unknown, not empty;
* a provider that has cost nothing has an unknown runway, not an endless one;
* and a balance already spent to zero must warn whether or not enough time has
  passed to measure how fast it went.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from cros.core.attention import Attention, Broken, Bucket, Waiting
from cros.core.economics.runway import ProviderRunway, Runway
from cros.core.ports.usage import Money

pytestmark = pytest.mark.unit

NOW = datetime(2026, 9, 7, 12, 0, tzinfo=UTC)


def _usd(value: str) -> Money:
    return Money(Decimal(value))


def _provider(
    *,
    balance: str | None = "50.00",
    spent: str = "10.00",
    ago: timedelta = timedelta(days=10),
    warn_days: int = 7,
    refused_at: datetime | None = None,
) -> ProviderRunway:
    return ProviderRunway(
        provider="anthropic",
        balance=_usd(balance) if balance is not None else None,
        balance_at=NOW - ago if balance is not None else None,
        spent_since=_usd(spent),
        at=NOW,
        warn_days=warn_days,
        refused_at=refused_at,
    )


class TestWhatIsKnown:
    def test_remaining_is_the_balance_minus_what_has_gone(self) -> None:
        assert _provider(balance="50.00", spent="10.00").remaining == _usd("40.00")

    def test_a_provider_with_no_balance_is_unknown_rather_than_empty(self) -> None:
        """The distinction the whole warning rests on. Reported as zero, a
        provider nobody has told CROS about would trigger a top-up alarm on the
        day it was installed."""
        provider = _provider(balance=None)

        assert provider.is_unknown
        assert provider.remaining is None
        assert provider.days_left is None
        assert not provider.needs_top_up

    def test_a_burn_rate_is_spend_over_elapsed_days(self) -> None:
        provider = _provider(balance="50.00", spent="10.00", ago=timedelta(days=10))

        burn = provider.daily_burn

        assert burn is not None
        assert burn.amount == Decimal("1.00")

    def test_days_left_is_what_remains_over_the_burn(self) -> None:
        provider = _provider(balance="50.00", spent="10.00", ago=timedelta(days=10))

        assert provider.days_left == 40


class TestWhatIsRefused:
    def test_a_balance_typed_in_minutes_ago_has_no_burn_rate(self) -> None:
        """Otherwise one 0.08 parse extrapolates to eleven dollars a day, and
        the operator is told to top up a provider with two months left."""
        provider = _provider(spent="0.08", ago=timedelta(minutes=10))

        assert provider.daily_burn is None
        assert provider.days_left is None
        assert not provider.needs_top_up

    def test_a_provider_that_has_cost_nothing_has_an_unknown_runway(self) -> None:
        """Not infinity. The moment it starts being used the answer changes
        completely, and "forever" is the one reading that would stop somebody
        checking."""
        provider = _provider(balance="50.00", spent="0.00", ago=timedelta(days=30))

        assert provider.days_left is None
        assert not provider.needs_top_up


class TestWhenToSaySomething:
    def test_a_week_out_warns(self) -> None:
        provider = _provider(balance="50.00", spent="43.00", ago=timedelta(days=43))

        assert provider.days_left == 7
        assert provider.needs_top_up

    def test_two_weeks_out_stays_quiet(self) -> None:
        provider = _provider(balance="50.00", spent="36.00", ago=timedelta(days=36))

        assert provider.days_left == 14
        assert not provider.needs_top_up

    def test_an_exhausted_balance_warns_without_a_burn_rate(self) -> None:
        """The case that must not need statistics. If the balance is spent, the
        calls are failing now, whatever the elapsed time says."""
        provider = _provider(balance="10.00", spent="10.00", ago=timedelta(minutes=5))

        assert provider.is_exhausted
        assert provider.daily_burn is None
        assert provider.needs_top_up

    def test_overspend_reads_as_exhausted(self) -> None:
        provider = _provider(balance="10.00", spent="12.00", ago=timedelta(days=5))

        assert provider.is_exhausted
        assert provider.days_left == 0


class TestWhenTheProviderItselfSaysNo:
    """The case the arithmetic could never reach.

    Every warning above is computed from a balance somebody typed in. On
    2026-09-08 nobody ever had - so the subtraction had nothing to subtract
    from, the whole feature stayed silent, and an account sat unpaid while
    every call failed. A refusal from the provider needs no balance to be true.
    """

    def test_a_refusal_is_exhausted_with_no_balance_on_file(self) -> None:
        provider = _provider(balance=None, refused_at=NOW)

        assert provider.is_exhausted
        assert provider.needs_top_up
        assert provider.remaining is None

    def test_a_refused_provider_is_not_filed_under_unknown(self) -> None:
        """Unknown means "no warning is possible". This one is a warning."""
        provider = _provider(balance=None, refused_at=NOW)

        assert not provider.is_unknown
        assert Runway(at=NOW, providers=(provider,)).unknown == ()

    def test_a_refusal_outranks_a_balance_that_still_looks_healthy(self) -> None:
        """The balance was read off a page at some past moment; the refusal is
        the provider answering now. Cash spent outside CROS - another key, a
        console session - is exactly how the two disagree."""
        provider = _provider(balance="50.00", spent="10.00", refused_at=NOW)

        assert provider.remaining == _usd("40.00")
        assert provider.is_exhausted
        assert provider.needs_top_up

    def test_without_a_refusal_nothing_changes(self) -> None:
        assert not _provider(balance="50.00", spent="10.00").is_exhausted


class TestTheRunwayAsAWhole:
    def test_only_the_providers_that_need_something_are_listed(self) -> None:
        low = _provider(balance="50.00", spent="49.00", ago=timedelta(days=49))
        fine = ProviderRunway(
            provider="elevenlabs",
            balance=_usd("100.00"),
            balance_at=NOW - timedelta(days=10),
            spent_since=_usd("1.00"),
            at=NOW,
        )
        runway = Runway(at=NOW, providers=(low, fine))

        assert [p.provider for p in runway.needing_top_up] == ["anthropic"]

    def test_providers_with_no_balance_are_named_separately(self) -> None:
        """Not an emergency, but it is the reason there is no warning to give,
        and an operator who believes they are being watched should be told they
        are not."""
        runway = Runway(at=NOW, providers=(_provider(balance=None),))

        assert [p.provider for p in runway.unknown] == ["anthropic"]
        assert runway.needing_top_up == ()

    def test_the_soonest_provider_leads(self) -> None:
        soon = _provider(balance="50.00", spent="45.00", ago=timedelta(days=45))
        later = ProviderRunway(
            provider="elevenlabs",
            balance=_usd("100.00"),
            balance_at=NOW - timedelta(days=10),
            spent_since=_usd("10.00"),
            at=NOW,
        )

        assert Runway(at=NOW, providers=(later, soon)).soonest_days_left == 5


class TestItReachesTheDigest:
    def test_a_top_up_alone_is_not_quiet(self) -> None:
        """With nothing waiting and nothing broken, a provider four days from
        empty must still produce a message."""
        attention = Attention(
            runway=Runway(
                at=NOW,
                providers=(_provider(balance="50.00", spent="46.00", ago=timedelta(days=46)),),
            )
        )

        assert attention.waiting.is_quiet
        assert attention.broken.is_quiet
        assert not attention.is_quiet
        assert attention.top_ups == 1

    def test_the_runway_dropping_a_day_is_a_new_message(self) -> None:
        """What makes the reminder escalate instead of being said once."""
        five = Attention(
            runway=Runway(
                at=NOW,
                providers=(_provider(balance="50.00", spent="45.00", ago=timedelta(days=45)),),
            )
        )
        four = Attention(
            runway=Runway(
                at=NOW,
                providers=(_provider(balance="50.00", spent="46.00", ago=timedelta(days=46)),),
            )
        )

        assert five.fingerprint(NOW) != four.fingerprint(NOW)

    def test_a_healthy_provider_does_not_change_the_message(self) -> None:
        """The other half of the anti-noise rule: a balance ticking down from
        90 days to 89 must not re-send a digest about an unchanged backlog."""
        backlog = Waiting(clips=Bucket(count=3, since=NOW))
        with_credit = Attention(
            waiting=backlog,
            broken=Broken(),
            runway=Runway(at=NOW, providers=(_provider(balance="500.00", spent="10.00"),)),
        )
        without = Attention(waiting=backlog, broken=Broken(), runway=Runway(at=NOW))

        assert with_credit.fingerprint(NOW) == without.fingerprint(NOW)
