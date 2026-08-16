"""Loading and validating the economic policy document (SPEC 18, SPEC 34).

The same discipline as the ethical policy loader beside it, for the same reason:
this file is configuration and it is treated with the suspicion configuration
deserves. A malformed price, a recipe naming a price that does not exist, an
absent budget ceiling - each one stops the process.

A cost model that fails open is worse than no cost model. A missing price
silently read as zero makes every clip look free, and "free" propagates straight
through break-even into a recommendation. So there are no defaults here: every
value the engine needs is either present and valid in the file, or the loader
refuses.

Loading is lazy and cached. It never happens at import time - the domain does no
I/O when it is merely imported, and an architecture test enforces that.
"""

from __future__ import annotations

import hashlib
from collections import Counter
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path
from typing import Any, Final

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from cros.core.domain.enums import ContentType, CostCategory
from cros.core.errors import ConfigurationError

DEFAULT_ECONOMIC_POLICY_PATH: Final[Path] = Path(__file__).with_name("economic_policy.yaml")

#: Fields the loader computes. A file that tries to set them is rejected rather
#: than silently overridden - a policy that lies about its own digest would
#: defeat the point of having one.
_COMPUTED_FIELDS: Final[frozenset[str]] = frozenset({"content_digest", "source_path"})


def _decimal(value: object, *, field: str) -> Decimal:
    """Parse a YAML scalar into an exact ``Decimal``.

    ``float`` is refused outright rather than converted. A price written as
    ``0.004`` instead of ``"0.004"`` arrives as a binary float that is not
    exactly four thousandths, and a cost model built on inexact money is the
    thing this whole project spells ``Decimal`` to avoid.
    """
    if isinstance(value, float):
        raise ValueError(
            f"{field} must be quoted so it parses exactly (got the float {value!r}); "
            f'write "{value}" instead'
        )
    if isinstance(value, bool) or not isinstance(value, str | int | Decimal):
        raise ValueError(f"{field} must be a quoted decimal string or an integer, got {value!r}")
    try:
        return Decimal(value)
    except InvalidOperation as exc:
        raise ValueError(f"{field} is not a valid decimal: {value!r}") from exc


class UnitPrice(BaseModel):
    """One priced unit of production. Checkable against an invoice."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(min_length=1, max_length=64)
    category: CostCategory
    unit: str = Field(min_length=1, max_length=64)
    unit_price: Decimal
    note: str | None = None

    @field_validator("unit_price", mode="before")
    @classmethod
    def _exact(cls, value: object) -> Decimal:
        return _decimal(value, field="unit_price")

    @field_validator("unit_price")
    @classmethod
    def _not_negative(cls, value: Decimal) -> Decimal:
        # Zero is legal and meaningful: local transcription and local FFmpeg
        # genuinely have no marginal provider cost. Negative is not.
        if value < 0:
            raise ValueError(f"unit_price cannot be negative, got {value}")
        return value


class RecipeLine(BaseModel):
    """How much of one priced unit a single clip consumes."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    price_id: str = Field(min_length=1, max_length=64)
    quantity: Decimal

    @field_validator("quantity", mode="before")
    @classmethod
    def _exact(cls, value: object) -> Decimal:
        return _decimal(value, field="quantity")

    @field_validator("quantity")
    @classmethod
    def _positive(cls, value: Decimal) -> Decimal:
        # Unlike a price, a quantity of zero is meaningless: a line that
        # consumes nothing is a line that should not be written down.
        if value <= 0:
            raise ValueError(f"quantity must be greater than zero, got {value}")
        return value


class Budgets(BaseModel):
    """Hard spending ceilings. Neither may be omitted."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    max_cost_per_clip: Decimal
    max_daily_infrastructure_cost: Decimal

    @field_validator("max_cost_per_clip", "max_daily_infrastructure_cost", mode="before")
    @classmethod
    def _exact(cls, value: object) -> Decimal:
        return _decimal(value, field="a budget")

    @field_validator("max_cost_per_clip", "max_daily_infrastructure_cost")
    @classmethod
    def _positive(cls, value: Decimal) -> Decimal:
        # A ceiling of zero would refuse every campaign, which reads as a broken
        # system rather than as a policy. Turning CROS off is what the kill
        # switch is for.
        if value <= 0:
            raise ValueError(f"a budget ceiling must be greater than zero, got {value}")
        return value


class Thresholds(BaseModel):
    """The operator floors that make a verdict decidable with zero observations.

    CROS has no view history, so most of what an economic engine would normally
    weigh is unavailable. These are the numbers that let it decide anyway: how
    many views it is willing to assume are reachable without asking, how thin a
    pool it treats as contested, and how small a margin is not worth the work.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    break_even_views_ceiling: int = Field(gt=0)
    saturation_min_paid_creators: int = Field(gt=0)
    saturation_deadline_days: int = Field(gt=0)
    #: The second floor, alongside ``break_even_views_ceiling``. Without it a
    #: margin of one millionth of a dollar reads as viable, because it is
    #: arithmetically positive.
    min_margin_per_unit: Decimal

    @field_validator("min_margin_per_unit", mode="before")
    @classmethod
    def _exact(cls, value: object) -> Decimal:
        return _decimal(value, field="min_margin_per_unit")

    @field_validator("min_margin_per_unit")
    @classmethod
    def _positive(cls, value: Decimal) -> Decimal:
        # Zero would restore exactly the behaviour this floor exists to prevent:
        # every positive margin, however meaningless, passing as worthwhile.
        if value <= 0:
            raise ValueError(f"min_margin_per_unit must be greater than zero, got {value}")
        return value


