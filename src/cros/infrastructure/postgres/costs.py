"""Cost recording (SPEC 34, V7 correction #7).

Every priced provider call returns a ``Usage``. This writes it to ``costs``,
inside the caller's transaction, so a spend and the work it paid for either both
land or neither does.

Two decisions worth stating.

**Estimates and actuals go in different columns.** ``amount_actual`` is what the
provider reported; ``amount_estimated`` is what a local price table computed.
Keeping them apart is the only way to ever measure how wrong the price table
is - collapse them into one column and the calibration question becomes
unanswerable.

**The key is the provider's own request id.** Re-running a task that already
paid must not book the spend twice, and the provider's id is the one identifier
that survives our retries. When a provider gives none, the caller supplies a
fallback identity; a randomly generated one would defeat the whole mechanism.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from cros.core.clock import Clock, SystemClock
from cros.core.correlation import get_correlation_id
from cros.core.errors import CrosError
from cros.core.ports.usage import Money, Usage
from cros.core.services.idempotency import cost_key, derive_key
from cros.infrastructure.postgres.models import Cost


def _currency_code(currency: str) -> str:
    if len(currency) != 3 or not currency.isalpha():
        raise CrosError("A spend total needs a 3-letter currency code", got=currency)
    return currency.upper()


class CostStore:
    """Writer over the ``costs`` table."""

    def __init__(self, clock: Clock | None = None) -> None:
        self._clock = clock or SystemClock()

    def record(
        self,
        session: Session,
        usage: Usage,
        *,
        fallback_identity: dict[str, Any] | None = None,
        campaign_id: uuid.UUID | None = None,
        asset_id: uuid.UUID | None = None,
        clip_id: uuid.UUID | None = None,
        account_id: uuid.UUID | None = None,
        post_id: uuid.UUID | None = None,
    ) -> Cost | None:
        """Book one spend. Returns ``None`` when it was already booked.

        Args:
            usage: what the call consumed and cost.
            fallback_identity: business identity to derive a key from when the
                provider returned no request id - for example
                ``{"campaign": campaign_id, "purpose": "brief_parsing"}``. It
                must be stable across retries of the same logical call.
        """
        attribution = {
            "campaign_id": campaign_id,
            "asset_id": asset_id,
            "clip_id": clip_id,
            "account_id": account_id,
            "post_id": post_id,
        }
        if not any(attribution.values()):
            # ``ck_costs_has_attribution`` would catch this at flush time, but
            # as an IntegrityError from somewhere else entirely. An
            # unattributable cost silently distorts profit per campaign, per
            # clip and per hour, so it is worth failing where it happened.
            raise ValueError(
                f"Refusing to record a {usage.provider!r} cost with no entity to "
                "attribute it to; pass at least one of campaign_id, asset_id, "
                "clip_id, account_id or post_id"
            )

        key = self._key_for(usage, fallback_identity)

        values: dict[str, Any] = {
            "provider": usage.provider,
            "category": usage.category.value,
            "currency": usage.cost.currency,
            "units": {name: str(value) for name, value in usage.units.items()},
            **attribution,
            "provider_request_id": usage.provider_request_id,
            "correlation_id": get_correlation_id(),
            "idempotency_key": key,
            "incurred_at": self._clock.now(),
        }
        if usage.is_estimate:
            values["amount_estimated"] = usage.cost.amount
        else:
            values["amount_actual"] = usage.cost.amount

        statement = (
            pg_insert(Cost)
            .values(**values)
            .on_conflict_do_nothing(index_elements=[Cost.idempotency_key])
            .returning(Cost.id)
        )
        inserted = session.execute(statement).scalar_one_or_none()
        if inserted is None:
            return None
        return session.execute(select(Cost).where(Cost.id == inserted)).scalar_one()

    def spend_since(self, session: Session, since: datetime, *, currency: str) -> Money:
        """What has been spent since ``since``, in one currency.

        ``COALESCE(amount_actual, amount_estimated)``: the provider's own figure
        when it reported one, our price table's when it did not. That is the
        best available statement of money committed, which is what a remaining
        budget has to be computed from - waiting for actuals would let a day's
        estimated spend look like no spend at all.

        The currency is a required argument rather than a group-by because there
        is no such thing as a total across currencies without an FX rate, and
        CROS does not have one. Rows in other currencies are excluded, not
        converted.

        Raises:
            CrosError: ``currency`` is not a 3-letter code. Refused before the
                query, because a typo would otherwise return a confident 0.00
                for a budget that has in fact been spent.
        """
        code = _currency_code(currency)
        total = session.execute(
            select(func.sum(func.coalesce(Cost.amount_actual, Cost.amount_estimated))).where(
                Cost.incurred_at >= since,
                Cost.currency == code,
            )
        ).scalar_one_or_none()
        return Money(total or Decimal("0"), code)

    @staticmethod
    def _key_for(usage: Usage, fallback_identity: dict[str, Any] | None) -> str:
        if usage.provider_request_id:
            return cost_key(usage.provider, usage.provider_request_id)
        if not fallback_identity:
            raise ValueError(
                f"Provider {usage.provider!r} returned no request id and no "
                "fallback_identity was supplied; a spend with no stable identity "
                "cannot be recorded idempotently"
            )
        return derive_key(
            "record_cost",
            provider=usage.provider,
            category=usage.category.value,
            **fallback_identity,
        )


cost_store = CostStore()
