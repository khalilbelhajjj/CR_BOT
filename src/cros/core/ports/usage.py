"""Money and provider usage accounting (SPEC 34).

Money is ``Decimal``, never ``float``. Provider costs are frequently
sub-cent (a 900-token completion can cost $0.0027) so amounts are carried at
six decimal places and only rounded for display.

Every priced operation returns a :class:`Usage`. It records what was consumed,
what it cost, and the provider's own request id - the last one being what makes
a disputed invoice line traceable back to a single call.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Final, Generic, TypeVar

from cros.core.domain.enums import CostCategory
from cros.core.errors import CrosError

#: Internal precision for monetary amounts.
MONEY_QUANT: Final[Decimal] = Decimal("0.000001")
DISPLAY_QUANT: Final[Decimal] = Decimal("0.01")
DEFAULT_CURRENCY: Final[str] = "USD"


@dataclass(frozen=True, slots=True, order=False)
class Money:
    """An exact monetary amount in a single currency."""

    amount: Decimal
    currency: str = DEFAULT_CURRENCY

    def __post_init__(self) -> None:
        if not isinstance(self.amount, Decimal):
            raise CrosError("Money.amount must be a Decimal", got=type(self.amount).__name__)
        if len(self.currency) != 3 or not self.currency.isalpha():
            raise CrosError("Money.currency must be a 3-letter code", got=self.currency)
        object.__setattr__(self, "amount", self.amount.quantize(MONEY_QUANT, ROUND_HALF_UP))
        object.__setattr__(self, "currency", self.currency.upper())

    @staticmethod
    def zero(currency: str = DEFAULT_CURRENCY) -> Money:
        return Money(Decimal("0"), currency)

    @staticmethod
    def of(value: str | int | Decimal, currency: str = DEFAULT_CURRENCY) -> Money:
        """Build from a string or integer. ``float`` is deliberately refused."""
        if isinstance(value, float):  # pragma: no cover - defensive
            raise CrosError("Refusing to build Money from a float; pass a str or Decimal")
        return Money(Decimal(value), currency)

    def _check(self, other: Money) -> None:
        if self.currency != other.currency:
            raise CrosError(
                "Cannot combine amounts in different currencies",
                left=self.currency,
                right=other.currency,
            )

    def __add__(self, other: Money) -> Money:
        self._check(other)
        return Money(self.amount + other.amount, self.currency)

    def __sub__(self, other: Money) -> Money:
        self._check(other)
        return Money(self.amount - other.amount, self.currency)

    def __mul__(self, factor: Decimal | int) -> Money:
        if isinstance(factor, float):  # pragma: no cover - defensive
            raise CrosError("Refusing to scale Money by a float")
        return Money(self.amount * Decimal(factor), self.currency)

    def __lt__(self, other: Money) -> bool:
        self._check(other)
        return self.amount < other.amount

    def __le__(self, other: Money) -> bool:
        self._check(other)
        return self.amount <= other.amount

    @property
    def is_zero(self) -> bool:
        return self.amount == 0

    def display(self) -> str:
        return f"{self.amount.quantize(DISPLAY_QUANT, ROUND_HALF_UP)} {self.currency}"

    def __str__(self) -> str:
        return self.display()


@dataclass(frozen=True, slots=True)
class Usage:
    """What one provider call consumed and what it cost.

    ``cost`` is what CROS believes it spent. It is written to ``costs`` as
    ``amount_actual`` when the provider reports real usage, and as
    ``amount_estimated`` when it is derived from a price table (V7 correction
    #7 - the difference between the two is what makes calibration measurable).
    """

    provider: str
    category: CostCategory
    cost: Money
    is_estimate: bool = False
    units: dict[str, int | Decimal] = field(default_factory=dict)
    provider_request_id: str | None = None
    latency_ms: int | None = None
    model: str | None = None

    @staticmethod
    def free(provider: str, category: CostCategory = CostCategory.OTHER) -> Usage:
        """Usage for an operation that costs nothing - a fake, or a local call."""
        return Usage(provider=provider, category=category, cost=Money.zero())


T = TypeVar("T")


# NOTE: no ``slots=True`` here. Combining slots with Generic re-creates the
# class and has historically interfered with subscription on 3.11.
@dataclass(frozen=True)
class ProviderCall(Generic[T]):
    """A provider result paired with its usage.

    Ports return this rather than a bare value so that no code path can obtain
    a result while forgetting to account for its cost.
    """

    result: T
    usage: Usage
    raw: dict[str, Any] = field(default_factory=dict)
