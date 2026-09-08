"""Reading each paid provider's balance, and the spend against it.

The balance comes from ``system_flags`` - one row, replaced - because it is a
status board rather than a history: what matters is the last figure a person
read off a billing page, and the audit log already records every time one was
entered. The spend comes from ``costs``, which is the same table the dashboard
totals, so a top-up warning and a spend figure can never disagree.

**Only providers that have actually cost something appear**, plus any the
operator has recorded a balance for. A provider list held as a constant here
would be a second place to update the day a fourth provider is wired, and this
codebase has found that shape of defect eight times.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Final

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from cros.core.clock import Clock, SystemClock, ensure_utc
from cros.core.economics.runway import DEFAULT_WARN_DAYS, ProviderRunway, Runway
from cros.core.errors import CrosError
from cros.core.ports.usage import DEFAULT_CURRENCY, Money
from cros.infrastructure.postgres.flags import flag_store
from cros.infrastructure.postgres.models import Cost

#: Key in ``system_flags``. One entry per provider.
CREDITS_FLAG: Final[str] = "provider_credits"


class RunwayStore:
    """What each provider has left, and how fast it is going."""

    def __init__(self, clock: Clock | None = None) -> None:
        self._clock = clock or SystemClock()

    # --- Writing --------------------------------------------------------

    def record_balance(
        self,
        session: Session,
        provider: str,
        balance: Money,
        *,
        note: str | None = None,
        actor: str = "operator",
    ) -> None:
        """Write down what a person read off the provider's billing page.

        Stamped with *now* rather than with a caller-supplied time, because the
        whole computation below is "this much, then everything CROS spent
        after". A balance dated earlier than the spend it is meant to precede
        would silently double-count.
        """
        if balance.amount < 0:
            raise CrosError(
                "a provider balance cannot be negative",
                provider=provider,
                got=str(balance.amount),
                remediation="record what the billing page shows, or 0 if it is exhausted",
            )
        stored = self._raw(session)
        stored[provider] = {
            "amount": str(balance.amount),
            "currency": balance.currency,
            "at": self._clock.now().isoformat(),
            "note": note,
            # A new balance is the only evidence that a refusal is over, so it
            # clears it. Anything else - a call that happened to succeed, a
            # timer - would be CROS deciding the money question by itself.
            "refused_at": None,
        }
        flag_store.set(
            session,
            CREDITS_FLAG,
            stored,
            reason=f"balance recorded for {provider}",
            actor=actor,
        )

    def record_refusal(
        self, session: Session, provider: str, *, detail: str | None = None
    ) -> None:
        """Write down that the provider refused a call for want of money.

        **The first refusal keeps its moment**, like an outage in
        ``discovery_health`` and for the same reason: a provider called every
        ten minutes whose timestamp was rewritten each attempt would report a
        ten-minute-old problem forever, and the digest would never escalate.

        Recorded even for a provider nobody has ever entered a balance for -
        which is the case this exists for. Until now the only path to a top-up
        warning ran through a figure somebody had typed in, so an account that
        had never been measured could go unpaid indefinitely with every call
        failing and nothing saying why.
        """
        stored = self._raw(session)
        entry = dict(stored.get(provider) or {})
        if entry.get("refused_at"):
            return
        entry["refused_at"] = self._clock.now().isoformat()
        if detail:
            entry["refused_detail"] = detail[:200]
        stored[provider] = entry
        flag_store.set(
            session,
            CREDITS_FLAG,
            stored,
            reason=f"{provider} refused a call for want of credit",
            actor="provider",
        )

    # --- Reading --------------------------------------------------------

    def runway(
        self,
        session: Session,
        *,
        currency: str = DEFAULT_CURRENCY,
        warn_days: int = DEFAULT_WARN_DAYS,
    ) -> Runway:
        now = self._clock.now()
        balances = self._raw(session)
        providers = sorted(set(self._spending_providers(session, currency)) | set(balances))

        return Runway(
            at=now,
            providers=tuple(
                self._one(session, provider, balances.get(provider), currency, now, warn_days)
                for provider in providers
            ),
        )

    def _one(
        self,
        session: Session,
        provider: str,
        entry: dict[str, Any] | None,
        currency: str,
        now: datetime,
        warn_days: int,
    ) -> ProviderRunway:
        balance: Money | None = None
        balance_at: datetime | None = None
        refused_at: datetime | None = None
        if entry:
            refused_at = _moment(entry.get("refused_at"))
            try:
                balance = Money(Decimal(str(entry.get("amount"))), str(entry.get("currency")))
                balance_at = ensure_utc(datetime.fromisoformat(str(entry.get("at"))))
            except (ValueError, ArithmeticError, TypeError):
                # A hand-edited flag must not take the digest down. An
                # unreadable balance is the same as no balance: unknown.
                balance, balance_at = None, None

        spent = (
            self._spend_since(session, provider, balance_at, currency)
            if balance_at is not None
            else Money.zero(currency)
        )
        return ProviderRunway(
            provider=provider,
            balance=balance,
            balance_at=balance_at,
            spent_since=spent,
            at=now,
            warn_days=warn_days,
            refused_at=refused_at,
        )

    def _spend_since(
        self, session: Session, provider: str, since: datetime, currency: str
    ) -> Money:
        """This provider's spend since the balance was recorded.

        ``COALESCE(amount_actual, amount_estimated)`` for the same reason
        ``CostStore.spend_since`` uses it: the provider's own figure when it
        reported one, the price table's when it did not. Waiting for actuals
        would let a day of estimated spend read as no spend at all, which is
        the wrong direction for a warning about running out.
        """
        total = session.execute(
            select(func.sum(func.coalesce(Cost.amount_actual, Cost.amount_estimated))).where(
                Cost.provider == provider,
                Cost.incurred_at >= since,
                Cost.currency == currency,
            )
        ).scalar_one_or_none()
        return Money(total or Decimal("0"), currency)

    def _spending_providers(self, session: Session, currency: str) -> list[str]:
        """Providers with at least one non-zero cost row.

        Non-zero on purpose: local FFmpeg and local Whisper record honest zeros
        and are not things anybody tops up. A runway panel listing them would
        be six lines of "free, forever" above the one line that matters.
        """
        return [
            str(provider)
            for (provider,) in session.execute(
                select(Cost.provider)
                .where(Cost.currency == currency)
                .group_by(Cost.provider)
                .having(func.sum(func.coalesce(Cost.amount_actual, Cost.amount_estimated)) > 0)
            ).all()
        ]

    def _raw(self, session: Session) -> dict[str, Any]:
        stored = flag_store.get(session, CREDITS_FLAG) or {}
        return {key: value for key, value in stored.items() if isinstance(value, dict)}


def _moment(raw: object) -> datetime | None:
    """Read a stored timestamp, or nothing. Never raises.

    Same defensiveness as the balance above: this flag is a JSONB column a
    person can edit, and a status board that raised would take the digest down
    with it.
    """
    if not isinstance(raw, str):
        return None
    try:
        return ensure_utc(datetime.fromisoformat(raw))
    except ValueError:
        return None


runway_store = RunwayStore()
