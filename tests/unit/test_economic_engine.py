"""The EconomicEngine: arithmetic where there is arithmetic, silence elsewhere.

Three properties matter more than any individual rule.

**Nothing is invented.** No forecast, no assumed posting rate, no FX rate, no
expected value without observations. Where a number cannot be derived the answer
is ``None`` plus a factor naming what was missing - never a plausible default,
because a plausible default is indistinguishable from a measurement once it is
in a payload.

**Break-even is not a forecast.** ``break_even_views`` is the point at which a
clip stops losing money. Every rendering of it has to say so, because the one
misreading that would matter is "210 views to break even" read as "this will get
210 views".

**A policy number can be moved; a brief cannot.** Only arithmetic on the brief
reaches ``NOT_WORTHWHILE``, which routes to the terminal ``ABANDONED``. Anything
resting on a ceiling in the policy file goes to a human, who is allowed to move
the ceiling.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from cros.core.domain.enums import (
    ConfidenceLevel,
    ContentType,
    CostCategory,
    SaturationLevel,
    ScoreVerdict,
)
from cros.core.domain.rules_spec import (
    ContentConstraints,
    ModificationPolicy,
    PayoutModel,
    PayoutTerms,
    PayoutTier,
    PublicationRules,
    RulesSpec,
    TierBasis,
)
from cros.core.economics import AccountCapacity, ScoreContext, best_of, score
from cros.core.economics.market import MarketSnapshot
from cros.core.economics.models import CampaignScore, ScoreImpact
from cros.core.policies.economic_loader import (
    Budgets,
    EconomicPolicy,
    RecipeLine,
    Thresholds,
    UnitPrice,
)
from cros.core.ports.usage import Money

pytestmark = pytest.mark.unit

NOW = datetime(2026, 8, 16, 12, 0, tzinfo=UTC)

#: "0.50 per thousand up to 100k, 1.50 after" - the ladder the tier tests use,
#: repeated here so an engine expectation can be checked by hand against it.
_LADDER = (
    PayoutTier(min_views=0, rate=Decimal("0.50")),
    PayoutTier(min_views=100_000, rate=Decimal("1.50")),
)

#: A price table with one round number in it, so that every expectation below
#: can be checked by hand. One TYPE B clip costs 0.10; TYPE E costs 1.00 and is
#: over the per-clip ceiling; TYPE A has no recipe at all.
POLICY = EconomicPolicy(
    policy_version="test",
    currency="USD",
    prices=(
        UnitPrice(id="render", category=CostCategory.COMPUTE, unit="clip", unit_price="0.100000"),
        UnitPrice(id="avatar", category=CostCategory.AVATAR, unit="minute", unit_price="1.000000"),
        UnitPrice(id="free", category=CostCategory.COMPUTE, unit="clip", unit_price="0.000000"),
    ),
    recipes={
        ContentType.CREATIVE_CLIP: (RecipeLine(price_id="render", quantity="1"),),
        ContentType.CAMPAIGN_SPECIFIC: (RecipeLine(price_id="free", quantity="1"),),
        ContentType.AI_UGC: (RecipeLine(price_id="avatar", quantity="1"),),
    },
    budgets=Budgets(max_cost_per_clip="0.50", max_daily_infrastructure_cost="5.00"),
    thresholds=Thresholds(
        break_even_views_ceiling=50_000,
        saturation_min_paid_creators=10,
        saturation_deadline_days=3,
        observation_maturity_days=7,
        min_margin_per_unit="0.25",
    ),
    content_digest="0" * 64,
)

ACCOUNTS = (AccountCapacity(account_id="acc-1", platform="tiktok", max_posts_per_day=3),)

CONTEXT = ScoreContext(now=NOW, eligible_accounts=ACCOUNTS)


def _rules(payout: PayoutTerms | None = None, **publication: object) -> RulesSpec:
    """A brief that is unremarkable apart from what the test changes."""
    fields: dict[str, object] = {"ends_at": (NOW + timedelta(days=10)).isoformat()}
    fields.update(publication)
    return RulesSpec(
        payout=payout or PayoutTerms(model_type=PayoutModel.PER_THOUSAND_VIEWS, rate=Decimal("2")),
        content=ContentConstraints(modification_policy=ModificationPolicy.EDITING_ALLOWED),
        publication=PublicationRules(**fields),  # type: ignore[arg-type]
    )


def _score(rules: RulesSpec | None = None, **context: object) -> CampaignScore:
    fields: dict[str, object] = {"now": NOW, "eligible_accounts": ACCOUNTS}
    fields.update(context)
    ctx = ScoreContext(**fields)  # type: ignore[arg-type]
    return score(rules or _rules(), ContentType.CREATIVE_CLIP, policy=POLICY, context=ctx)


def _codes(result: CampaignScore) -> set[str]:
    return {f.code for f in result.factors}


class TestCostModel:
    def test_cost_comes_from_the_recipe(self) -> None:
        assert _score().cost_per_clip == Money(Decimal("0.10"), "USD")

    def test_a_content_type_with_no_recipe_is_unpriceable_not_free(self) -> None:
        """The failure the whole loader is shaped around, seen from this side."""
        rules = _rules()
        result = score(rules, ContentType.DIRECT_CLIP, policy=POLICY, context=CONTEXT)
        assert result.cost_per_clip is None
        assert "no_recipe_for_content_type" in _codes(result)
        assert result.verdict is ScoreVerdict.UNSCOREABLE

    def test_a_clip_over_the_per_clip_ceiling_goes_to_a_human(self) -> None:
        """Not abandoned: the ceiling is ours to move, so the choice is ours."""
        rules = _rules(
            payout=PayoutTerms(model_type=PayoutModel.FLAT_PER_POST, rate=Decimal("5")),
            # TYPE E republishes nothing, but the brief has to permit it.
        )
        permissive = rules.model_copy(
            update={
                "content": ContentConstraints(allowed_content_types=(ContentType.AI_UGC,)),
            }
        )
        result = score(permissive, ContentType.AI_UGC, policy=POLICY, context=CONTEXT)
        assert "cost_ceiling_exceeded" in _codes(result)
        assert result.verdict is ScoreVerdict.UNSCOREABLE

    def test_the_brief_must_permit_the_type_being_priced(self) -> None:
        rules = _rules().model_copy(
            update={
                "content": ContentConstraints(allowed_content_types=(ContentType.NO_MODIFICATION,))
            }
        )
        result = score(rules, ContentType.CREATIVE_CLIP, policy=POLICY, context=CONTEXT)
        assert "content_type_not_permitted" in _codes(result)


class TestBreakEven:
    def test_views_to_cover_cost(self) -> None:
        """0.10 per clip at 2.00 per thousand views is 50 views."""
        result = _score()
        assert result.break_even_views == 50
        assert result.margin_per_unit is None

    @pytest.mark.parametrize(
        ("cost_rate", "expected"),
        [
            (Decimal("2"), 50),
            (Decimal("3"), 34),  # 33.33 rounds UP: 33 views does not cover it
            (Decimal("0.5"), 200),
        ],
    )
    def test_break_even_always_rounds_up(self, cost_rate: Decimal, expected: int) -> None:
        rules = _rules(
            payout=PayoutTerms(model_type=PayoutModel.PER_THOUSAND_VIEWS, rate=cost_rate)
        )
        assert _score(rules).break_even_views == expected

    def test_a_flat_rate_has_a_margin_and_no_break_even(self) -> None:
        rules = _rules(payout=PayoutTerms(model_type=PayoutModel.FLAT_PER_POST, rate=Decimal("1")))
        result = _score(rules)
        assert result.margin_per_unit == Money(Decimal("0.90"), "USD")
        assert result.break_even_views is None
        assert result.verdict is ScoreVerdict.VIABLE

    def test_a_flat_rate_below_cost_is_a_certain_loss(self) -> None:
        rules = _rules(
            payout=PayoutTerms(model_type=PayoutModel.FLAT_PER_POST, rate=Decimal("0.05"))
        )
        result = _score(rules)
        assert result.verdict is ScoreVerdict.NOT_WORTHWHILE
        assert "rate_below_cost" in _codes(result)

    def test_a_thin_positive_margin_asks_a_human_rather_than_abandoning(self) -> None:
        """The floor is a preference of ours, so it may not be terminal."""
        rules = _rules(
            payout=PayoutTerms(model_type=PayoutModel.FLAT_PER_POST, rate=Decimal("0.30"))
        )
        result = _score(rules)
        assert result.verdict is ScoreVerdict.UNSCOREABLE
        assert "margin_below_floor" in _codes(result)

    def test_per_accepted_submission_discloses_the_unmeasured_acceptance_rate(self) -> None:
        rules = _rules(
            payout=PayoutTerms(model_type=PayoutModel.PER_ACCEPTED_SUBMISSION, rate=Decimal("1"))
        )
        result = _score(rules)
        assert result.margin_per_unit == Money(Decimal("0.90"), "USD")
        assert "acceptance_rate_unknown" in _codes(result)

    def test_a_minimum_payout_is_a_second_view_floor(self) -> None:
        """Nothing is paid below it, so it can bind harder than break-even."""
        rules = _rules(
            payout=PayoutTerms(
                model_type=PayoutModel.PER_THOUSAND_VIEWS,
                rate=Decimal("2"),
                minimum_payout=Decimal("10"),
            )
        )
        result = _score(rules)
        assert result.break_even_views == 50
        assert result.brief_minimum_views == 5000
        assert result.required_views == 5000
        assert result.binding_floor == "brief_minimum"

    def test_the_harder_of_the_two_brief_floors_binds(self) -> None:
        rules = _rules(
            payout=PayoutTerms(
                model_type=PayoutModel.PER_THOUSAND_VIEWS,
                rate=Decimal("2"),
                minimum_payout=Decimal("10"),
                minimum_views=9_000,
            )
        )
        assert _score(rules).brief_minimum_views == 9_000

    def test_a_minimum_payout_on_a_flat_model_is_posts_not_views(self) -> None:
        rules = _rules(
            payout=PayoutTerms(
                model_type=PayoutModel.FLAT_PER_POST,
                rate=Decimal("1"),
                minimum_payout=Decimal("5"),
            )
        )
        result = _score(rules)
        assert result.brief_minimum_views is None
        assert "minimum_payout_threshold" in _codes(result)

    def test_reach_above_the_ceiling_asks_a_human(self) -> None:
        rules = _rules(
            payout=PayoutTerms(model_type=PayoutModel.PER_THOUSAND_VIEWS, rate=Decimal("0.001"))
        )
        result = _score(rules)
        assert result.break_even_views == 100_000
        assert "required_views_above_ceiling" in _codes(result)
        assert result.verdict is ScoreVerdict.UNSCOREABLE

    def test_break_even_is_named_as_a_threshold_not_a_prediction(self) -> None:
        """The one misreading that would matter, closed off in the wording."""
        result = _score()
        assert "not a forecast" in result.explain()
        detail = next(f.detail for f in result.factors if f.code == "break_even_computed")
        assert "not a forecast" in detail


class TestBindingFloor:
    """Two floors can gate a payout, and the operator has to be told which one."""

    def test_break_even_binds_when_it_is_the_harder_number(self) -> None:
        rules = _rules(
            payout=PayoutTerms(
                model_type=PayoutModel.PER_THOUSAND_VIEWS,
                rate=Decimal("2"),
                minimum_views=10,
            )
        )
        result = _score(rules)
        assert result.required_views == 50
        assert result.binding_floor == "break_even"

    def test_a_flat_model_is_gated_only_by_the_brief(self) -> None:
        rules = _rules(
            payout=PayoutTerms(
                model_type=PayoutModel.FLAT_PER_POST,
                rate=Decimal("1"),
                minimum_views=800,
            )
        )
        result = _score(rules)
        assert result.break_even_views is None
        assert result.binding_floor == "brief_minimum"
        assert result.required_views == 800
        assert "set by the brief's own minimum" in result.explain()

    def test_neither_floor_is_known_when_the_payout_is_not(self) -> None:
        result = _score(_rules(payout=PayoutTerms(model_type=PayoutModel.UNKNOWN)))
        assert result.required_views is None
        assert result.binding_floor is None

    def test_a_margin_is_stated_per_unit(self) -> None:
        rules = _rules(payout=PayoutTerms(model_type=PayoutModel.FLAT_PER_POST, rate=Decimal("1")))
        result = _score(rules)
        assert "margin 0.90 USD per unit" in result.explain()
        assert result.is_recommended

    def test_a_parked_score_is_not_recommended(self) -> None:
        assert not _score(_rules(payout=PayoutTerms(model_type=PayoutModel.UNKNOWN))).is_recommended


class TestRefusals:
    def test_an_unquantified_payout_is_refused_rather_than_guessed(self) -> None:
        rules = _rules(payout=PayoutTerms(model_type=PayoutModel.UNKNOWN))
        result = _score(rules)
        assert result.verdict is ScoreVerdict.UNSCOREABLE
        assert "payout_unquantified" in _codes(result)
        assert result.revenue_per_unit is None

    def test_a_ladder_nobody_can_read_is_refused_rather_than_priced(self) -> None:
        """A tiered brief with no rungs and no basis is as unpriceable as a
        brief with no rate - and now refused for that reason rather than for
        being tiered at all."""
        rules = _rules(payout=PayoutTerms(model_type=PayoutModel.TIERED))
        result = _score(rules)
        assert "payout_unquantified" in _codes(result)
        assert result.break_even_views is None

    def test_a_ladder_without_a_basis_is_refused_and_says_which_reading_is_missing(
        self,
    ) -> None:
        """The rungs are there; what is missing is which of the two readings
        the brief means, and the operator must be told that rather than sent
        looking for a rate that is already present."""
        rules = _rules(payout=PayoutTerms(model_type=PayoutModel.TIERED, tiers=_LADDER))
        result = _score(rules)

        assert "payout_unquantified" in _codes(result)
        detail = next(f.detail for f in result.factors if f.code == "payout_unquantified")
        assert "does not say how it is read" in detail

    def test_a_readable_ladder_is_priced_over_the_whole_ladder(self) -> None:
        """The gap this closes. A ladder that states its basis is scored, not
        parked, and the break-even walks every band rather than the first."""
        rules = _rules(
            payout=PayoutTerms(
                model_type=PayoutModel.TIERED,
                tiers=_LADDER,
                tier_basis=TierBasis.MARGINAL,
            )
        )
        result = _score(rules)

        assert "payout_tiered" in _codes(result)
        assert "payout_unquantified" not in _codes(result)
        assert result.break_even_views is not None
        # The entry band's rate, labelled as such - a ladder has no one rate.
        assert result.revenue_per_unit is not None
        assert result.revenue_per_unit.amount == Decimal("0.50")

    def test_a_ladder_that_pays_nothing_at_any_height_is_refused(self) -> None:
        rules = _rules(
            payout=PayoutTerms(
                model_type=PayoutModel.TIERED,
                tiers=(PayoutTier(min_views=0, rate=Decimal("0")),),
                tier_basis=TierBasis.MARGINAL,
            )
        )
        result = _score(rules)

        assert "payout_tiered_never_covers_cost" in _codes(result)
        assert result.break_even_views is None

    def test_a_ladder_whose_first_rung_is_paid_sets_a_qualifying_floor(self) -> None:
        """A ladder starting at 10k is a brief saying the first 10k are unpaid,
        which is a floor by another name and belongs where the other floors
        are reported."""
        rules = _rules(
            payout=PayoutTerms(
                model_type=PayoutModel.TIERED,
                tiers=(PayoutTier(min_views=10_000, rate=Decimal("1")),),
                tier_basis=TierBasis.MARGINAL,
            )
        )
        result = _score(rules)

        assert result.brief_minimum_views == 10_000
        # And the break-even carries it: the first 10k earn nothing, so the
        # cost has to be covered by the views *above* the rung. 0.10 a clip at
        # 1.00 per thousand is 100 paid views, on top of 10k unpaid ones.
        assert result.break_even_views == 10_100
        assert result.required_views == 10_100

    def test_a_foreign_currency_is_refused_rather_than_converted(self) -> None:
        rules = _rules(
            payout=PayoutTerms(
                model_type=PayoutModel.PER_THOUSAND_VIEWS, rate=Decimal("2"), currency="EUR"
            )
        )
        result = _score(rules)
        assert "currency_mismatch" in _codes(result)
        assert result.verdict is ScoreVerdict.UNSCOREABLE

    def test_a_zero_per_view_rate_is_refused_not_abandoned(self) -> None:
        """A rate of zero is likelier a brief we misread than an advertiser who
        pays nothing, and abandonment is permanent."""
        rules = _rules(
            payout=PayoutTerms(model_type=PayoutModel.PER_THOUSAND_VIEWS, rate=Decimal("0"))
        )
        result = _score(rules)
        assert result.verdict is ScoreVerdict.UNSCOREABLE
        assert "payout_rate_zero" in _codes(result)
        assert result.break_even_views is None

    def test_a_cap_that_cannot_pay_for_one_clip_is_terminal(self) -> None:
        """Arithmetic on the brief, so it cannot come out differently later."""
        rules = _rules(
            payout=PayoutTerms(
                model_type=PayoutModel.PER_THOUSAND_VIEWS,
                rate=Decimal("2"),
                per_creator_cap=Decimal("0.05"),
            )
        )
        result = _score(rules)
        assert result.verdict is ScoreVerdict.NOT_WORTHWHILE
        assert "per_creator_cap_below_cost" in _codes(result)

    def test_a_clip_costing_more_than_a_whole_day_of_budget(self) -> None:
        thrifty = POLICY.model_copy(
            update={
                "budgets": Budgets(max_cost_per_clip="2.00", max_daily_infrastructure_cost="0.50")
            }
        )
        rules = _rules().model_copy(
            update={"content": ContentConstraints(allowed_content_types=(ContentType.AI_UGC,))}
        )
        result = score(rules, ContentType.AI_UGC, policy=thrifty, context=CONTEXT)
        assert "clip_exceeds_daily_budget" in _codes(result)

    def test_a_rejection_outranks_a_refusal(self) -> None:
        """A passed deadline is not made doable by a human looking at it."""
        rules = _rules(
            payout=PayoutTerms(model_type=PayoutModel.TIERED),
            ends_at=(NOW - timedelta(days=1)).isoformat(),
        )
        result = _score(rules)
        assert {"payout_unquantified", "deadline_passed"} <= _codes(result)
        assert result.verdict is ScoreVerdict.NOT_WORTHWHILE


class TestDeadlines:
    def test_a_deadline_already_past_is_terminal(self) -> None:
        rules = _rules(submission_deadline=(NOW - timedelta(hours=1)).isoformat())
        result = _score(rules)
        assert result.verdict is ScoreVerdict.NOT_WORTHWHILE
        assert "deadline_passed" in _codes(result)

    def test_six_hours_left_still_allows_a_post_today(self) -> None:
        """Rounding down would report no time left while there is."""
        rules = _rules(ends_at=(NOW + timedelta(hours=6)).isoformat())
        assert _score(rules).capacity_posts == 3

    def test_the_earlier_of_two_dates_binds(self) -> None:
        rules = _rules(
            ends_at=(NOW + timedelta(days=10)).isoformat(),
            submission_deadline=(NOW + timedelta(days=2)).isoformat(),
        )
        assert _score(rules).capacity_posts == 6

    @pytest.mark.parametrize("raw", ["next friday", "2026-08-20T12:00:00"])
    def test_an_unreadable_or_naive_date_is_unknown_not_guessed(self, raw: str) -> None:
        """A datetime without an offset is an ambiguity, not a deadline."""
        rules = _rules(ends_at=raw)
        result = _score(rules)
        assert "deadline_unparseable" in _codes(result)
        assert result.capacity_posts is None

    def test_no_deadline_at_all_leaves_capacity_unknown(self) -> None:
        rules = _rules(ends_at=None)
        result = _score(rules)
        assert "campaign_horizon_unstated" in _codes(result)
        assert result.capacity_posts is None


class TestSaturation:
    def test_no_pool_total_is_unknown_never_low(self) -> None:
        """LOW would read as "we checked and it is fine"."""
        result = _score()
        assert result.saturation is SaturationLevel.UNKNOWN
        assert "pool_total_unstated" in _codes(result)
        assert result.verdict is ScoreVerdict.VIABLE

    def test_a_pool_with_no_cap_stays_unknown(self) -> None:
        rules = _rules(
            payout=PayoutTerms(
                model_type=PayoutModel.PER_THOUSAND_VIEWS,
                rate=Decimal("2"),
                pool_total=Decimal("1000"),
            )
        )
        result = _score(rules)
        assert result.saturation is SaturationLevel.UNKNOWN
        assert "per_creator_cap_absent" in _codes(result)

    def test_a_pool_that_pays_few_creators_is_high(self) -> None:
        rules = _rules(
            payout=PayoutTerms(
                model_type=PayoutModel.PER_THOUSAND_VIEWS,
                rate=Decimal("2"),
                pool_total=Decimal("500"),
                per_creator_cap=Decimal("100"),
            )
        )
        result = _score(rules)
        assert result.saturation is SaturationLevel.HIGH
        assert result.verdict is ScoreVerdict.UNSCOREABLE

    def test_a_deep_pool_is_low(self) -> None:
        rules = _rules(
            payout=PayoutTerms(
                model_type=PayoutModel.PER_THOUSAND_VIEWS,
                rate=Decimal("2"),
                pool_total=Decimal("10000"),
                per_creator_cap=Decimal("100"),
            )
        )
        result = _score(rules)
        assert result.saturation is SaturationLevel.LOW
        assert result.verdict is ScoreVerdict.VIABLE

    def test_arriving_late_to_a_shared_pool_raises_saturation(self) -> None:
        rules = _rules(
            payout=PayoutTerms(
                model_type=PayoutModel.PER_THOUSAND_VIEWS,
                rate=Decimal("2"),
                pool_total=Decimal("10000"),
                per_creator_cap=Decimal("100"),
            ),
            ends_at=(NOW + timedelta(days=2)).isoformat(),
        )
        result = _score(rules)
        assert result.saturation is SaturationLevel.MEDIUM
        assert "late_entry_to_shared_pool" in _codes(result)

    def test_saturation_never_blocks_on_unknown(self) -> None:
        assert not SaturationLevel.UNKNOWN.blocks_automatic_recommendation
        assert SaturationLevel.HIGH.blocks_automatic_recommendation


class TestCapacity:
    def test_accounts_times_rate_times_days(self) -> None:
        assert _score().capacity_posts == 30  # 1 account x 3 per day x 10 days

    def test_the_brief_can_cap_the_daily_rate_below_the_account(self) -> None:
        rules = _rules(max_posts_per_day=1)
        assert _score(rules).capacity_posts == 10

    def test_an_unstated_posting_rate_is_unknown_not_unlimited(self) -> None:
        anonymous = (AccountCapacity(account_id="acc-1", platform="tiktok"),)
        result = _score(eligible_accounts=anonymous)
        assert result.capacity_posts is None
        assert "posting_rate_unstated" in _codes(result)

    def test_a_per_account_total_is_an_honest_bound_without_a_rate(self) -> None:
        anonymous = (AccountCapacity(account_id="acc-1", platform="tiktok"),)
        rules = _rules(max_posts_per_account=4)
        result = score(
            rules,
            ContentType.CREATIVE_CLIP,
            policy=POLICY,
            context=ScoreContext(now=NOW, eligible_accounts=anonymous),
        )
        assert result.capacity_posts == 4

    def test_the_per_account_total_caps_the_daily_arithmetic(self) -> None:
        rules = _rules(max_posts_per_account=5)
        assert _score(rules).capacity_posts == 5

    def test_the_daily_budget_bounds_capacity(self) -> None:
        result = _score(remaining_daily_budget=Money(Decimal("0.55"), "USD"))
        assert result.capacity_posts == 5  # 0.55 / 0.10

    def test_an_exhausted_budget_bounds_capacity_without_abandoning(self) -> None:
        """The budget resets tomorrow; ABANDONED does not."""
        result = _score(remaining_daily_budget=Money(Decimal("0.01"), "USD"))
        assert result.capacity_posts == 0
        assert result.verdict is ScoreVerdict.VIABLE
        assert "daily_budget_exhausted" in _codes(result)

    def test_a_free_content_type_is_not_bounded_by_budget(self) -> None:
        rules = _rules().model_copy(
            update={
                "content": ContentConstraints(
                    allowed_content_types=(ContentType.CAMPAIGN_SPECIFIC,)
                )
            }
        )
        result = score(
            rules,
            ContentType.CAMPAIGN_SPECIFIC,
            policy=POLICY,
            context=ScoreContext(
                now=NOW,
                eligible_accounts=ACCOUNTS,
                remaining_daily_budget=Money(Decimal("0.00"), "USD"),
            ),
        )
        assert result.cost_per_clip == Money(Decimal("0"), "USD")
        assert result.capacity_posts == 30

    def test_a_budget_in_another_currency_is_not_summed_across_units(self) -> None:
        result = _score(remaining_daily_budget=Money(Decimal("100"), "EUR"))
        assert "budget_currency_mismatch" in _codes(result)
        assert result.capacity_posts == 30

    def test_no_eligible_accounts_asks_a_human(self) -> None:
        """Reaching SCORING means eligibility passed, so this is a discrepancy."""
        result = _score(eligible_accounts=())
        assert result.capacity_posts == 0
        assert result.verdict is ScoreVerdict.UNSCOREABLE
        assert "no_eligible_accounts" in _codes(result)


class TestConfidence:
    def test_no_observations_means_no_expected_value(self) -> None:
        result = _score()
        assert result.expected_value is None
        assert result.confidence is ConfidenceLevel.NO_DATA
        assert result.observation_count == 0
        assert result.payload()["expected_value"] == "UNKNOWN"
        assert "expected_value_unmeasured" in _codes(result)

    def test_observations_without_a_median_still_yield_nothing(self) -> None:
        assert _score(observation_count=7).expected_value is None

    def test_expected_value_appears_once_views_are_observed(self) -> None:
        """Untested arithmetic is what M7 must not land against."""
        result = _score(observation_count=7, median_views_per_post=1000)
        # 1000 views at 2.00/thousand = 2.00, less 0.10 of cost.
        assert result.expected_value == Money(Decimal("1.90"), "USD")
        assert result.confidence is ConfidenceLevel.MEDIUM

    def test_a_flat_rate_expected_value_is_the_margin(self) -> None:
        rules = _rules(payout=PayoutTerms(model_type=PayoutModel.FLAT_PER_POST, rate=Decimal("1")))
        result = _score(rules, observation_count=30, median_views_per_post=100)
        assert result.expected_value == Money(Decimal("0.90"), "USD")
        assert result.confidence is ConfidenceLevel.HIGH

    def test_views_below_the_brief_floor_earn_nothing(self) -> None:
        rules = _rules(
            payout=PayoutTerms(
                model_type=PayoutModel.PER_THOUSAND_VIEWS,
                rate=Decimal("2"),
                minimum_views=5_000,
            )
        )
        result = _score(rules, observation_count=7, median_views_per_post=1_000)
        assert result.expected_value == Money(Decimal("-0.10"), "USD")

    def test_an_acceptance_rate_cannot_be_replaced_by_a_view_count(self) -> None:
        rules = _rules(
            payout=PayoutTerms(model_type=PayoutModel.PER_ACCEPTED_SUBMISSION, rate=Decimal("1"))
        )
        result = _score(rules, observation_count=30, median_views_per_post=10_000)
        assert result.expected_value is None

    def test_an_unpriceable_type_has_no_expected_value_either(self) -> None:
        result = score(
            _rules(),
            ContentType.DIRECT_CLIP,
            policy=POLICY,
            context=ScoreContext(
                now=NOW,
                eligible_accounts=ACCOUNTS,
                observation_count=7,
                median_views_per_post=1_000,
            ),
        )
        assert result.expected_value is None


class TestBestOf:
    def test_the_winning_type_is_part_of_the_answer(self) -> None:
        rules = _rules().model_copy(
            update={
                "content": ContentConstraints(
                    allowed_content_types=(ContentType.CREATIVE_CLIP, ContentType.AI_UGC)
                )
            }
        )
        result = best_of(
            rules,
            (ContentType.CREATIVE_CLIP, ContentType.AI_UGC),
            policy=POLICY,
            context=CONTEXT,
        )
        assert result.content_type is ContentType.CREATIVE_CLIP
        assert result.verdict is ScoreVerdict.VIABLE

    def test_the_runners_up_stay_auditable(self) -> None:
        rules = _rules().model_copy(
            update={
                "content": ContentConstraints(
                    allowed_content_types=(ContentType.CREATIVE_CLIP, ContentType.AI_UGC)
                )
            }
        )
        result = best_of(
            rules,
            (ContentType.CREATIVE_CLIP, ContentType.AI_UGC),
            policy=POLICY,
            context=CONTEXT,
        )
        alternatives = [f for f in result.factors if f.code == "alternative_content_type"]
        assert len(alternatives) == 1
        assert ContentType.AI_UGC.value in alternatives[0].label

    def test_a_single_permitted_type_needs_no_comparison(self) -> None:
        result = best_of(_rules(), (ContentType.CREATIVE_CLIP,), policy=POLICY, context=CONTEXT)
        assert not [f for f in result.factors if f.code == "alternative_content_type"]

    def test_no_permitted_type_is_a_refusal_not_a_price(self) -> None:
        rules = _rules().model_copy(
            update={
                "content": ContentConstraints(
                    modification_policy=ModificationPolicy.NO_MODIFICATION
                )
            }
        )
        result = best_of(rules, (ContentType.CREATIVE_CLIP,), policy=POLICY, context=CONTEXT)
        assert "content_type_not_permitted" in _codes(result)
        assert result.verdict is ScoreVerdict.UNSCOREABLE

    def test_scoring_nothing_is_a_programming_error(self) -> None:
        with pytest.raises(ValueError, match="at least one content type"):
            best_of(_rules(), (), policy=POLICY, context=CONTEXT)


class TestDeterminism:
    def test_the_same_inputs_produce_the_same_score(self) -> None:
        assert _score() == _score()

    def test_the_engine_reads_no_clock_of_its_own(self) -> None:
        """Scoring an hour later must differ only where time actually matters."""
        moment = NOW + timedelta(hours=1)
        later = ScoreContext(now=moment, eligible_accounts=ACCOUNTS)
        result = score(_rules(), ContentType.CREATIVE_CLIP, policy=POLICY, context=later)
        assert result.scored_at == moment

    def test_a_naive_scoring_time_is_refused(self) -> None:
        from cros.core.errors import CrosError

        with pytest.raises(CrosError, match="Naive datetime"):
            ScoreContext(now=datetime(2026, 8, 16, 12, 0))

    def test_the_score_is_frozen(self) -> None:
        result = _score()
        with pytest.raises(AttributeError):
            result.cost_per_clip = None  # type: ignore[misc]


class TestNoFabricatedNumbers:
    def test_the_payload_contains_no_floats(self) -> None:
        """A float is a number that cannot be reproduced from the inputs."""
        payload = _score(observation_count=7, median_views_per_post=1_000).payload()
        _assert_no_floats(payload)

    def test_the_payload_survives_json(self) -> None:
        payload = _score().payload()
        assert json.loads(json.dumps(payload))["verdict"] == "VIABLE"

    def test_the_policy_version_travels_with_the_score(self) -> None:
        """A score is only explainable against the price table it was taken under."""
        assert _score().policy_version == POLICY.version_tag
        assert _score().payload()["policy_version"] == POLICY.version_tag

    def test_every_factor_explains_itself(self) -> None:
        for factor in _score().factors:
            assert factor.label
            assert factor.detail
            assert factor.impact in set(ScoreImpact)

    def test_the_explanation_names_the_deciding_factors(self) -> None:
        rules = _rules(payout=PayoutTerms(model_type=PayoutModel.UNKNOWN))
        result = _score(rules)
        assert "does not quantify" in result.explain()
        assert result.deciding_factors

    def test_a_viable_score_explains_what_it_needs(self) -> None:
        line = _score().explain()
        assert "VIABLE" in line
        assert "50 views" in line
        assert "30 clips" in line

    def test_an_unpriceable_score_says_so_rather_than_showing_zero(self) -> None:
        result = score(_rules(), ContentType.DIRECT_CLIP, policy=POLICY, context=CONTEXT)
        assert "unpriceable" in result.explain()
        assert result.payload()["cost_per_clip"] is None


def _assert_no_floats(value: object, path: str = "payload") -> None:
    if isinstance(value, float):
        raise AssertionError(f"{path} is a float: {value!r}")
    if isinstance(value, dict):
        for key, item in value.items():
            _assert_no_floats(item, f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _assert_no_floats(item, f"{path}[{index}]")


class TestWhatTheFieldIsAchieving:
    """The campaign's own page, read against the floor this clip has to clear.

    ``_views_ceiling`` refuses a campaign whose floor is above a policy ceiling
    with the sentence "CROS has no basis to say whether that reach is
    plausible; the operator does". When somebody has read the listing page,
    there is now a basis, and this is it.
    """

    def test_boxer_ai_is_refused_on_the_numbers_its_own_page_showed(self) -> None:
        """$1 per thousand, nothing paid below 30,000 views, and the best
        clipper on the whole campaign at 205. The operator worked this out by
        hand; the engine now reaches the same answer."""
        rules = _rules(
            payout=PayoutTerms(
                model_type=PayoutModel.PER_THOUSAND_VIEWS,
                rate=Decimal("1"),
                minimum_views=30_000,
            )
        )
        result = _score(rules, market=MarketSnapshot(top_submission_views=205, submissions=4))

        assert "market_reachability" in _codes(result)
        assert result.verdict is ScoreVerdict.UNSCOREABLE

    def test_a_refused_campaign_goes_to_a_human_and_not_to_the_terminal_state(self) -> None:
        """The share below which a floor counts as out of reach is a constant
        somebody may argue with, and the page can say something different next
        week. Neither is grounds for ABANDONED."""
        rules = _rules(
            payout=PayoutTerms(
                model_type=PayoutModel.PER_THOUSAND_VIEWS,
                rate=Decimal("1"),
                minimum_views=30_000,
            )
        )
        result = _score(rules, market=MarketSnapshot(top_submission_views=205))

        assert result.verdict is not ScoreVerdict.NOT_WORTHWHILE
        factor = next(f for f in result.factors if f.code == "market_reachability")
        assert factor.impact is ScoreImpact.REFUSAL

    def test_the_floor_compared_is_break_even_and_not_only_the_briefs(self) -> None:
        """The judgement the CLI alone could not make. This brief pays from 100
        views, so the field's best of 300 clears what the brief asks - but the
        clip costs 2,000 views to cover at this rate, and nobody is near that.
        """
        rules = _rules(
            payout=PayoutTerms(
                model_type=PayoutModel.PER_THOUSAND_VIEWS,
                rate=Decimal("0.05"),
                minimum_views=100,
            )
        )
        result = _score(rules, market=MarketSnapshot(top_submission_views=300))

        assert result.break_even_views == 2_000
        assert result.verdict is ScoreVerdict.UNSCOREABLE
        factor = next(f for f in result.factors if f.code == "market_reachability")
        assert "2,000" in factor.detail

    def test_a_floor_the_field_is_clearing_is_reported_and_changes_nothing(self) -> None:
        """AiXFunded: best submission at 10,847 against a 50-view break-even.
        Worth saying, not worth acting on."""
        result = _score(market=MarketSnapshot(top_submission_views=10_847))

        factor = next(f for f in result.factors if f.code == "market_reachability")
        assert factor.impact is ScoreImpact.DISCLOSURE
        assert result.verdict is ScoreVerdict.VIABLE

    def test_a_campaign_nobody_has_read_scores_exactly_as_it_did_before(self) -> None:
        """No reading means no factor at all - not a factor saying the field is
        achieving nothing. Every campaign in the database is in this state."""
        assert "market_reachability" not in _codes(_score())

    def test_a_page_that_showed_no_usable_numbers_adds_nothing_either(self) -> None:
        assert "market_reachability" not in _codes(_score(market=MarketSnapshot()))

    def test_a_reading_with_nothing_to_compare_it_against_stays_silent(self) -> None:
        """A page can show what the field is doing while the brief and the
        price table between them give no floor to hold it to."""
        rules = _rules(payout=PayoutTerms(model_type=PayoutModel.FLAT_PER_POST, rate=Decimal("5")))
        result = _score(rules, market=MarketSnapshot(top_submission_views=205))

        assert result.break_even_views is None
        assert "market_reachability" not in _codes(result)

    def test_the_approval_rate_is_disclosed_and_never_priced_into_the_brief(self) -> None:
        """A 14% approval rate makes a $2 campaign worth $0.28 a thousand, and
        the operator should read that. It does not become the rate: the payout
        arithmetic stays arithmetic on the brief, so a number typed off a web
        page can never drive a campaign to the terminal state."""
        result = _score(
            market=MarketSnapshot(approval_rate=Decimal("0.14"), top_submission_views=10_000)
        )

        factor = next(f for f in result.factors if f.code == "market_reachability")
        assert "0.2800" in factor.detail
        assert result.revenue_per_unit == Money(Decimal("2"), "USD")
        assert result.break_even_views == 50

    def test_a_floor_only_the_page_states_still_gets_compared(self) -> None:
        """The gap real campaigns exposed. Boxer AI's brief never mentioned its
        30,000-view floor - the operator read it off the listing - so before
        the page could carry it, the one campaign this exists to refuse was the
        one campaign it stayed silent on.
        """
        rules = _rules(
            payout=PayoutTerms(model_type=PayoutModel.PER_THOUSAND_VIEWS, rate=Decimal("1"))
        )
        result = _score(
            rules, market=MarketSnapshot(top_submission_views=205, minimum_views=30_000)
        )

        assert result.brief_minimum_views is None
        assert result.verdict is ScoreVerdict.UNSCOREABLE
        factor = next(f for f in result.factors if f.code == "market_reachability")
        assert "30,000" in factor.detail

    def test_the_hardest_floor_wins_whichever_of_the_three_states_it(self) -> None:
        """Break-even, the brief and the page can each name one, and a clip has
        to clear all three. Here the page's is the binding one."""
        rules = _rules(
            payout=PayoutTerms(
                model_type=PayoutModel.PER_THOUSAND_VIEWS,
                rate=Decimal("1"),
                minimum_views=500,
            )
        )
        result = _score(
            rules, market=MarketSnapshot(top_submission_views=900, minimum_views=20_000)
        )

        assert result.break_even_views == 100
        assert result.brief_minimum_views == 500
        factor = next(f for f in result.factors if f.code == "market_reachability")
        assert "20,000" in factor.detail
        assert result.verdict is ScoreVerdict.UNSCOREABLE
