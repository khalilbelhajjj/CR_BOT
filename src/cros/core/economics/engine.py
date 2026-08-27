"""The EconomicEngine (SPEC 18, SPEC 46).

Deterministic and pure, like the RiskGate: given a parsed brief, a price table
and the execution context, it answers three questions and refuses to answer a
fourth.

    What does one clip cost?      Arithmetic on the price table.
    What does one clip earn?      Arithmetic on the brief's rate.
    How many can I actually make? Arithmetic on caps, deadlines and budget.
    Will it be worth it?          Unanswerable. CROS has no view history.

The fourth is the one an expected-value engine would normally answer, and the
reason this one does not is that answering it needs a views-per-post forecast
built from posts that do not exist yet (``metrics``, ``posts`` and ``payouts``
stay empty until M6/M7). So the engine computes **break-even** - the view count
at which a clip stops losing money - and reports expected value as UNKNOWN with
``NO_DATA`` confidence until real observations exist. The EV path is built and
tested anyway, because M7 must not land against untested arithmetic.

Two rules run through everything below.

**Absence is never a number.** A missing recipe is not a free clip, an unstated
posting cap is not unlimited posting, and an unstated reward pool is not a
comfortable one. Each yields ``None`` and a factor saying so.

**A policy number can be moved; a brief cannot.** Anything concluded from a
ceiling in ``economic_policy.yaml`` is a ``REFUSAL`` and goes to a human, who
may raise the ceiling. Only arithmetic on the brief itself reaches the terminal
``NOT_WORTHWHILE``. That is what keeps ``ABANDONED`` from becoming a place where
campaigns go to die of a configuration choice.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import Decimal

from cros.core.clock import ensure_utc
from cros.core.domain.enums import (
    ConfidenceLevel,
    ContentType,
    SaturationLevel,
    ScoreVerdict,
)
from cros.core.domain.rules_spec import PayoutModel, PayoutTerms, RulesSpec
from cros.core.economics.market import MarketSnapshot, Reachability, assess
from cros.core.economics.models import (
    CampaignScore,
    ScoreFactor,
    ScoreImpact,
)
from cros.core.economics.ranking import rank_key
from cros.core.economics.tiers import break_even_views as tier_break_even
from cros.core.economics.tiers import describe as tiers_describe
from cros.core.economics.tiers import effective_rate as tier_effective_rate
from cros.core.policies.economic_loader import EconomicPolicy
from cros.core.ports.usage import Money

#: A payout unit denominated in views. Only these can have a break-even view
#: count; everything else is paid per post and has a margin instead.
_VIEW_DENOMINATED = frozenset({PayoutModel.PER_THOUSAND_VIEWS})

_VIEWS_PER_UNIT = Decimal("1000")


@dataclass(frozen=True, slots=True)
class AccountCapacity:
    """One account's contribution to how much work is possible.

    Deliberately not ``AccountKPI``: that lives in ``cros.campaign`` and
    ``cros.core`` may not import it (an architecture test enforces the
    direction). The engine takes account facts as an already-computed input, in
    the same way ``RiskContext`` takes an observation count rather than going
    and counting.
    """

    account_id: str
    platform: str
    #: The account's own daily posting limit. ``None`` means we have not set
    #: one, not that the account may post without limit.
    max_posts_per_day: int | None = None


@dataclass(frozen=True, slots=True)
class ScoreContext:
    """Execution facts the brief itself cannot supply."""

    #: Scoring time. Aware UTC - the engine reads no clock of its own, so that
    #: the same inputs always produce the same score.
    now: datetime
    #: Accounts that passed the eligibility check for this campaign.
    eligible_accounts: tuple[AccountCapacity, ...] = ()
    #: Past posts under comparable conditions. Drives confidence, and gates
    #: whether an expected value may be computed at all.
    observation_count: int = 0
    #: Median views per post over those observations. ``None`` until M6/M7
    #: produce any, which is why every score today reports EV as UNKNOWN.
    median_views_per_post: int | None = None
    #: Today's infrastructure budget minus what has already been spent. Bounds
    #: capacity; never changes the verdict, because the budget resets tomorrow
    #: and ``ABANDONED`` does not.
    remaining_daily_budget: Money | None = None
    #: The latest reading of the campaign's own listing page, when somebody has
    #: taken one. ``None`` means nobody has looked - not that the field is
    #: achieving nothing.
    market: MarketSnapshot | None = None

    def __post_init__(self) -> None:
        # Refused here rather than at the first comparison, where it would
        # surface as a TypeError deep inside deadline arithmetic.
        object.__setattr__(self, "now", ensure_utc(self.now))


@dataclass(slots=True)
class _Working:
    """Scratch state for one scoring pass. Never leaves this module."""

    factors: list[ScoreFactor] = field(default_factory=list)

    def add(self, code: str, label: str, impact: ScoreImpact, detail: str) -> None:
        self.factors.append(ScoreFactor(code=code, label=label, impact=impact, detail=detail))


def score(
    rules: RulesSpec,
    content_type: ContentType,
    *,
    policy: EconomicPolicy,
    context: ScoreContext,
) -> CampaignScore:
    """Score one campaign as one content type. Pure: same inputs, same score.

    ``policy`` is passed in rather than loaded here on purpose - reading a file
    is I/O, and an engine that does I/O cannot be called twice in a test and
    trusted to answer the same thing.
    """
    work = _Working()
    currency = policy.currency
    payout = rules.payout

    if not rules.permits_content_type(content_type):
        work.add(
            "content_type_not_permitted",
            f"The brief does not permit {content_type.value}",
            ScoreImpact.REFUSAL,
            "Unstated permission is refused permission; scoring it would price work "
            "the campaign would not accept.",
        )

    cost = _cost_per_clip(policy, content_type, work)
    _cost_ceilings(policy, cost, work)

    horizon = _days_remaining(rules, context.now, work)
    revenue, margin, break_even, brief_minimum = _payout_arithmetic(
        payout, cost, policy, currency, work
    )
    _margin_verdict(payout, margin, policy, work)
    _views_ceiling(policy, break_even, brief_minimum, work)
    _market_reachability(context.market, payout, break_even, brief_minimum, work)
    saturation = _saturation(payout, policy, horizon, cost, work)
    capacity = _capacity(rules, context, cost, horizon, work)
    expected = _expected_value(payout, context, cost, brief_minimum, currency, work)

    return CampaignScore(
        verdict=_verdict(work.factors),
        content_type=content_type,
        payout_model=payout.model_type,
        currency=currency,
        cost_per_clip=cost,
        revenue_per_unit=revenue,
        margin_per_unit=margin,
        break_even_views=break_even,
        brief_minimum_views=brief_minimum,
        capacity_posts=capacity,
        saturation=saturation,
        confidence=ConfidenceLevel.from_sample_size(context.observation_count),
        observation_count=context.observation_count,
        expected_value=expected,
        factors=tuple(work.factors),
        policy_version=policy.version_tag,
        scored_at=context.now,
    )


def best_of(
    rules: RulesSpec,
    content_types: tuple[ContentType, ...],
    *,
    policy: EconomicPolicy,
    context: ScoreContext,
) -> CampaignScore:
    """Score every permitted type and return the strongest.

    "Worth doing as TYPE B, not as TYPE E" is the actionable form of the answer,
    so the choice of production type is part of the result rather than something
    the caller has to guess before asking. The runners-up are not discarded
    silently: each appears as a factor on the winner, so the comparison stays
    auditable after the fact.
    """
    if not content_types:
        raise ValueError("best_of needs at least one content type to score")

    permitted = tuple(t for t in content_types if rules.permits_content_type(t))
    if not permitted:
        # Scoring the first one anyway would produce a real cost figure for work
        # that may not be done at all. The refusal is the honest answer.
        return score(rules, content_types[0], policy=policy, context=context)

    scores = [score(rules, t, policy=policy, context=context) for t in permitted]
    scores.sort(key=rank_key)
    winner, *rest = scores
    if not rest:
        return winner

    return _with_alternatives(winner, tuple(rest))


def _with_alternatives(winner: CampaignScore, rest: tuple[CampaignScore, ...]) -> CampaignScore:
    alternatives = tuple(
        ScoreFactor(
            code="alternative_content_type",
            label=f"Also scored as {other.content_type.value}: {other.verdict.value}",
            impact=ScoreImpact.DISCLOSURE,
            detail=other.explain(),
        )
        for other in rest
    )
    return replace(winner, factors=winner.factors + alternatives)


# --- cost -------------------------------------------------------------------


def _cost_per_clip(
    policy: EconomicPolicy, content_type: ContentType, work: _Working
) -> Money | None:
    amount = policy.cost_per_clip(content_type)
    if amount is None:
        work.add(
            "no_recipe_for_content_type",
            f"The price table has no recipe for {content_type.value}",
            ScoreImpact.REFUSAL,
            "An unpriced production type is one CROS cannot cost, not one that costs "
            "nothing. Add a recipe to economic_policy.yaml and re-score.",
        )
        return None
    return Money(amount, policy.currency)


def _cost_ceilings(policy: EconomicPolicy, cost: Money | None, work: _Working) -> None:
    if cost is None:
        return

    ceiling = Money(policy.budgets.max_cost_per_clip, policy.currency)
    if ceiling < cost:
        work.add(
            "cost_ceiling_exceeded",
            "One clip costs more than the per-clip ceiling allows",
            ScoreImpact.REFUSAL,
            f"{cost.display()} against a ceiling of {ceiling.display()}. Either the "
            "ceiling is too low for this kind of production or the recipe is too "
            "expensive; both are the operator's call.",
        )

    daily = Money(policy.budgets.max_daily_infrastructure_cost, policy.currency)
    if daily < cost:
        work.add(
            "clip_exceeds_daily_budget",
            "One clip costs more than a whole day's budget",
            ScoreImpact.REFUSAL,
            f"{cost.display()} against a daily budget of {daily.display()}, so not one "
            "clip could be produced on any day at the current budget.",
        )


# --- time -------------------------------------------------------------------


def _parse_instant(raw: str) -> datetime | None:
    """Parse an ISO-8601 string, treating a naive result as unreadable.

    ``ends_at`` and ``submission_deadline`` are strings by design: a
    half-understood date must not become a silently wrong deadline. A value
    without an offset is exactly that ambiguity, so it is refused rather than
    assumed to be UTC.
    """
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed


def _days_remaining(rules: RulesSpec, now: datetime, work: _Working) -> int | None:
    """Whole days left to post, rounding up. ``None`` when the brief says none.

    Rounds up because a deadline six hours away still allows a post today, and
    rounding down would report a campaign as having no time left while it does.
    """
    parsed: list[tuple[datetime, str]] = []
    for label, raw in (
        ("submission_deadline", rules.publication.submission_deadline),
        ("ends_at", rules.publication.ends_at),
    ):
        if raw is None:
            continue
        instant = _parse_instant(raw)
        if instant is None:
            work.add(
                "deadline_unparseable",
                f"The brief's {label} could not be read as a date",
                ScoreImpact.DISCLOSURE,
                f"{raw!r} is not an ISO-8601 instant with an offset. Treated as unknown "
                "rather than guessed; capacity is reported without a horizon.",
            )
            continue
        parsed.append((instant, label))

    if not parsed:
        work.add(
            "campaign_horizon_unstated",
            "The brief states no deadline",
            ScoreImpact.DISCLOSURE,
            "With no end date there is no number of days to multiply a posting rate by, "
            "so total capacity is bounded only by any per-account cap.",
        )
        return None

    deadline, label = min(parsed)
    if deadline <= now:
        work.add(
            "deadline_passed",
            f"The brief's {label} has already passed",
            ScoreImpact.REJECTION,
            f"{deadline.isoformat()} is in the past as of {now.isoformat()}. No work done "
            "from here could be submitted, which is a certainty rather than a judgement.",
        )
        return 0

    seconds = (deadline - now).total_seconds()
    return max(1, math.ceil(seconds / 86400))


# --- payout -----------------------------------------------------------------


def _payout_arithmetic(
    payout: PayoutTerms,
    cost: Money | None,
    policy: EconomicPolicy,
    currency: str,
    work: _Working,
) -> tuple[Money | None, Money | None, int | None, int | None]:
    """Revenue per unit, margin per unit, break-even views, and the brief's floor."""
    if not payout.is_quantified:
        work.add(
            "payout_unquantified",
            "The brief does not quantify what it pays",
            ScoreImpact.REFUSAL,
            _unquantified_detail(payout),
        )
        return None, None, None, None

    if payout.currency.upper() != currency:
        work.add(
            "currency_mismatch",
            "The brief pays in a currency the price table does not use",
            ScoreImpact.REFUSAL,
            f"The brief pays in {payout.currency.upper()} and costs are priced in "
            f"{currency}. An FX rate is a number CROS does not have, and inventing one "
            "would put an invented number under every figure here.",
        )
        return None, None, None, None

    if payout.model_type is PayoutModel.TIERED:
        return _tiered(payout, cost, currency, work)

    rate = payout.rate
    # ``rate is None`` is already part of ``is_quantified`` for every model that
    # reaches here; naming it keeps the narrowing explicit instead of leaning on
    # an assert, which disappears under ``python -O`` exactly when the guarantee
    # would matter.
    if rate is None:  # pragma: no cover - is_quantified has already refused
        return None, None, None, None

    revenue = Money(rate, currency)

    if payout.model_type in _VIEW_DENOMINATED:
        return _view_denominated(payout, revenue, cost, work)
    return _post_denominated(payout, revenue, cost, work)