class EconomicPolicy(BaseModel):
    """A whole cost model, pinned to the bytes it was read from."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    policy_version: str = Field(min_length=1, max_length=16)
    currency: str = Field(min_length=3, max_length=3)
    prices: tuple[UnitPrice, ...] = Field(min_length=1)
    recipes: dict[ContentType, tuple[RecipeLine, ...]]
    budgets: Budgets
    thresholds: Thresholds
    #: SHA-256 of the file. ``policy_version`` is maintained by a human and can
    #: therefore be forgotten; the digest cannot.
    content_digest: str
    source_path: str | None = None

    @field_validator("currency")
    @classmethod
    def _currency_code(cls, value: str) -> str:
        if not value.isalpha():
            raise ValueError(f"currency must be a 3-letter code, got {value!r}")
        return value.upper()

    @field_validator("prices")
    @classmethod
    def _unique_price_ids(cls, value: tuple[UnitPrice, ...]) -> tuple[UnitPrice, ...]:
        counts = Counter(price.id for price in value)
        duplicates = sorted(pid for pid, n in counts.items() if n > 1)
        if duplicates:
            raise ValueError(f"duplicate price ids: {duplicates}")
        return value

    @field_validator("recipes")
    @classmethod
    def _non_empty_recipes(
        cls, value: dict[ContentType, tuple[RecipeLine, ...]]
    ) -> dict[ContentType, tuple[RecipeLine, ...]]:
        for content_type, lines in value.items():
            if not lines:
                raise ValueError(f"the recipe for {content_type.value} has no lines")
            counts = Counter(line.price_id for line in lines)
            repeated = sorted(pid for pid, n in counts.items() if n > 1)
            if repeated:
                raise ValueError(
                    f"the recipe for {content_type.value} names {repeated} more than once; "
                    "combine them into a single line so the quantity is unambiguous"
                )
        return value

    def model_post_init(self, _context: object) -> None:
        """Cross-check the recipes against the price table.

        A recipe naming a price that does not exist is the failure this whole
        module is shaped around: without this check it would load cleanly and
        then price that line at nothing.
        """
        known = {price.id for price in self.prices}
        for content_type, lines in self.recipes.items():
            unknown = sorted({line.price_id for line in lines} - known)
            if unknown:
                raise ValueError(
                    f"the recipe for {content_type.value} names unknown price ids {unknown}; "
                    f"known ids are {sorted(known)}"
                )

    # --- Queries ------------------------------------------------------------

    @property
    def version_tag(self) -> str:
        """What gets persisted alongside a score.

        Combines the human version with a prefix of the digest, so two runs of
        "policy 1.0" that were not in fact the same file are distinguishable
        after the fact. Short enough for ``campaign_scores.policy_version``.
        """
        return f"{self.policy_version}+{self.content_digest[:12]}"

    def price(self, price_id: str) -> UnitPrice | None:
        return next((p for p in self.prices if p.id == price_id), None)

    def recipe(self, content_type: ContentType) -> tuple[RecipeLine, ...] | None:
        """The recipe for a content type, or ``None`` if the file has none.

        ``None`` means "cannot be priced", which the engine turns into a refusal
        to score. It never means "costs nothing".
        """
        return self.recipes.get(content_type)

    def cost_per_clip(self, content_type: ContentType) -> Decimal | None:
        """Estimated cost of producing one clip of this type.

        ``None`` when the type has no recipe. Returned as a ``Decimal`` rather
        than a ``Money`` so that this module stays free of the ports package;
        the engine wraps it, in the policy's currency.
        """
        lines = self.recipe(content_type)
        if lines is None:
            return None
        total = Decimal("0")
        for line in lines:
            price = self.price(line.price_id)
            if price is None:  # pragma: no cover - model_post_init forbids this
                return None
            total += price.unit_price * line.quantity
        return total


def load_economic_policy(path: Path | None = None) -> EconomicPolicy:
    """Read, validate and cache the cost model.

    Raises:
        ConfigurationError: the file is missing, unreadable, not valid YAML, or
            does not satisfy the schema. In every case the caller is expected to
            fail rather than proceed with a half-priced model.
    """
    return _load_economic_policy_cached(str(path or DEFAULT_ECONOMIC_POLICY_PATH))


@lru_cache(maxsize=8)
def _load_economic_policy_cached(path_str: str) -> EconomicPolicy:
    path = Path(path_str)

    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ConfigurationError(
            f"Cannot read the economic policy at {path}",
            path=str(path),
            remediation="Check the file exists and is readable by the worker user.",
        ) from exc

    digest = hashlib.sha256(raw).hexdigest()

    try:
        document: Any = yaml.safe_load(raw.decode("utf-8"))
    except (yaml.YAMLError, UnicodeDecodeError) as exc:
        raise ConfigurationError(
            f"The economic policy at {path} is not valid UTF-8 YAML",
            path=str(path),
            detail=str(exc),
        ) from exc

    if not isinstance(document, dict):
        raise ConfigurationError(
            f"The economic policy at {path} must be a YAML mapping",
            path=str(path),
            got=type(document).__name__,
        )

    intruders = _COMPUTED_FIELDS & set(document)
    if intruders:
        raise ConfigurationError(
            "The economic policy sets fields the loader computes",
            path=str(path),
            fields=sorted(intruders),
        )

    try:
        return EconomicPolicy(**document, content_digest=digest, source_path=str(path))
    except ValidationError as exc:
        raise ConfigurationError(
            f"The economic policy at {path} does not satisfy the policy schema",
            path=str(path),
            detail=exc.errors(include_url=False),
        ) from exc


def reset_economic_policy_cache() -> None:
    """Drop cached policies. Tests and hot reload only."""
    _load_economic_policy_cached.cache_clear()
