"""Money and usage accounting tests (SPEC 34).

Money is exact or it is wrong. These tests pin down that CROS cannot represent
a cost as a float, cannot add two currencies, and keeps enough precision for
sub-cent provider charges - the ones that only matter once you have made a few
thousand of them.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from cros.core.domain.enums import ConfidenceLevel, CostCategory, RiskLevel
from cros.core.errors import CrosError
from cros.core.ports.usage import Money, ProviderCall, Usage

pytestmark = pytest.mark.unit


class TestMoney:
    def test_exact_addition(self) -> None:
        """0.1 + 0.2 == 0.3, which is the entire reason floats are banned."""
        total = Money.of("0.1") + Money.of("0.2")
        assert total.amount == Decimal("0.300000")

    def test_sub_cent_precision_is_preserved(self) -> None:
        """A 900-token completion can cost $0.0027; rounding it to cents loses it."""
        assert Money.of("0.000001").amount == Decimal("0.000001")
        assert not Money.of("0.000001").is_zero

    def test_float_construction_is_refused(self) -> None:
        with pytest.raises(CrosError, match="float"):
            Money.of(0.1)  # type: ignore[arg-type]

    def test_float_scaling_is_refused(self) -> None:
        with pytest.raises(CrosError, match="float"):
            Money.of("1") * 1.5  # type: ignore[operator]

    def test_currency_mismatch_is_refused(self) -> None:
        with pytest.raises(CrosError, match="currencies"):
            Money.of("1", "USD") + Money.of("1", "EUR")

    def test_currency_is_normalised(self) -> None:
        assert Money.of("1", "usd").currency == "USD"

    def test_invalid_currency_is_refused(self) -> None:
        with pytest.raises(CrosError):
            Money.of("1", "DOLLARS")

    def test_comparison(self) -> None:
        assert Money.of("1") < Money.of("2")
        assert Money.of("2") <= Money.of("2")

    def test_display_rounds_only_for_humans(self) -> None:
        money = Money.of("0.005")
        assert money.display() == "0.01 USD"
        assert money.amount == Decimal("0.005000")

    def test_subtraction_can_go_negative(self) -> None:
        """Net value below zero is a real, reportable outcome - not an error."""
        assert (Money.of("1") - Money.of("3")).amount == Decimal("-2.000000")

    def test_zero(self) -> None:
        assert Money.zero().is_zero

    def test_is_frozen(self) -> None:
        money = Money.of("1")
        with pytest.raises(Exception):  # noqa: B017 - dataclasses raise FrozenInstanceError
            money.amount = Decimal("2")  # type: ignore[misc]


class TestUsage:
    def test_free_usage_costs_nothing(self) -> None:
        usage = Usage.free("local-whisper", CostCategory.TRANSCRIPTION)
        assert usage.cost.is_zero
        assert usage.category is CostCategory.TRANSCRIPTION

    def test_estimate_flag_separates_predicted_from_actual(self) -> None:
        """V7 #7: the gap between the two is the only honest calibration input."""
        estimated = Usage(
            provider="p", category=CostCategory.LLM, cost=Money.of("0.01"), is_estimate=True
        )
        actual = Usage(provider="p", category=CostCategory.LLM, cost=Money.of("0.013"))
        assert estimated.is_estimate
        assert not actual.is_estimate

    def test_provider_call_pairs_result_with_usage(self) -> None:
        """Ports return both so no path can get a result and skip the cost."""
        call: ProviderCall[str] = ProviderCall(
            result="ok", usage=Usage.free("p", CostCategory.OTHER)
        )
        assert call.result == "ok"
        assert call.usage.cost.is_zero


class TestOrdinalScales:
    def test_risk_is_ordinal_not_probabilistic(self) -> None:
        """SPEC 7.2: publishing 'ban risk: 3%' would be a fabricated number."""
        assert RiskLevel.LOW.rank < RiskLevel.MEDIUM.rank < RiskLevel.HIGH.rank
        assert RiskLevel.BLOCKED.rank > RiskLevel.HIGH.rank
        assert not hasattr(RiskLevel.LOW, "probability")

    @pytest.mark.parametrize(
        ("n", "expected"),
        [
            (0, ConfidenceLevel.NO_DATA),
            (1, ConfidenceLevel.LOW),
            (4, ConfidenceLevel.LOW),
            (5, ConfidenceLevel.MEDIUM),
            (19, ConfidenceLevel.MEDIUM),
            (20, ConfidenceLevel.HIGH),
        ],
    )
    def test_confidence_requires_observations(self, n: int, expected: ConfidenceLevel) -> None:
        """V7 #2: no percentage without data.

        With zero observations the answer is NO_DATA - never '84%'.
        """
        assert ConfidenceLevel.from_sample_size(n) is expected

    def test_no_data_is_the_default_for_a_cold_system(self) -> None:
        assert ConfidenceLevel.from_sample_size(0) is ConfidenceLevel.NO_DATA