def _unquantified_detail(payout: PayoutTerms) -> str:
    """Why this particular brief could not be priced.

    A tiered brief fails this check for a different reason than a flat one, and
    telling the operator "no rate" about a brief that states four of them would
    send them looking for something that is already there. What is missing is
    the ladder, or the reading of it.
    """
    if payout.model_type is not PayoutModel.TIERED:
        return (
            "No rate, or no payout model. Substituting a plausible rate would make the "
            "whole score fiction, so the campaign goes to a human instead."
        )
    if not payout.tiers:
        return (
            "The brief pays on a ladder and none of its bands were parsed. The rungs are "
            "the rate here, so there is nothing to price against."
        )
    return (
        "The brief pays on a ladder but does not say how it is read: whether views in "
        "each band earn that band's rate, or whether the band reached sets the rate for "
        "every view. On the same ladder those differ by most of the answer, so a human "
        "reads the brief rather than CROS picking one."
    )


def _tiered(
    payout: PayoutTerms, cost: Money | None, currency: str, work: _Working
) -> tuple[Money | None, Money | None, int | None, int | None]:
    """Price a ladder (SPEC 18).

    ``revenue_per_unit`` is the *entry* band's rate rather than a blend, and it
    is labelled as such. A ladder has no single rate per thousand views, and the
    blended figure changes with every view added - putting it in the field that
    every other model fills with a fixed rate would produce a number that looks
    comparable across campaigns and is not.

    Margin stays ``None``, as it does for every view-denominated payout: what a
    clip earns depends on views nobody has forecast, and break-even is the
    honest form of the answer.
    """
    tiers = payout.tiers
    basis = payout.tier_basis
    entry = Money(tiers[0].rate, currency)

    work.add(
        "payout_tiered",
        # The ladder is in the *label*, not only the detail: the label is what a
        # card has room for, and "pays on a ladder" without the rungs tells an
        # operator that the number beside it is wrong without telling them what
        # is right.
        f"Paid on a ladder - {tiers_describe(tiers, basis)}",
        ScoreImpact.DISCLOSURE,
        f"{tiers_describe(tiers, basis)}. The rate below is the entry band's; what a "
        "clip actually earns per thousand views depends on how far up the ladder it "
        "gets, which is why break-even is computed over the whole ladder rather than "
        "from that one figure.",
    )

    floor = _brief_view_floor(payout, entry, work)

    if cost is None:
        return entry, None, None, floor

    break_even = tier_break_even(tiers, basis, cost.amount)
    if break_even is None:
        work.add(
            "payout_tiered_never_covers_cost",
            "No number of views covers a clip's cost on this ladder",
            ScoreImpact.REFUSAL,
            f"{tiers_describe(tiers, basis)} against {cost.display()} per clip. Read as "
            "a ladder that was misread rather than an advertiser who pays nothing, "
            "because the second conclusion is terminal and the evidence is a parse.",
        )
        return entry, None, None, floor

    blended = tier_effective_rate(tiers, basis, break_even)
    work.add(
        "break_even_computed",
        f"Break-even at {break_even} views",
        ScoreImpact.DISCLOSURE,
        f"{cost.display()} per clip, covered at {break_even} views - an average of "
        f"{blended} per thousand across the ladder by that point. This is where a clip "
        "stops losing money, not a forecast that it will get there.",
    )
    return entry, None, break_even, floor


