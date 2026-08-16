"""What the cost store refuses before it ever reaches the database.

The aggregate itself is an integration concern, but its refusal is not: a spend
total asked for in a currency that does not exist must fail loudly, because the
alternative is a confident ``0.00`` for a budget that has in fact been spent -
and a budget that reads as untouched is a budget that gets spent twice.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from cros.core.errors import CrosError
from cros.infrastructure.postgres.costs import cost_store

pytestmark = pytest.mark.unit

SINCE = datetime(2026, 8, 16, tzinfo=UTC)


@pytest.mark.parametrize("currency", ["US", "USDD", "12A", ""])
def test_a_malformed_currency_is_refused_before_the_query(currency: str) -> None:
    # No session is passed: the check has to happen before anything touches one.
    with pytest.raises(CrosError, match="3-letter currency code"):
        cost_store.spend_since(None, SINCE, currency=currency)  # type: ignore[arg-type]
