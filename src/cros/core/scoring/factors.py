"""What each of the economic engine's 31 factor codes does to a score.

**This table is the traceability.** The score is not a new opinion about a
campaign; it is a replay of the factors ``economics/engine.py`` already
produced, with one rule per code. An operator asking "why 78" gets back the
codes that fired and the points each one moved.

Three rules govern the table, and each one was a decision:

**1. The impact decides nothing on its own; the code does.** ``ScoreImpact``
has three values and 16 codes share ``REFUSAL`` - but ``no_eligible_accounts``
is answered by linking one channel this afternoon and ``payout_rate_zero`` is
answered by nothing at all. Folding them together is exactly what the existing
``_verdict`` does, and it is why four very different campaigns all read
``VIABLE``. So every code is listed by name.

**2. A code is informational when the typed field it describes is already the
ladder's input.** ``break_even_computed`` *is* ``break_even_views``, which D1
reads directly; charging for the disclosure as well would count the same
observation twice. The same goes for ``qualifying_views_floor`` (already inside
``required_views``) and ``pool_total_unstated`` (already the ``UNKNOWN``
saturation anchor). Informational does not mean ignored - these codes still
appear on the card and several of them feed CONFIDENCE.

**3. The magnitude never comes from ``detail``.** ``ScoreFactor.detail`` is a
sentence written for a person: *"A clip must reach 100000 views to be worth
making"*. The code selects the rule here; the number comes from
``CampaignScore``'s typed fields. Parsing a figure back out of prose is how
``Min Views 100,000`` became an unparsed clause in the first place, and it is
not going to happen twice.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Final


class FactorEffect(StrEnum):
    """What a factor does to the card."""

    #: Forbids the campaign. Arithmetic on the brief, not a threshold.
    BLOCK_REJECT = "BLOCK_REJECT"
    #: Forbids approval until a human answers something.
    BLOCK_REVIEW = "BLOCK_REVIEW"
    #: Points off one dimension, without vetoing anything.
    PENALTY = "PENALTY"
    #: On the card and possibly in CONFIDENCE; no points, to avoid counting an
    #: observation the dimension's own input already carries.
    INFORMATIONAL = "INFORMATIONAL"


@dataclass(frozen=True, slots=True)
class FactorRule:
    """One factor code's effect, and why it has that effect."""

    code: str
    dimension: str
    effect: FactorEffect
    #: Points subtracted from ``dimension``'s sub-score. Only for ``PENALTY``.
    penalty: int = 0
    #: The blocker this raises. Only for the two blocking effects.
    blocker: str = ""
    why: str = ""


def _rule(
    code: str,
    dimension: str,
    effect: FactorEffect,
    *,
    penalty: int = 0,
    blocker: str = "",
    why: str = "",
) -> FactorRule:
    return FactorRule(
        code=code, dimension=dimension, effect=effect, penalty=penalty, blocker=blocker, why=why
    )