def _view_denominated(
    payout: PayoutTerms, revenue: Money, cost: Money | None, work: _Working
) -> tuple[Money | None, Money | None, int | None, int | None]:
    if revenue.is_zero:
        work.add(
            "payout_rate_zero",
            "The brief's per-view rate is zero",
            ScoreImpact.REFUSAL,
            "No number of views covers a cost at a rate of zero. Read as an unreadable "
            "brief rather than as an advertiser who pays nothing, because the second "
            "conclusion is terminal and the evidence does not support it.",
        )
        return revenue, None, None, _brief_view_floor(payout, None, work)

    break_even = None
    if cost is not None:
        break_even = math.ceil(cost.amount * _VIEWS_PER_UNIT / revenue.amount)
        work.add(
            "break_even_computed",
            f"Break-even at {break_even} views",
            ScoreImpact.DISCLOSURE,
            f"{cost.display()} per clip at {revenue.display()} per thousand views. This "
            "is the point where a clip stops losing money, not a forecast that it will "
            "reach it - CROS has no view history to forecast from.",
        )
    return revenue, None, break_even, _brief_view_floor(payout, revenue, work)


def _post_denominated(
    payout: PayoutTerms, revenue: Money, cost: Money | None, work: _Working
) -> tuple[Money | None, Money | None, int | None, int | None]:
    margin = None if cost is None else revenue - cost

    if payout.model_type is PayoutModel.PER_ACCEPTED_SUBMISSION:
        work.add(
            "acceptance_rate_unknown",
            "Payment depends on an acceptance rate CROS has never measured",
            ScoreImpact.DISCLOSURE,
            "The margin below is what a clip earns if it is accepted. What share is "
            "accepted is unmeasured, so it is an upper bound rather than an expectation.",
        )

    if payout.minimum_payout is not None and not revenue.is_zero:
        posts = math.ceil(payout.minimum_payout / revenue.amount)
        work.add(
            "minimum_payout_threshold",
            f"Nothing is paid until {posts} post(s) have been accepted",
            ScoreImpact.DISCLOSURE,
            f"The brief withholds payment below {payout.minimum_payout}. At "
            f"{revenue.display()} per post that is {posts} post(s) of work carried "
            "before any of it pays.",
        )

    return revenue, margin, None, payout.minimum_views


