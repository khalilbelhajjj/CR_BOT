"""The balance, the spend against it, and the provider's own refusal.

Written on 2026-09-08, after an account sat 0.17 USD unpaid and nothing said
so. Two reasons it could not have:

* nobody had ever recorded a balance, so the subtraction this store performs
  had nothing to subtract from and the warning stayed silent by design;
* and a provider refusing a call for want of money had no way to be written
  down at all - it surfaced as campaigns failing to parse, which reads as a
  model problem and sends an operator to look at the wrong thing.

The first is the operator's job and the store already did it. The second is
what :meth:`RunwayStore.record_refusal` is for, and what most of this file
holds down.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy.orm import Session

from cros.core.clock import FrozenClock
from cros.core.ports.usage import Money
from cros.infrastructure.postgres.runway import RunwayStore

pytestmark = pytest.mark.integration

NOW = datetime(2026, 9, 8, 12, 0, tzinfo=UTC)


def _store(at: datetime = NOW) -> RunwayStore:
    return RunwayStore(clock=FrozenClock(at))


def _only(store: RunwayStore, session: Session, provider: str = "anthropic"):
    matching = [p for p in store.runway(session).providers if p.provider == provider]
    assert matching, f"{provider} is not in the runway"
    return matching[0]


class TestABalanceIsWhatSomebodyRead:
    def test_a_recorded_balance_comes_back(self, db_session: Session) -> None:
        store = _store()
        store.record_balance(db_session, "anthropic", Money.of("4.83", "USD"))

        provider = _only(store, db_session)

        assert provider.balance == Money(Decimal("4.83"), "USD")
        assert provider.balance_at == NOW

    def test_a_negative_balance_is_refused(self, db_session: Session) -> None:
        """Record what the page shows, or zero if it is exhausted."""
        from cros.core.errors import CrosError

        with pytest.raises(CrosError):
            _store().record_balance(db_session, "anthropic", Money.of("-1", "USD"))


class TestARefusalNeedsNoBalance:
    """The case that was missing, and the reason nothing was ever said."""

    def test_a_refusal_alone_is_a_top_up(self, db_session: Session) -> None:
        store = _store()
        store.record_refusal(db_session, "anthropic", detail="credit balance is too low")

        provider = _only(store, db_session)

        assert provider.refused_at == NOW
        assert provider.is_exhausted
        assert provider.needs_top_up
        assert provider.balance is None

    def test_the_first_refusal_keeps_its_moment(self, db_session: Session) -> None:
        """A provider called every ten minutes whose timestamp was rewritten
        each attempt would report a ten-minute-old problem forever."""
        _store(NOW).record_refusal(db_session, "anthropic", detail="boom")
        _store(NOW + timedelta(days=2)).record_refusal(db_session, "anthropic", detail="boom")

        provider = _only(_store(NOW + timedelta(days=2)), db_session)

        assert provider.refused_at == NOW

    def test_recording_a_balance_clears_the_refusal(self, db_session: Session) -> None:
        """The only evidence a refusal is over. Not a call that happened to
        succeed, and not a timer: both would be CROS deciding the money
        question by itself."""
        store = _store()
        store.record_refusal(db_session, "anthropic", detail="boom")

        store.record_balance(db_session, "anthropic", Money.of("5.00", "USD"))

        provider = _only(store, db_session)
        assert provider.refused_at is None
        assert not provider.is_exhausted
        assert provider.balance == Money(Decimal("5.00"), "USD")

    def test_one_provider_refusing_leaves_another_alone(self, db_session: Session) -> None:
        store = _store()
        store.record_balance(db_session, "elevenlabs", Money.of("20.00", "USD"))
        store.record_refusal(db_session, "anthropic", detail="boom")

        assert _only(store, db_session, "anthropic").is_exhausted
        assert not _only(store, db_session, "elevenlabs").is_exhausted