_RULES: Final[tuple[FactorRule, ...]] = (
    # --- Arithmetic on the brief itself proves the work is not worth doing ---
    # The three ``REJECTION`` codes, and the only ones that reach REJECT. Each
    # is a conclusion no configuration change could reverse, which is the bar
    # ``ScoreVerdict.NOT_WORTHWHILE`` already sets for a terminal state.
    _rule(
        "rate_below_cost",
        "D1",
        FactorEffect.BLOCK_REJECT,
        blocker="NOT_WORTHWHILE",
        why="The brief pays less per post than a post costs to make.",
    ),
    _rule(
        "per_creator_cap_below_cost",
        "D3",
        FactorEffect.BLOCK_REJECT,
        blocker="NOT_WORTHWHILE",
        why="The most one creator can earn is less than one clip costs.",
    ),
    _rule(
        "deadline_passed",
        "D2",
        FactorEffect.BLOCK_REJECT,
        blocker="DEADLINE_PASSED",
        why="No human review makes a closed campaign doable.",
    ),
    # --- The payout cannot be priced at all -------------------------------
    # Not a rejection: an unquantified payout is a brief we failed to read, or
    # a brief that is genuinely vague, and both are answered by a person
    # looking. Substituting a plausible rate is the one thing SPEC 46 forbids.
    _rule(
        "payout_unquantified",
        "D1",
        FactorEffect.BLOCK_REVIEW,
        blocker="PAYOUT_UNQUANTIFIED",
        why="No rate, or no payout model. A guessed rate would make the score fiction.",
    ),
    _rule(
        "payout_rate_zero",
        "D1",
        FactorEffect.BLOCK_REVIEW,
        blocker="PAYOUT_UNQUANTIFIED",
        why="A per-view rate of zero reads as an unreadable brief, not as a free campaign.",
    ),
    _rule(
        "payout_tiered_never_covers_cost",
        "D1",
        FactorEffect.BLOCK_REVIEW,
        blocker="PAYOUT_UNQUANTIFIED",
        why="The ladder's rungs are the rate here, and none of them covers a clip.",
    ),
    # --- Thresholds only the operator can move ----------------------------
    # 80 campaigns on the live base, and the single most important routing
    # decision in the table: this is NOT a rejection. The engine says so in
    # its own words - "a threshold, not a forecast", "outside a ceiling only
    # the operator can move". D2's ladder already separates 100,000 views from
    # 625,000,000, which the binary REFUSAL cannot.
    _rule(
        "required_views_above_ceiling",
        "D2",
        FactorEffect.BLOCK_REVIEW,
        blocker="OPERATOR_CONFIRMATION",
        why="Above the view ceiling at which the operator asked to be consulted.",
    ),
    _rule(
        "saturation_high",
        "D3",
        FactorEffect.BLOCK_REVIEW,
        blocker="SATURATION_HIGH",
        why="The pool can pay fewer creators than the policy's floor.",
    ),
    _rule(
        "margin_below_floor",
        "D1",
        FactorEffect.BLOCK_REVIEW,
        blocker="MARGIN_BELOW_FLOOR",
        why="The margin per post is under the policy's floor.",
    ),
    _rule(
        "cost_ceiling_exceeded",
        "D1",
        FactorEffect.BLOCK_REVIEW,
        blocker="COST_CEILING",
        why="One clip costs more than the policy allows for a clip.",
    ),
    _rule(
        "clip_exceeds_daily_budget",
        "D1",
        FactorEffect.BLOCK_REVIEW,
        blocker="BUDGET",
        why="One clip costs more than a day's whole budget.",
    ),
    _rule(
        "currency_mismatch",
        "D1",
        FactorEffect.BLOCK_REVIEW,
        blocker="CURRENCY_MISMATCH",
        why="The brief pays in a currency the policy does not price. Never converted.",
    ),
    _rule(
        "budget_currency_mismatch",
        "D1",
        FactorEffect.BLOCK_REVIEW,
        blocker="CURRENCY_MISMATCH",
        why="The budget is held in another currency than the brief pays in.",
    ),
    # --- We cannot execute it, or we have not checked whether we can ------
    _rule(
        "no_eligible_accounts",
        "D4",
        FactorEffect.BLOCK_REVIEW,
        blocker="CONDITION_UNSATISFIED",
        why=(
            "46 on the live base. **Assessed and none qualified**, which the first dry run "
            "corrected: this was mapped to NOT_ASSESSED on the strength of the factor's "
            "detail calling an empty account list a discrepancy, and a card then read "
            "'NOT_ASSESSED' beside 'remedy NEW_CHANNEL is a bounded job' - two statements "
            "that cannot both be true. The genuine not-assessed case is zero accounts on "
            "file at all, which `EligibilitySnapshot.assessed` answers and which raises "
            "NOT_ASSESSED from D4's own path rather than from a factor."
        ),
    ),
    _rule(
        "content_type_not_permitted",
        "D4",
        FactorEffect.BLOCK_REVIEW,
        blocker="CONDITION_UNSATISFIED",
        why=(
            "The brief does not permit this production type. REVIEW rather than REJECT "
            "because the engine scores alternatives and another type may be permitted."
        ),
    ),
    _rule(
        "no_recipe_for_content_type",
        "D4",
        FactorEffect.BLOCK_REVIEW,
        blocker="CONDITION_UNSATISFIED",
        why="Unpriceable, which is not the same as free.",
    ),
    _rule(
        "market_reachability",
        "D4",
        FactorEffect.BLOCK_REVIEW,
        blocker="MARKET_UNREACHABLE",
        why=(
            "Fires as a REFUSAL only when the campaign's own page says it is unreachable; "
            "the engine emits the same code as a DISCLOSURE when it is cleared, and the "
            "card reads the impact to tell them apart."
        ),
    ),
    # --- Graded penalties: a real cost, no veto ---------------------------
    _rule(
        "per_creator_cap_absent",
        "D3",
        FactorEffect.PENALTY,
        penalty=10,
        why="A pool any single creator may drain.",
    ),
    _rule(
        "late_entry_to_shared_pool",
        "D3",
        FactorEffect.PENALTY,
        penalty=20,
        why="The pool has been draining for the whole campaign and we arrive at the end.",
    ),
    _rule(
        "posting_rate_unstated",
        "D3",
        FactorEffect.PENALTY,
        penalty=5,
        why="Capacity cannot be bounded, and an unstated cap is not a licence to assume infinity.",
    ),
    _rule(
        "acceptance_rate_unknown",
        "D1",
        FactorEffect.PENALTY,
        penalty=10,
        why="Pays on acceptance, and acceptance has never been measured here.",
    ),
    _rule(
        "payout_tiered",
        "D6",
        FactorEffect.PENALTY,
        penalty=10,
        why="A ladder whose reading the brief does not state is a brief that is partly unread.",
    ),
    _rule(
        "daily_budget_exhausted",
        "D1",
        FactorEffect.PENALTY,
        penalty=5,
        why="Today's budget is spent. A delay, not a defect of the campaign.",
    ),
    # --- Informational: the dimension already reads the typed field -------
    _rule(
        "break_even_computed",
        "D1",
        FactorEffect.INFORMATIONAL,
        why="This factor *is* break_even_views, which D1's ladder reads directly.",
    ),
    _rule(
        "qualifying_views_floor",
        "D2",
        FactorEffect.INFORMATIONAL,
        why="Already inside required_views, which D2's ladder reads directly.",
    ),
    _rule(
        "minimum_payout_threshold",
        "D2",
        FactorEffect.INFORMATIONAL,
        why="One of the two floors required_views is the maximum of.",
    ),
    _rule(
        "pool_total_unstated",
        "D3",
        FactorEffect.INFORMATIONAL,
        why="Already the reason saturation is UNKNOWN, which routes D3 to its anchor.",
    ),
    _rule(
        "expected_value_unmeasured",
        "D1",
        FactorEffect.INFORMATIONAL,
        why="Withholds D1's measured-upside bonus and costs a CONFIDENCE component.",
    ),
    _rule(
        "campaign_horizon_unstated",
        "D6",
        FactorEffect.INFORMATIONAL,
        why="Already an absent ends_at in D6's decision-relevant subset.",
    ),
    _rule(
        "deadline_unparseable",
        "D6",
        FactorEffect.INFORMATIONAL,
        why="Already a non-readable ends_at in D6's subset. 22 on the live base.",
    ),
    _rule(
        "alternative_content_type",
        "",
        FactorEffect.INFORMATIONAL,
        why=(
            "What the campaign would score as a different production type. Context for a "
            "person choosing a recipe, not a judgement about this campaign."
        ),
    ),
)

#: Every code the economic engine can emit, by name. A code absent from here is
#: treated as informational by :func:`rule_for` *and* fails
#: ``test_every_factor_code_the_engine_can_emit_has_a_scoring_rule``, which
#: reads the engine's own source - so a new factor cannot silently score zero.
FACTOR_RULES: Final[Mapping[str, FactorRule]] = {r.code: r for r in _RULES}


def rule_for(code: str) -> FactorRule:
    """The rule for a code, or an informational default.

    Defaulting rather than raising, deliberately: a factor added to the engine
    and not yet weighed here must not stop a board from drawing a card. The
    test above is what makes the omission loud, at the one moment somebody can
    act on it.
    """
    known = FACTOR_RULES.get(code)
    if known is not None:
        return known
    return FactorRule(
        code=code,
        dimension="",
        effect=FactorEffect.INFORMATIONAL,
        why="No scoring rule is written for this factor yet.",
    )