def _brief_view_floor(payout: PayoutTerms, revenue: Money | None, work: _Working) -> int | None:
    """The view count the brief itself requires before it pays anything.

    Two clauses can impose one, and they are folded together with ``max`` because
    both must be cleared: a stated ``minimum_views``, and the views needed to
    reach ``minimum_payout`` at the brief's own rate.
    """
    floors: list[tuple[int, str]] = []
    if payout.minimum_views is not None:
        floors.append((payout.minimum_views, "the brief's stated minimum_views"))

    if payout.tiers:
        # A ladder whose first rung starts above zero is a brief saying the
        # views below it are unpaid, which is a floor by another name.
        first = payout.tiers[0].min_views
        if first > 0:
            floors.append((first, "the first rung of the ladder"))
        if payout.minimum_payout is not None:
            implied = tier_break_even(payout.tiers, payout.tier_basis, payout.minimum_payout)
            if implied is not None:
                floors.append((implied, f"the {payout.minimum_payout} minimum payout"))
    elif payout.minimum_payout is not None and revenue is not None and not revenue.is_zero:
        implied = math.ceil(payout.minimum_payout * _VIEWS_PER_UNIT / revenue.amount)
        floors.append((implied, f"the {payout.minimum_payout} minimum payout"))

    if not floors:
        return None

    binding, why = max(floors)
    work.add(
        "qualifying_views_floor",
        f"Nothing is paid below {binding} views",
        ScoreImpact.DISCLOSURE,
        f"Set by {why}"
        + (", the harder of the two the brief imposes." if len(floors) > 1 else "."),
    )
    return binding


