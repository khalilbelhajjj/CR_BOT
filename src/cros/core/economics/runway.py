"""How long the money lasts, per paid provider.

Every provider CROS pays is prepaid or metered, and both fail the same way: the
key stops working mid-run, the brief that was being parsed fails, and the first
sign is a campaign parked at a gate nobody understands. This turns that into a
number somebody can act on a week early.

**The balance is entered by a person; the burn is measured.** That split is the
same one M7 already makes about payouts, and it is here for the same reason:
Anthropic does not expose a balance to read, so a balance CROS reported would be
a balance CROS invented. What it *can* do is take the figure the operator read
off the billing page, add the timestamp, and subtract the spend it recorded
itself since - which is a real subtraction over real rows.

**Absence stays absent.** A provider nobody has recorded a balance for has
``remaining=None``, not zero, and does not warn. "We have no idea" and "we are
out of credit" are different sentences and a top-up reminder that could not tell
them apart would either cry wolf on day one or stay silent at the end.

**Runway needs time to exist.** Days remaining is ``remaining / daily burn``,
and a balance recorded ten minutes ago has no meaningful burn behind it. Below
:data:`MIN_OBSERVATION_HOURS` the burn is reported and the runway is ``None`` -
the same refusal the economic engine makes about expected value, for the same
reason.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Final

from cros.core.ports.usage import Money

#: Below this, a burn rate is an artefact of when the balance was typed in
#: rather than a measurement of anything.
MIN_OBSERVATION_HOURS: Final[int] = 6

#: Days of runway below which the operator is told to top up. A week: long
#: enough to notice on a phone and act at a keyboard, short enough that the
#: warning is not permanent background noise.
DEFAULT_WARN_DAYS: Final[int] = 7


@dataclass(frozen=True, slots=True)
class ProviderRunway:
    """One paid provider: what was left, what has gone, and how long that lasts."""

    provider: str
    #: What the operator last read off the provider's own billing page.
    #: ``None`` means nobody has ever recorded one.
    balance: Money | None
    balance_at: datetime | None
    #: Spend CROS recorded since ``balance_at``. Zero when there is no balance
    #: to measure from, which is honest rather than useful.
    spent_since: Money
    at: datetime
    warn_days: int = DEFAULT_WARN_DAYS
    #: When the provider itself last refused a call for want of money.
    #: ``None`` until one does. **This outranks every figure above it**: a
    #: balance is what somebody read off a page at some past moment, and this
    #: is the provider answering, now, that there is nothing left. Cleared by
    #: recording a new balance, which is the only evidence that the refusal is
    #: over.
    refused_at: datetime | None = None

    @property
    def remaining(self) -> Money | None:
        """Balance minus what has gone since. ``None`` without a balance."""
        if self.balance is None:
            return None
        return self.balance - self.spent_since

    @property
    def observed_for(self) -> timedelta | None:
        if self.balance_at is None:
            return None
        return max(self.at - self.balance_at, timedelta(0))

    @property
    def daily_burn(self) -> Money | None:
        """Average spend per day since the balance was recorded.

        ``None`` until there is enough elapsed time for the average to mean
        anything - a balance typed in ten minutes before a 0.08 parse would
        otherwise extrapolate to eleven dollars a day.
        """
        observed = self.observed_for
        if observed is None or observed < timedelta(hours=MIN_OBSERVATION_HOURS):
            return None
        days = Decimal(observed.total_seconds()) / Decimal(86400)
        if days <= 0:  # pragma: no cover - guarded by the hours check above
            return None
        return Money(self.spent_since.amount / days, self.spent_since.currency)

    @property
    def days_left(self) -> int | None:
        """Whole days before this provider runs out, at the observed rate.

        ``None`` when there is no balance or no measurable burn. Deliberately
        *not* infinity when nothing has been spent: a provider that has cost
        nothing yet has an unknown runway, not an endless one, and the moment
        it starts being used the answer changes completely.
        """
        remaining = self.remaining
        burn = self.daily_burn
        if remaining is None or burn is None or burn.amount <= 0:
            return None
        if remaining.amount <= 0:
            return 0
        return int(remaining.amount / burn.amount)

    @property
    def is_exhausted(self) -> bool:
        """Nothing is left. Either the arithmetic says so, or the provider did.

        The second is not a refinement of the first. Arithmetic can only be as
        right as the balance somebody last typed in - and on 2026-09-08 nobody
        ever had, so the subtraction had nothing to subtract from and the whole
        warning stayed silent while an account sat unpaid. A refusal needs no
        balance to be true.
        """
        if self.refused_at is not None:
            return True
        remaining = self.remaining
        return remaining is not None and remaining.amount <= 0

    @property
    def needs_top_up(self) -> bool:
        """Whether to put this in front of the operator.

        Two ways in, and the second matters because it fires without a burn
        rate: a balance already spent to zero is a top-up whether or not enough
        time has passed to measure how fast it went.
        """
        if self.is_exhausted:
            return True
        days = self.days_left
        return days is not None and days <= self.warn_days

    @property
    def is_unknown(self) -> bool:
        """Nobody has ever told CROS what this provider's balance is.

        A provider that has *refused* is not unknown, whatever nobody typed in:
        the amount is unknown, the situation is not, and listing it under "no
        balance recorded, no warning possible" would bury the one line on the
        card that needs acting on.
        """
        return self.balance is None and self.refused_at is None


@dataclass(frozen=True, slots=True)
class Runway:
    """Every paid provider at one moment."""

    at: datetime
    providers: tuple[ProviderRunway, ...] = ()

    @property
    def needing_top_up(self) -> tuple[ProviderRunway, ...]:
        return tuple(p for p in self.providers if p.needs_top_up)

    @property
    def unknown(self) -> tuple[ProviderRunway, ...]:
        """Providers CROS is spending against and has no balance for.

        Worth surfacing separately from a low balance: it is not an emergency,
        but it is the reason there is no warning to give, and an operator who
        thinks they are being watched over should be told they are not.
        """
        return tuple(p for p in self.providers if p.is_unknown)

    @property
    def soonest_days_left(self) -> int | None:
        days = [p.days_left for p in self.providers if p.days_left is not None]
        return min(days) if days else None


__all__ = [
    "DEFAULT_WARN_DAYS",
    "MIN_OBSERVATION_HOURS",
    "ProviderRunway",
    "Runway",
]
