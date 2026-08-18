"""Economic policy loading (SPEC 18, SPEC 34).

This file is the cost model, and every failure mode here has the same required
outcome: refuse to start. A process running on a price table it could not read
would price clips at nothing, and "free" propagates through break-even straight
into a recommendation.

The recurring theme in the refusals below is that no value has a default. A
missing price is not zero, a missing recipe is not "costs nothing", and an
omitted budget ceiling is not "unlimited".
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from cros.core.domain.enums import ContentType, CostCategory
from cros.core.errors import ConfigurationError
from cros.core.policies import (
    DEFAULT_ECONOMIC_POLICY_PATH,
    load_economic_policy,
    reset_economic_policy_cache,
)
from cros.core.policies.economic_loader import Budgets, EconomicPolicy, RecipeLine, UnitPrice

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _clean_cache() -> None:
    reset_economic_policy_cache()


def _write(tmp_path: Path, body: str, name: str = "economics.yaml") -> Path:
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    return path


VALID = """\
policy_version: "9.9"
currency: USD
prices:
  - id: render
    category: COMPUTE
    unit: clip
    unit_price: "0.100000"
  - id: caption
    category: LLM
    unit: call
    unit_price: "0.020000"
recipes:
  B_CREATIVE_CLIP:
    - {price_id: render, quantity: "2"}
    - {price_id: caption, quantity: "1"}
budgets:
  max_cost_per_clip: "0.50"
  max_daily_infrastructure_cost: "5.00"
thresholds:
  break_even_views_ceiling: 50000
  observation_maturity_days: 7
  saturation_min_paid_creators: 10
  saturation_deadline_days: 3
  min_margin_per_unit: "0.25"