def _margin_verdict(
    payout: PayoutTerms, margin: Money | None, policy: EconomicPolicy, work: _Working
) -> None:
    """Where a per-post campaign is decided, and the only path to a terminal no."""
    if margin is None:
        return

    zero = Money.zero(margin.currency)
    floor = Money(policy.thresholds.min_margin_per_unit, margin.currency)

    if margin <= zero:
        work.add(
            "rate_below_cost",
            "The brief pays less per post than a post costs to make",
            ScoreImpact.REJECTION,
            f"{margin.display()} per post after costs. This is arithmetic on the brief's "
            "own rate, so no ceiling of ours can change it.",
        )
        return

    if margin < floor:
        work.add(
            "margin_below_floor",
            "The margin is positive but below the operator's floor",
            ScoreImpact.REFUSAL,
            f"{margin.display()} per post against a floor of {floor.display()}. The floor "
            "is a preference, not a fact about the campaign, so the campaign is parked "
            "for a human rather than abandoned.",
        )


def _views_ceiling(
    policy: EconomicPolicy, break_even: int | None, brief_minimum: int | None, work: _Working
) -> None:
    floors = [v for v in (break_even, brief_minimum) if v is not None]
    if not floors:
        return

    required = max(floors)
    ceiling = policy.thresholds.break_even_views_ceiling
    if required <= ceiling:
        return

    work.add(
        "required_views_above_ceiling",
        f"A clip must reach {required} views to be worth making",
        ScoreImpact.REFUSAL,
        f"Above the {ceiling}-view ceiling at which the operator asked to be consulted. "
        "CROS has no basis to say whether that reach is plausible; the operator does.",
    )


