"""The ceilings, asked before the encode rather than after it.

Scoring has refused to *recommend* an over-budget clip since M2. Nothing
refused to *render* one, so a clip driven by hand went past a ceiling the
system had already decided against, and the first record of it was a ``costs``
row written after the money was gone. These are the tests for the other half.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from cros.core.economics.budget import check_render_budget
from cros.core.ports.usage import Money

pytestmark = pytest.mark.unit

CEILING = Money(Decimal("0.50"))
PLENTY = Money(Decimal("5.00"))


def test_a_clip_inside_both_ceilings_is_allowed() -> None:
    verdict = check_render_budget(
        estimated=Money(Decimal("0.0135")),
        per_clip_ceiling=CEILING,
        remaining_today=PLENTY,
    )

    assert verdict.allowed
    assert verdict.code is None


def test_a_clip_over_the_per_clip_ceiling_is_refused() -> None:
    verdict = check_render_budget(
        estimated=Money(Decimal("0.523750")),
        per_clip_ceiling=CEILING,
        remaining_today=PLENTY,
    )

    assert not verdict.allowed
    assert verdict.code == "render_cost_ceiling_exceeded"
    # Both numbers, or the refusal is one nobody can act on.
    assert "0.52" in verdict.reason
    assert "0.50" in verdict.reason


def test_a_clip_priced_exactly_at_the_ceiling_is_allowed() -> None:
    """The ceiling is a limit, not a threshold below which work must stay.

    ``max_cost_per_clip`` is the most a clip may cost. Refusing at exactly that
    figure would make the published number a lie by one cent.
    """
    verdict = check_render_budget(
        estimated=CEILING, per_clip_ceiling=CEILING, remaining_today=PLENTY
    )

    assert verdict.allowed


def test_a_day_with_less_left_than_the_clip_costs_refuses() -> None:
    verdict = check_render_budget(
        estimated=Money(Decimal("0.20")),
        per_clip_ceiling=CEILING,
        remaining_today=Money(Decimal("0.10")),
    )

    assert not verdict.allowed
    assert verdict.code == "daily_budget_exhausted"
    assert "tomorrow" in verdict.reason


def test_a_day_already_over_budget_refuses() -> None:
    """Negative remaining is passed through, not clamped, and still refuses.

    "We are already over" and "there is nothing left" are different facts. The
    guard does not need to tell them apart to answer, but flattening one into
    the other upstream would lose a fact the operator wants.
    """
    verdict = check_render_budget(
        estimated=Money(Decimal("0.01")),
        per_clip_ceiling=CEILING,
        remaining_today=Money(Decimal("-2.00")),
    )

    assert not verdict.allowed
    assert verdict.code == "daily_budget_exhausted"


def test_a_day_with_exactly_enough_left_is_allowed() -> None:
    cost = Money(Decimal("0.20"))

    assert check_render_budget(
        estimated=cost, per_clip_ceiling=CEILING, remaining_today=cost
    ).allowed


def test_an_unpriceable_clip_is_refused_rather_than_waved_through() -> None:
    """The one that would have been easy to get backwards.

    A content type with no recipe cannot be compared to a ceiling at all. The
    tempting reading is "no price, no problem"; the true one is that encoding
    it means spending an unknown amount, which is the exact thing the ceilings
    exist to prevent.
    """
    verdict = check_render_budget(
        estimated=None, per_clip_ceiling=CEILING, remaining_today=PLENTY
    )

    assert not verdict.allowed
    assert verdict.code == "render_cost_unpriceable"
    assert "not one that costs nothing" in verdict.reason


def test_the_per_clip_ceiling_is_reported_before_the_daily_one() -> None:
    """Order matters, because only one of the two refusals is fixed by waiting.

    A clip that breaches both should send the operator to the ceiling or the
    recipe, not to bed. Reporting "come back tomorrow" for a clip that will
    breach the per-clip ceiling tomorrow too is advice that wastes a day.
    """
    verdict = check_render_budget(
        estimated=Money(Decimal("9.99")),
        per_clip_ceiling=CEILING,
        remaining_today=Money(Decimal("0.10")),
    )

    assert verdict.code == "render_cost_ceiling_exceeded"


def test_a_currency_mismatch_is_refused_rather_than_compared() -> None:
    """``Money`` refuses to compare across currencies, and that must not be
    softened here into a silent pass."""
    with pytest.raises(Exception, match="different currencies"):
        check_render_budget(
            estimated=Money(Decimal("0.10"), "EUR"),
            per_clip_ceiling=CEILING,
            remaining_today=PLENTY,
        )