"""


class TestShippedPolicy:
    def test_the_default_policy_loads(self) -> None:
        policy = load_economic_policy()
        assert policy.prices
        assert policy.recipes
        assert policy.policy_version

    def test_every_content_type_can_be_priced(self) -> None:
        """A content type with no recipe cannot be scored at all.

        All five are in scope by M4, so all five need a price now - otherwise
        the omission surfaces as a refusal to score a legitimate campaign.
        """
        policy = load_economic_policy()
        for content_type in ContentType:
            assert policy.cost_per_clip(content_type) is not None, content_type

    def test_clipping_fits_the_shipped_ceiling(self) -> None:
        """A default that refuses every campaign is a broken default.

        The four clipping types must all fit, because they are what CROS is for.
        """
        policy = load_economic_policy()
        clipping = [t for t in ContentType if t is not ContentType.AI_UGC]
        for content_type in clipping:
            cost = policy.cost_per_clip(content_type)
            assert cost is not None
            assert cost <= policy.budgets.max_cost_per_clip, content_type

    def test_ai_ugc_does_not_fit_the_shipped_ceiling(self) -> None:
        """TYPE E costs more per clip than the operator's chosen ceiling allows.

        This is not a misconfiguration, it is the arithmetic of the budget that
        was chosen: hosted voice and avatar rendering dominate an AI UGC clip,
        and $0.50 does not cover them. The consequence is that TYPE E campaigns
        are refused with ``cost_ceiling_exceeded`` until either the ceiling rises
        or the rendering price falls.

        Asserted rather than left implicit so the trade-off is visible in the
        suite. Raising ``max_cost_per_clip`` past the TYPE E cost will fail this
        test, which is the correct moment to notice that AI UGC just became
        affordable.
        """
        policy = load_economic_policy()
        cost = policy.cost_per_clip(ContentType.AI_UGC)
        assert cost is not None
        assert policy.budgets.max_cost_per_clip < cost

    def test_version_tag_fits_the_database_column(self) -> None:
        """``campaign_scores.policy_version`` is VARCHAR(32)."""
        assert len(load_economic_policy().version_tag) <= 32

    def test_default_path_points_at_the_shipped_file(self) -> None:
        assert DEFAULT_ECONOMIC_POLICY_PATH.is_file()


class TestCostArithmetic:
    def test_cost_is_the_sum_of_price_times_quantity(self, tmp_path: Path) -> None:
        policy = load_economic_policy(_write(tmp_path, VALID))
        # 2 x 0.10 + 1 x 0.02
        assert policy.cost_per_clip(ContentType.CREATIVE_CLIP) == Decimal("0.22")

    def test_cost_is_exact_not_floating(self, tmp_path: Path) -> None:
        """Quoted decimals must survive as decimals.

        0.1 + 0.2 as binary floats is famously not 0.3. Sub-cent provider prices
        summed over a month of clips is exactly where that error becomes money.
        """
        body = VALID.replace('unit_price: "0.100000"', 'unit_price: "0.1"').replace(
            'quantity: "2"', 'quantity: "3"'
        )
        policy = load_economic_policy(_write(tmp_path, body))
        assert policy.cost_per_clip(ContentType.CREATIVE_CLIP) == Decimal("0.32")

    def test_a_type_with_no_recipe_cannot_be_priced(self, tmp_path: Path) -> None:
        """``None`` means "cannot be priced". It must never read as zero."""
        policy = load_economic_policy(_write(tmp_path, VALID))
        assert policy.recipe(ContentType.AI_UGC) is None
        assert policy.cost_per_clip(ContentType.AI_UGC) is None

    def test_price_lookup(self, tmp_path: Path) -> None:
        policy = load_economic_policy(_write(tmp_path, VALID))
        found = policy.price("render")
        assert found is not None
        assert found.category is CostCategory.COMPUTE
        assert policy.price("no-such-price") is None

    def test_a_zero_price_is_legal(self, tmp_path: Path) -> None:
        """Local transcription and local FFmpeg genuinely cost nothing per unit."""
        body = VALID.replace('unit_price: "0.100000"', 'unit_price: "0.000000"')
        policy = load_economic_policy(_write(tmp_path, body))
        assert policy.cost_per_clip(ContentType.CREATIVE_CLIP) == Decimal("0.02")


class TestDigest:
    def test_digest_pins_the_file_contents(self, tmp_path: Path) -> None:
        """A version bump that was forgotten is still detectable."""
        first = load_economic_policy(_write(tmp_path, VALID))
        reset_economic_policy_cache()
        edited = VALID.replace('unit_price: "0.100000"', 'unit_price: "0.110000"')
        second = load_economic_policy(_write(tmp_path, edited))

        assert first.policy_version == second.policy_version
        assert first.content_digest != second.content_digest
        assert first.version_tag != second.version_tag

    def test_identical_bytes_give_an_identical_digest(self, tmp_path: Path) -> None:
        one = load_economic_policy(_write(tmp_path, VALID, "a.yaml"))
        two = load_economic_policy(_write(tmp_path, VALID, "b.yaml"))
        assert one.source_path != two.source_path
        assert one.content_digest == two.content_digest


class TestRefusals:
    def test_missing_file_refuses(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigurationError, match="Cannot read"):
            load_economic_policy(tmp_path / "absent.yaml")

    def test_malformed_yaml_refuses(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigurationError, match="not valid UTF-8 YAML"):
            load_economic_policy(_write(tmp_path, "policy_version: [unclosed\n"))

    def test_non_mapping_refuses(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigurationError, match="must be a YAML mapping"):
            load_economic_policy(_write(tmp_path, "- just\n- a\n- list\n"))

    def test_file_cannot_declare_its_own_digest(self, tmp_path: Path) -> None:
        body = VALID + 'content_digest: "0000"\n'
        with pytest.raises(ConfigurationError, match="fields the loader computes"):
            load_economic_policy(_write(tmp_path, body))

    def test_unknown_top_level_key_refuses(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigurationError, match="policy schema"):
            load_economic_policy(_write(tmp_path, VALID + "surprise: true\n"))

    # --- the failure this module exists to prevent ---------------------------

    def test_a_recipe_naming_an_unknown_price_refuses(self, tmp_path: Path) -> None:
        """Otherwise the line prices at nothing and the clip looks cheaper."""
        body = VALID.replace("price_id: caption", "price_id: typo_caption")
        with pytest.raises(ConfigurationError, match="policy schema"):
            load_economic_policy(_write(tmp_path, body))

    def test_an_unquoted_float_price_refuses(self, tmp_path: Path) -> None:
        """0.004 as a YAML float is not exactly four thousandths."""
        body = VALID.replace('unit_price: "0.100000"', "unit_price: 0.1")
        with pytest.raises(ConfigurationError, match="policy schema"):
            load_economic_policy(_write(tmp_path, body))

    def test_an_unquoted_float_quantity_refuses(self, tmp_path: Path) -> None:
        body = VALID.replace('quantity: "2"', "quantity: 2.5")
        with pytest.raises(ConfigurationError, match="policy schema"):
            load_economic_policy(_write(tmp_path, body))

    def test_a_negative_price_refuses(self, tmp_path: Path) -> None:
        body = VALID.replace('unit_price: "0.100000"', 'unit_price: "-0.100000"')
        with pytest.raises(ConfigurationError, match="policy schema"):
            load_economic_policy(_write(tmp_path, body))

    def test_a_zero_quantity_refuses(self, tmp_path: Path) -> None:
        """A line that consumes nothing should not be written down."""
        body = VALID.replace('quantity: "2"', 'quantity: "0"')
        with pytest.raises(ConfigurationError, match="policy schema"):
            load_economic_policy(_write(tmp_path, body))

    def test_a_non_decimal_price_refuses(self, tmp_path: Path) -> None:
        body = VALID.replace('unit_price: "0.100000"', 'unit_price: "cheap"')
        with pytest.raises(ConfigurationError, match="policy schema"):
            load_economic_policy(_write(tmp_path, body))

    def test_duplicate_price_ids_refuse(self, tmp_path: Path) -> None:
        body = VALID.replace(
            '  - id: caption\n    category: LLM\n    unit: call\n    unit_price: "0.020000"\n',
            '  - id: render\n    category: LLM\n    unit: call\n    unit_price: "0.020000"\n',
        )
        with pytest.raises(ConfigurationError, match="policy schema"):
            load_economic_policy(_write(tmp_path, body))

    def test_a_repeated_price_within_one_recipe_refuses(self, tmp_path: Path) -> None:
        """Two lines for the same price make the quantity ambiguous."""
        body = VALID.replace(
            '    - {price_id: caption, quantity: "1"}',
            '    - {price_id: render, quantity: "1"}',
        )
        with pytest.raises(ConfigurationError, match="policy schema"):
            load_economic_policy(_write(tmp_path, body))

    def test_an_unknown_content_type_refuses(self, tmp_path: Path) -> None:
        body = VALID.replace("B_CREATIVE_CLIP:", "F_TELEPATHY:")
        with pytest.raises(ConfigurationError, match="policy schema"):
            load_economic_policy(_write(tmp_path, body))

    def test_an_unknown_cost_category_refuses(self, tmp_path: Path) -> None:
        body = VALID.replace("category: COMPUTE", "category: VIBES")
        with pytest.raises(ConfigurationError, match="policy schema"):
            load_economic_policy(_write(tmp_path, body))

    def test_an_empty_price_table_refuses(self, tmp_path: Path) -> None:
        body = VALID.replace(
            '  - id: render\n    category: COMPUTE\n    unit: clip\n    unit_price: "0.100000"\n',
            "",
        ).replace(
            '  - id: caption\n    category: LLM\n    unit: call\n    unit_price: "0.020000"\n',
            "",
        )
        with pytest.raises(ConfigurationError, match="policy schema"):
            load_economic_policy(_write(tmp_path, body.replace("prices:\n", "prices: []\n")))

    # --- budgets and thresholds have no defaults ----------------------------

    @pytest.mark.parametrize(
        "ceiling",
        ["max_cost_per_clip", "max_daily_infrastructure_cost"],
    )
    def test_an_omitted_budget_ceiling_refuses(self, tmp_path: Path, ceiling: str) -> None:
        """A ceiling that can be omitted is a ceiling that will be omitted."""
        body = "\n".join(line for line in VALID.splitlines() if ceiling not in line) + "\n"
        with pytest.raises(ConfigurationError, match="policy schema"):
            load_economic_policy(_write(tmp_path, body))

    @pytest.mark.parametrize("value", ["0", "-1.00"])
    def test_a_non_positive_budget_refuses(self, tmp_path: Path, value: str) -> None:
        body = VALID.replace('max_cost_per_clip: "0.50"', f'max_cost_per_clip: "{value}"')
        with pytest.raises(ConfigurationError, match="policy schema"):
            load_economic_policy(_write(tmp_path, body))

    @pytest.mark.parametrize(
        "threshold",
        [
            "break_even_views_ceiling",
            "saturation_min_paid_creators",
            "saturation_deadline_days",
            "min_margin_per_unit",
        ],
    )
    def test_an_omitted_threshold_refuses(self, tmp_path: Path, threshold: str) -> None:
        body = "\n".join(line for line in VALID.splitlines() if threshold not in line) + "\n"
        with pytest.raises(ConfigurationError, match="policy schema"):
            load_economic_policy(_write(tmp_path, body))

    def test_a_non_positive_threshold_refuses(self, tmp_path: Path) -> None:
        body = VALID.replace("break_even_views_ceiling: 50000", "break_even_views_ceiling: 0")
        with pytest.raises(ConfigurationError, match="policy schema"):
            load_economic_policy(_write(tmp_path, body))

    @pytest.mark.parametrize("value", ["0", "-0.01"])
    def test_a_non_positive_margin_floor_refuses(self, tmp_path: Path, value: str) -> None:
        """A floor of zero is the absence of a floor, written down.

        It would readmit exactly what the floor exists to exclude: a margin of
        one millionth of a dollar, viable because it is positive.
        """
        body = VALID.replace('min_margin_per_unit: "0.25"', f'min_margin_per_unit: "{value}"')
        with pytest.raises(ConfigurationError, match="policy schema"):
            load_economic_policy(_write(tmp_path, body))

    def test_an_unquoted_margin_floor_refuses(self, tmp_path: Path) -> None:
        """The same exactness rule as every other amount in the file."""
        body = VALID.replace('min_margin_per_unit: "0.25"', "min_margin_per_unit: 0.25")
        with pytest.raises(ConfigurationError, match="policy schema"):
            load_economic_policy(_write(tmp_path, body))

    @pytest.mark.parametrize("currency", ["US", "USDD", "12A"])
    def test_a_malformed_currency_refuses(self, tmp_path: Path, currency: str) -> None:
        body = VALID.replace("currency: USD", f"currency: {currency}")
        with pytest.raises(ConfigurationError, match="policy schema"):
            load_economic_policy(_write(tmp_path, body))


class TestImmutability:
    def test_a_loaded_policy_cannot_be_edited(self) -> None:
        """A policy that can be mutated at runtime is not a policy version."""
        policy = load_economic_policy()
        with pytest.raises(ValidationError):
            policy.policy_version = "hacked"  # type: ignore[misc]

    def test_a_policy_needs_at_least_one_price(self) -> None:
        with pytest.raises(ValidationError):
            EconomicPolicy(
                policy_version="1.0",
                currency="USD",
                prices=(),
                recipes={},
                budgets=Budgets(
                    max_cost_per_clip=Decimal("1"),
                    max_daily_infrastructure_cost=Decimal("1"),
                ),
                thresholds={  # type: ignore[arg-type]
                    "break_even_views_ceiling": 1,
                    "observation_maturity_days": 7,
                    "saturation_min_paid_creators": 1,
                    "saturation_deadline_days": 1,
                    "min_margin_per_unit": "0.01",
                },
                content_digest="x",
            )

    def test_value_objects_are_frozen(self) -> None:
        price = UnitPrice(
            id="p", category=CostCategory.LLM, unit="call", unit_price=Decimal("0.01")
        )
        line = RecipeLine(price_id="p", quantity=Decimal("1"))
        with pytest.raises(ValidationError):
            price.unit_price = Decimal("0")  # type: ignore[misc]
        with pytest.raises(ValidationError):
            line.quantity = Decimal("99")  # type: ignore[misc]