# --- the field ---------------------------------------------------------------


def _market_reachability(
    market: MarketSnapshot | None,
    payout: PayoutTerms,
    break_even: int | None,
    brief_minimum: int | None,
    work: _Working,
) -> None:
    """What the campaign's own page says about whether that floor gets cleared.

    ``_views_ceiling`` above ends on a sentence this function is the answer to:
    *"CROS has no basis to say whether that reach is plausible; the operator
    does."* When somebody has read the campaign's listing page, there is now a
    basis - the best submission on the whole campaign, measured against the
    floor this clip would have to clear.

    **The floor compared is the hardest one known, from wherever it came.** A
    campaign paying from 2,000 views whose clip costs more than 2,000 views
    earn does not become worth doing at 2,000. The floor is also routinely on
    the page and absent from the brief - Boxer AI's 30,000 was - so a floor
    somebody read off the listing counts equally with the two the brief and the
    price table produce.

    A refusal here is a ``REFUSAL`` and not a ``REJECTION``. The share below
    which a threshold counts as out of reach is a constant in ``market.py`` -
    a number the operator may argue with - and the page it was read from can
    say something different next week. Terminal is the wrong shape for both.
    """
    if market is None or market.is_empty:
        return

    floors = [v for v in (break_even, brief_minimum, market.minimum_views) if v is not None]
    rate = payout.rate if payout.model_type in _VIEW_DENOMINATED else None
    verdict = assess(market, minimum_views=max(floors) if floors else None, rate_per_thousand=rate)

    if verdict.reachability is Reachability.UNKNOWN:
        return

    unreachable = verdict.reachability is Reachability.UNREACHABLE
    work.add(
        "market_reachability",
        "The field is not clearing this campaign's payout floor"
        if unreachable
        else f"What the campaign's page shows: {verdict.reachability.value}",
        ScoreImpact.REFUSAL if unreachable else ScoreImpact.DISCLOSURE,
        " ".join(verdict.reasons),
    )


# --- saturation -------------------------------------------------------------


def _saturation(
    payout: PayoutTerms,
    policy: EconomicPolicy,
    horizon: int | None,
    cost: Money | None,
    work: _Working,
) -> SaturationLevel:
    """How contested the reward pool is (SPEC 18).

    Only ever derived from figures the brief states. A campaign that publishes no
    pool total is ``UNKNOWN`` - never ``LOW``, which would read as "we checked and
    it is fine".
    """
    _per_creator_cap_factors(payout, cost, work)

    if payout.pool_total is None:
        work.add(
            "pool_total_unstated",
            "The brief does not say how large the reward pool is",
            ScoreImpact.DISCLOSURE,
            "How many creators the pool can pay is the whole of what CROS can say about "
            "saturation, and without a total it cannot say it.",
        )
        return SaturationLevel.UNKNOWN

    if payout.per_creator_cap is None:
        work.add(
            "per_creator_cap_absent",
            "The pool has no per-creator cap",
            ScoreImpact.DISCLOSURE,
            f"A pool of {payout.pool_total} that any single creator may drain. How many "
            "creators it pays is therefore not a number, and saturation stays unknown.",
        )
        return SaturationLevel.UNKNOWN

    max_paid = int(payout.pool_total // payout.per_creator_cap)
    minimum = policy.thresholds.saturation_min_paid_creators
    if max_paid < minimum:
        work.add(
            "saturation_high",
            f"The pool can pay at most {max_paid} creator(s) in full",
            ScoreImpact.REFUSAL,
            f"{payout.pool_total} at a cap of {payout.per_creator_cap}, against a "
            f"threshold of {minimum}. Most entrants arithmetically cannot be paid, which "
            "is a reason for a human to look rather than for CROS to proceed.",
        )
        return SaturationLevel.HIGH

    if horizon is not None and horizon <= policy.thresholds.saturation_deadline_days:
        work.add(
            "late_entry_to_shared_pool",
            f"Only {horizon} day(s) left on a pool that has been draining all along",
            ScoreImpact.DISCLOSURE,
            f"The pool could pay {max_paid} creators from full, but CROS cannot see how "
            "much of it is left. Arriving this late raises the chance the answer is "
            "'not much'.",
        )
        return SaturationLevel.MEDIUM

    return SaturationLevel.LOW


def _per_creator_cap_factors(payout: PayoutTerms, cost: Money | None, work: _Working) -> None:
    if payout.per_creator_cap is None or cost is None:
        return
    cap = Money(payout.per_creator_cap, cost.currency)
    if cap < cost:
        work.add(
            "per_creator_cap_below_cost",
            "The most one creator can earn is less than one clip costs",
            ScoreImpact.REJECTION,
            f"A cap of {cap.display()} against {cost.display()} per clip. The campaign "
            "cannot pay for even one clip, which is arithmetic on the brief and cannot "
            "come out differently later.",
        )


# --- capacity ---------------------------------------------------------------


def _capacity(
    rules: RulesSpec,
    context: ScoreContext,
    cost: Money | None,
    horizon: int | None,
    work: _Working,
) -> int | None:
    """How many clips can actually be produced, posted and paid for.

    ``None`` and ``0`` are different answers and both are real: ``0`` is "no
    clips today", ``None`` is "the brief never said how often we may post".
    """
    accounts = context.eligible_accounts
    if not accounts:
        work.add(
            "no_eligible_accounts",
            "No eligible account is available to post",
            ScoreImpact.REFUSAL,
            "A campaign reaches scoring only after passing the eligibility check, so an "
            "empty account list here is a discrepancy worth a human's attention rather "
            "than a reason to abandon the campaign.",
        )
        return 0

    total = _posting_capacity(rules, accounts, horizon, work)
    total = _account_cap_bound(rules, len(accounts), total)
    return _budget_bound(context, cost, total, work)


def _posting_capacity(
    rules: RulesSpec,
    accounts: tuple[AccountCapacity, ...],
    horizon: int | None,
    work: _Working,
) -> int | None:
    brief_daily = rules.publication.max_posts_per_day
    per_account = [
        min([c for c in (brief_daily, a.max_posts_per_day) if c is not None], default=None)
        for a in accounts
    ]

    if any(rate is None for rate in per_account):
        work.add(
            "posting_rate_unstated",
            "Neither the brief nor the accounts state a posting rate",
            ScoreImpact.DISCLOSURE,
            f"{len(accounts)} eligible account(s), which is a fact; how often they may "
            "post is not stated anywhere, and an unstated cap is not permission to "
            "assume an unlimited one.",
        )
        return None

    daily = sum(rate for rate in per_account if rate is not None)
    if horizon is None:
        return None
    return daily * horizon


def _account_cap_bound(rules: RulesSpec, eligible: int, total: int | None) -> int | None:
    """The brief's per-account total, which bounds capacity even with no horizon."""
    cap = rules.publication.max_posts_per_account
    if cap is None:
        return total
    bound = eligible * cap
    return bound if total is None else min(total, bound)


def _budget_bound(
    context: ScoreContext, cost: Money | None, total: int | None, work: _Working
) -> int | None:
    budget = context.remaining_daily_budget
    if budget is None or cost is None:
        return total

    if budget.currency != cost.currency:
        work.add(
            "budget_currency_mismatch",
            "The remaining budget is in a different currency from the price table",
            ScoreImpact.REFUSAL,
            f"Budget in {budget.currency}, costs in {cost.currency}. Capacity is left "
            "unbounded by budget rather than computed across unlike units.",
        )
        return total

    if cost.is_zero:
        # Every input to this clip is local. A budget cannot bound a count of
        # things that cost nothing, and dividing would not end well either.
        return total

    affordable = max(0, int(budget.amount // cost.amount))
    if affordable == 0:
        work.add(
            "daily_budget_exhausted",
            "Today's infrastructure budget cannot pay for another clip",
            ScoreImpact.DISCLOSURE,
            f"{budget.display()} left against {cost.display()} per clip. This bounds "
            "today's capacity only - the budget resets tomorrow, so it is not a reason "
            "to give up on the campaign.",
        )
    return affordable if total is None else min(total, affordable)


# --- expected value ---------------------------------------------------------


def _expected_value(
    payout: PayoutTerms,
    context: ScoreContext,
    cost: Money | None,
    brief_minimum: int | None,
    currency: str,
    work: _Working,
) -> Money | None:
    """What one clip is expected to earn, or ``None`` when that is unknown.

    Unknown is the answer for every score CROS produces today, and will be until
    M6/M7 record real posts. The arithmetic is written and tested now so that
    when observations arrive they meet code that has been exercised.
    """
    if context.observation_count <= 0 or context.median_views_per_post is None:
        work.add(
            "expected_value_unmeasured",
            "Expected value is unknown",
            ScoreImpact.DISCLOSURE,
            f"{context.observation_count} past observation(s) of comparable posts. The "
            "upside is unmeasured; the break-even figure above is what is knowable "
            "without a view history.",
        )
        return None

    if cost is None or not payout.is_quantified or payout.rate is None:
        return None

    if payout.model_type is PayoutModel.PER_ACCEPTED_SUBMISSION:
        # Views do not determine payment here - acceptance does, and acceptance
        # has never been measured. An EV built on views would be answering a
        # different question than the one asked.
        return None

    views = context.median_views_per_post
    if brief_minimum is not None and views < brief_minimum:
        gross = Money.zero(currency)
    elif payout.model_type in _VIEW_DENOMINATED:
        gross = Money(payout.rate * Decimal(views) / _VIEWS_PER_UNIT, currency)
    else:
        gross = Money(payout.rate, currency)

    return gross - cost


# --- verdict ----------------------------------------------------------------


def _verdict(factors: list[ScoreFactor]) -> ScoreVerdict:
    """Fold the factors into one of the three transitions out of ``SCORING``.

    A rejection outranks a refusal: if the deadline has already passed, no human
    review makes the campaign doable, and parking it would only produce a second
    identical answer later.
    """
    impacts = {f.impact for f in factors}
    if ScoreImpact.REJECTION in impacts:
        return ScoreVerdict.NOT_WORTHWHILE
    if ScoreImpact.REFUSAL in impacts:
        return ScoreVerdict.UNSCOREABLE
    return ScoreVerdict.VIABLE
