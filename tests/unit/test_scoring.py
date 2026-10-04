"""What the 0-100 score promises, with no database in sight.

The properties held down here are the ones an operator pressed for by name on
2026-10-03, and each one is a thing a naive score gets wrong:

* **ranking.** Four campaigns that are all ``VIABLE`` today must come out in a
  defensible order, or the number is just a repainted verdict.
* **missing data cannot inflate.** A campaign we know little about must not
  beat one we know well on the strength of a flattering unread figure.
* **a blocker beats a good score, always.** Excellent economics plus an unread
  Google Doc is ``REVIEW``, never ``APPROVE``.
* **replay.** The same inputs give the same integer, and no float appears in
  the payload.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from cros.core.domain.enums import (
    ConfidenceLevel,
    ContentType,
    Remedy,
    RiskLevel,
    SaturationLevel,
    Verdict,
)
from cros.core.domain.rules_spec import (
    PayoutModel,
    PayoutTerms,
    PublicationRules,
    RulesSpec,
)
from cros.core.economics.models import CampaignScore, ScoreFactor, ScoreImpact, ScoreVerdict
from cros.core.ports.usage import Money
from cros.core.scoring import dimensions as dim
from cros.core.scoring import engine
from cros.core.scoring.factors import FACTOR_RULES, FactorEffect, rule_for
from cros.core.scoring.models import (
    BlockerKind,
    ConditionState,
    Conflict,
    EffectiveRules,
    EligibilitySnapshot,
    EthicsSnapshot,
    ExternalRuleset,
    Recommendation,
    RulesetKind,
    RulesetState,
)

NOW = datetime(2026, 10, 3, 12, 0, tzinfo=UTC)


def _spec(**kwargs: object) -> RulesSpec:
    payout = kwargs.pop("payout", None) or PayoutTerms(
        model_type=PayoutModel.PER_THOUSAND_VIEWS, rate=Decimal("1.00"), currency="USD"
    )
    publication = kwargs.pop("publication", None) or PublicationRules(allowed_platforms=("tiktok",))
    return RulesSpec(payout=payout, publication=publication, **kwargs)  # type: ignore[arg-type]


def _score(**kwargs: object) -> CampaignScore:
    defaults: dict[str, object] = {
        "verdict": ScoreVerdict.VIABLE,
        "content_type": ContentType.CREATIVE_CLIP,
        "payout_model": PayoutModel.PER_THOUSAND_VIEWS,
        "currency": "USD",
        "cost_per_clip": Money(Decimal("0.02"), "USD"),
        "revenue_per_unit": Money(Decimal("1.00"), "USD"),
        "margin_per_unit": None,
        "break_even_views": 18,
        "brief_minimum_views": 1_000,
        "capacity_posts": 285,
        "saturation": SaturationLevel.LOW,
        "confidence": ConfidenceLevel.LOW,
        "observation_count": 2,
        "expected_value": None,
        "factors": (),
        "policy_version": "3.0",
        "scored_at": NOW,
    }
    defaults.update(kwargs)
    return CampaignScore(**defaults)  # type: ignore[arg-type]


def _eligible() -> EligibilitySnapshot:
    return EligibilitySnapshot(
        verdict=Verdict.APPROVE,
        reason="1 of 1 account(s) meet the brief's requirements.",
        eligible_accounts=1,
    )


def _clean_ethics() -> EthicsSnapshot:
    return EthicsSnapshot(verdict=Verdict.APPROVE, authoritative=True)


def _inputs(**kwargs: object) -> engine.ScoreInputs:
    defaults: dict[str, object] = {
        "campaign_id": uuid.uuid4(),
        "rules": EffectiveRules(spec=_spec()),
        "score": _score(),
        "eligibility": _eligible(),
        "ethics": _clean_ethics(),
    }
    defaults.update(kwargs)
    return engine.ScoreInputs(**defaults)  # type: ignore[arg-type]


# =============================================================================
# The weights are a closed system
# =============================================================================


def test_the_dimension_weights_sum_to_one_hundred() -> None:
    assert sum(dim.WEIGHTS.values()) == 100


def test_the_confidence_weights_sum_to_one_hundred() -> None:
    assert sum(weight for _, _, weight in engine.CONFIDENCE_WEIGHTS) == 100


def test_the_clarity_subset_sums_to_one_hundred() -> None:
    assert sum(weight for _, weight in dim._CLARITY_WEIGHTS) == 100


def test_every_anchor_is_below_the_midpoint() -> None:
    """An absent fact is never a favourable one. ``RulesSpec``'s own rule,
    and the arithmetic has to obey it or the rest is decoration."""
    for code, anchor in dim.ANCHORS.items():
        assert anchor < 50, code


def test_an_unknown_pool_scores_below_a_merely_contested_one() -> None:
    """``SaturationLevel.UNKNOWN`` has no rank, by its own docstring: *"we do
    not know" can never be aggregated away as "fine"*. So the anchor must sit
    under MEDIUM, not between MEDIUM and LOW."""
    assert dim.ANCHORS["D3"] < dim._SATURATION_SCORES[SaturationLevel.MEDIUM]


# =============================================================================
# The factor table covers the engine
# =============================================================================


def test_every_factor_code_the_engine_can_emit_has_a_scoring_rule() -> None:
    """Read off the economic engine's own source, not a copy of the list.

    This is the guard against the one silent failure this layer can have: a
    factor added to ``economics/engine.py`` and never weighed here would score
    zero and nobody would notice. Same reasoning as the board's refusal
    asserting every ``CROS_*`` word against ``Settings.model_fields``.
    """
    source = Path("src/cros/core/economics/engine.py").read_text(encoding="utf-8")
    emitted = set(re.findall(r'^\s{8,}"([a-z][a-z_]{5,})",$', source, re.MULTILINE))
    assert emitted, "the scan found no factor codes - the pattern has rotted"
    missing = sorted(emitted - set(FACTOR_RULES))
    assert not missing, f"factor codes with no scoring rule: {missing}"


def test_an_unweighed_factor_is_informational_rather_than_an_exception() -> None:
    """A board must still draw a card the day somebody adds a factor."""
    rule = rule_for("something_nobody_wrote_a_rule_for")
    assert rule.effect is FactorEffect.INFORMATIONAL
    assert rule.penalty == 0


def test_a_factor_that_blocks_names_the_blocker_it_raises() -> None:
    for rule in FACTOR_RULES.values():
        blocking = rule.effect in {FactorEffect.BLOCK_REJECT, FactorEffect.BLOCK_REVIEW}
        assert bool(rule.blocker) is blocking, rule.code


def test_a_penalty_factor_carries_points_and_a_blocking_one_does_not() -> None:
    for rule in FACTOR_RULES.values():
        if rule.effect is FactorEffect.PENALTY:
            assert rule.penalty > 0, rule.code
        else:
            assert rule.penalty == 0, rule.code


# =============================================================================
# Missing data cannot inflate a score
# =============================================================================


def test_a_well_known_mediocre_campaign_beats_a_flattering_unknown_one() -> None:
    """The requirement, in one assertion.

    Shrinkage is what produces this: at equal confidence the order of ``raw``
    is preserved exactly, and across confidences the better-evidenced campaign
    overtakes. A cap would have tied every unknown campaign at one value and
    destroyed the ranking instead.
    """
    flattering = engine.shrink(raw=90, confidence=30)
    documented = engine.shrink(raw=75, confidence=90)
    assert flattering < documented
    # Floor division, not rounding: a score is pulled down rather than to the
    # nearest, which is the conservative direction and keeps the arithmetic
    # reproducible from integers alone.
    assert (flattering, documented) == (66, 72)


def test_shrinkage_keeps_the_order_of_two_equally_known_campaigns() -> None:
    """Otherwise the score could not rank the 86 campaigns whose rules are all
    equally unread, which is most of the backlog."""
    better = engine.shrink(raw=80, confidence=50)
    worse = engine.shrink(raw=60, confidence=50)
    assert better > worse


def test_knowing_nothing_at_all_cannot_reach_the_approve_threshold() -> None:
    assert engine.shrink(raw=100, confidence=0) < engine.APPROVE_SCORE


def test_an_unread_ruleset_costs_the_heaviest_confidence_component() -> None:
    read = engine.confidence_of(_inputs())[0]
    unread = engine.confidence_of(
        _inputs(
            rules=EffectiveRules(
                spec=_spec(),
                rulesets=(
                    ExternalRuleset(
                        source_id="rs_1",
                        label="Google Docs",
                        kind=RulesetKind.DOC,
                        state=RulesetState.REFERENCED,
                        mandatory=True,
                        detected_by="test",
                    ),
                ),
            )
        )
    )[0]
    assert read - unread == 20


def test_a_campaign_with_no_economic_score_at_all_lands_on_the_anchors() -> None:
    card = engine.score_campaign(_inputs(score=None))
    anchored = {d.code for d in card.dimensions if d.anchored}
    assert {"D1", "D2", "D3"} <= anchored
    assert card.score < engine.APPROVE_SCORE


# =============================================================================
# COVERAGE is binary, and an empty corpus is known rather than unknown
# =============================================================================


def test_a_campaign_referencing_nothing_has_full_coverage() -> None:
    """We do know the corpus: it is empty. Scoring that as 0 would make every
    campaign permanently uncoverable and the signal worthless."""
    assert EffectiveRules(spec=_spec()).coverage == 100


def test_one_unread_document_among_several_read_ones_still_means_zero() -> None:
    """A percentage would say "two of three read" as though that were two
    thirds of the rules. The unread one may be the one saying Mexico only."""
    rules = EffectiveRules(
        spec=_spec(),
        rulesets=(
            ExternalRuleset(
                source_id="a",
                label="Doc A",
                kind=RulesetKind.DOC,
                state=RulesetState.PARSED,
                mandatory=True,
                detected_by="test",
            ),
            ExternalRuleset(
                source_id="b",
                label="Doc B",
                kind=RulesetKind.DOC,
                state=RulesetState.PARSED,
                mandatory=True,
                detected_by="test",
            ),
            ExternalRuleset(
                source_id="c",
                label="Doc C",
                kind=RulesetKind.DOC,
                state=RulesetState.REFERENCED,
                mandatory=True,
                detected_by="test",
            ),
        ),
    )
    assert rules.coverage == 0


def test_a_ruleset_nobody_called_governing_does_not_cost_coverage() -> None:
    rules = EffectiveRules(
        spec=_spec(),
        rulesets=(
            ExternalRuleset(
                source_id="a",
                label="a nice-to-have",
                kind=RulesetKind.DOC,
                state=RulesetState.REFERENCED,
                mandatory=False,
                detected_by="test",
            ),
        ),
    )
    assert rules.coverage == 100


# =============================================================================
# A blocker always beats a good score
# =============================================================================


def _with_unread_doc(**kwargs: object) -> engine.ScoreInputs:
    rules = EffectiveRules(
        spec=_spec(),
        rulesets=(
            ExternalRuleset(
                source_id="rs_1",
                label="Google Docs",
                kind=RulesetKind.DOC,
                state=RulesetState.REFERENCED,
                mandatory=True,
                detected_by="test",
            ),
        ),
    )
    return _inputs(rules=rules, **kwargs)


def test_excellent_economics_with_an_unread_google_doc_is_review_not_approve() -> None:
    """The rule the operator stated twice, and the reason this layer exists."""
    card = engine.score_campaign(_with_unread_doc(score=_score(break_even_views=3)))
    assert card.recommendation is Recommendation.REVIEW
    assert "EXTERNAL_RULES_UNREAD" in {b.code for b in card.blockers}
    assert card.coverage == 0
    # And the economics are still reported as excellent rather than crushed.
    profitability = next(d for d in card.dimensions if d.code == "D1")
    assert profitability.score == 100


def test_a_discord_rulebook_is_unsupported_rather_than_merely_unread() -> None:
    """Different remediation: a fetcher answers one and only a person the
    other. The operator asked for both codes by name."""
    rules = EffectiveRules(
        spec=_spec(),
        rulesets=(
            ExternalRuleset(
                source_id="rs_1",
                label="Discord",
                kind=RulesetKind.CHAT,
                state=RulesetState.UNSUPPORTED,
                mandatory=True,
                detected_by="test",
            ),
        ),
    )
    codes = {b.code for b in engine.score_campaign(_inputs(rules=rules)).blockers}
    assert "EXTERNAL_RULES_UNSUPPORTED" in codes
    assert "EXTERNAL_RULES_UNREAD" not in codes


def test_an_unread_document_makes_every_silent_condition_unknown() -> None:
    """*Surtout pas "absence = permission"*. A brief that states no country
    restriction, with a governing document unread, has an unknown country
    restriction - not an absent one."""
    card = engine.score_campaign(_with_unread_doc())
    families = {c.family for c in card.unknown_conditions}
    assert {"countries", "languages", "min_followers"} <= families
    assert "UNKNOWN_MANDATORY_CONDITION" in {b.code for b in card.blockers}


def test_the_same_silence_is_not_applicable_once_nothing_is_outstanding() -> None:
    card = engine.score_campaign(_inputs())
    states = {c.family: c.state for c in card.conditions}
    assert states["countries"] is ConditionState.NOT_APPLICABLE
    assert not card.unknown_conditions


def test_an_unknown_condition_caps_executability_at_its_anchor() -> None:
    card = engine.score_campaign(_with_unread_doc())
    executability = next(d for d in card.dimensions if d.code == "D4")
    assert executability.score <= dim.ANCHORS["D4"]
    assert executability.anchored


def test_a_campaign_nobody_ethically_reviewed_cannot_be_approved() -> None:
    """117 of 185 campaigns on the live base. The single largest body of
    missing data in the project, and the strongest brake in the design."""
    card = engine.score_campaign(_inputs(ethics=EthicsSnapshot()))
    assert card.recommendation is Recommendation.REVIEW
    assert "ETHICS_NOT_ASKED" in {b.code for b in card.blockers}


def test_a_deferral_the_provider_caused_is_not_a_verdict() -> None:
    """``EthicalVerdict.reusable`` already says so: a verdict recorded because
    the provider was down is evidence of a bad minute, not about the brief."""
    stale = EthicsSnapshot(verdict=Verdict.APPROVE, authoritative=False)
    card = engine.score_campaign(_inputs(ethics=stale))
    assert "ETHICS_NOT_ASKED" in {b.code for b in card.blockers}


def test_an_ethical_refusal_is_the_one_thing_that_rejects_outright() -> None:
    refused = EthicsSnapshot(verdict=Verdict.REJECT, authoritative=True, categories=("gambling",))
    card = engine.score_campaign(_inputs(ethics=refused))
    assert card.recommendation is Recommendation.REJECT
    assert card.rejecting
    assert next(d for d in card.dimensions if d.code == "D5").score == 0


def test_a_low_score_on_its_own_never_rejects() -> None:
    """ "Probably not worth it" is the operator's call. ``NOT_WORTHWHILE`` is
    already reserved for conclusions no configuration change could reverse."""
    card = engine.score_campaign(
        _inputs(score=_score(break_even_views=400_000, brief_minimum_views=5_000_000))
    )
    assert next(d for d in card.dimensions if d.code == "D1").score == 0
    assert card.score < engine.APPROVE_SCORE
    assert card.recommendation is Recommendation.REVIEW
    assert not card.rejecting


def test_a_conflict_is_reported_and_scored_on_the_stricter_value() -> None:
    rules = EffectiveRules(
        spec=_spec(),
        conflicts=(
            Conflict(
                field_path="audience.countries",
                brief_value="any",
                external_value="MX",
                kept="MX",
                source_id="rs_1",
            ),
        ),
    )
    card = engine.score_campaign(_inputs(rules=rules))
    assert card.recommendation is Recommendation.REVIEW
    blocker = next(b for b in card.blockers if b.code == "EXTERNAL_RULES_CONFLICT")
    assert "stricter" in blocker.detail


def test_a_view_ceiling_asks_the_operator_instead_of_refusing_for_them() -> None:
    """80 campaigns on the live base, and the engine's own words are "a
    threshold, not a forecast". It must not reject."""
    factors = (
        ScoreFactor(
            code="required_views_above_ceiling",
            label="A clip must reach 100000 views to be worth making",
            impact=ScoreImpact.REFUSAL,
            detail="Above the 50000-view ceiling.",
        ),
    )
    card = engine.score_campaign(_inputs(score=_score(factors=factors)))
    assert card.recommendation is Recommendation.REVIEW
    assert "OPERATOR_CONFIRMATION" in {b.code for b in card.blockers}
    assert not card.rejecting


def test_the_ceiling_still_grades_rather_than_flattening() -> None:
    """A clip needing 100,000 views and one needing 625,000,000 are both above
    the ceiling and are not the same campaign. Both figures are on the live
    base, and the binary REFUSAL cannot tell them apart."""
    near = dim.reachability(_score(break_even_views=18, brief_minimum_views=100_000))
    far = dim.reachability(_score(break_even_views=18, brief_minimum_views=625_000_000))
    assert near.score > far.score


def test_a_market_the_page_cleared_does_not_block() -> None:
    """``market_reachability`` is emitted as a REFUSAL when the page says
    unreachable and as a DISCLOSURE when it is cleared. Reading the name alone
    would block every campaign whose market was checked and found fine."""
    cleared = (
        ScoreFactor(
            code="market_reachability",
            label="What the campaign's page shows: CLEARED",
            impact=ScoreImpact.DISCLOSURE,
            detail="cleared",
        ),
    )
    card = engine.score_campaign(_inputs(score=_score(factors=cleared)))
    assert "MARKET_UNREACHABLE" not in {b.code for b in card.blockers}


def test_an_unsatisfiable_condition_rejects_and_a_remediable_one_parks() -> None:
    bounded = EligibilitySnapshot(
        verdict=Verdict.REVIEW_REQUIRED,
        reason="None of the 1 account(s) meet the brief's requirements.",
        rejected_accounts=1,
        remedy=Remedy.NEW_CHANNEL,
        remedy_actionable=True,
    )
    card = engine.score_campaign(_inputs(eligibility=bounded))
    assert card.recommendation is Recommendation.REVIEW
    codes = {b.code for b in card.blockers}
    assert "CONDITION_UNSATISFIED" in codes
    # Assessed, and none qualified. Not the same statement as NOT_ASSESSED,
    # and a card carrying both read as a contradiction in the first dry run.
    assert "NOT_ASSESSED" not in codes


def test_an_account_inventory_nobody_checked_is_not_assessed_rather_than_failed() -> None:
    """Zero accounts examined is the only honest source of NOT_ASSESSED.

    ``no_eligible_accounts`` is the other case and was mapped here by mistake
    until a dry-run card printed ``NOT_ASSESSED`` beside ``remedy NEW_CHANNEL
    is a bounded job`` - which cannot both be true of one campaign.
    """
    card = engine.score_campaign(_inputs(eligibility=EligibilitySnapshot()))
    assert "NOT_ASSESSED" in {b.code for b in card.blockers}
    executability = next(d for d in card.dimensions if d.code == "D4")
    assert executability.anchored


# =============================================================================
# The approve gate, all eight conditions
# =============================================================================


def test_a_clean_campaign_with_nothing_outstanding_is_approved() -> None:
    """The control case. Without it, every assertion above would pass on a
    formula that simply never approves anything."""
    card = engine.score_campaign(
        _inputs(
            score=_score(break_even_views=8, brief_minimum_views=900),
            spec_from_clean_text=True,
        )
    )
    assert card.recommendation is Recommendation.APPROVE
    assert not card.blockers
    assert card.score >= engine.APPROVE_SCORE
    assert card.confidence >= engine.APPROVE_CONFIDENCE


def test_the_confidence_floor_is_belt_and_braces_rather_than_a_live_constraint() -> None:
    """Worth stating because it was not obvious until the numbers were run.

    The four CONFIDENCE components a blocker-free campaign *must* have -
    coverage, an authoritative ethical verdict, a quantified payout and an
    assessed eligibility - already total 70. So ``CONFIDENCE < 60`` cannot
    co-occur with an empty blocker list, and the floor never decides anything
    on its own today.

    It stays, for two reasons: the weights are the operator's to move, and the
    day one of those four drops below 10 the floor becomes the thing that
    stops an approval nobody meant to allow. Asserted rather than deleted so
    that a change to the weights fails here and gets thought about.
    """
    mandatory = {"coverage", "ethics", "payout_quantified", "eligibility_assessed"}
    floor = sum(w for code, _, w in engine.CONFIDENCE_WEIGHTS if code in mandatory)
    assert floor >= engine.APPROVE_CONFIDENCE

    # And the thin-evidence campaign it was written for: unknown saturation,
    # no observations. It is approvable, and correctly so - `UNKNOWN`
    # saturation is not a blocker, only `HIGH` is, which is
    # `SaturationLevel.blocks_automatic_recommendation`'s own rule.
    card = engine.score_campaign(
        _inputs(
            score=_score(
                break_even_views=3,
                saturation=SaturationLevel.UNKNOWN,
                observation_count=0,
                confidence=ConfidenceLevel.NO_DATA,
            )
        )
    )
    assert card.confidence == 70
    assert next(d for d in card.dimensions if d.code == "D3").anchored
    assert card.recommendation is Recommendation.APPROVE


def test_a_blocked_risk_assessment_parks_the_campaign() -> None:
    card = engine.score_campaign(_inputs(risk=RiskLevel.BLOCKED))
    assert "RISK_BLOCKED" in {b.code for b in card.blockers}
    assert next(d for d in card.dimensions if d.code == "D5").score == 0


# =============================================================================
# Replay and shape
# =============================================================================


def test_the_same_inputs_give_the_same_integer() -> None:
    inputs = _inputs()
    first = engine.score_campaign(inputs)
    second = engine.score_campaign(inputs)
    assert first.payload() == second.payload()


def test_the_payload_carries_no_float() -> None:
    """``CampaignScore.payload`` states the rule: a float is a number that
    cannot be reproduced from the inputs, and a decision record may not contain
    one. It binds harder here - this is the number somebody presses a button
    on."""

    def walk(value: object) -> None:
        assert not isinstance(value, float), value
        if isinstance(value, dict):
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(engine.score_campaign(_inputs()).payload())


def test_the_card_names_both_the_formula_and_the_policy_it_weighed() -> None:
    card = engine.score_campaign(_inputs())
    assert card.formula_version
    assert card.policy_version == "3.0"


def test_the_raw_score_is_the_weighted_sum_of_the_dimensions() -> None:
    card = engine.score_campaign(_inputs())
    assert card.raw == sum(d.score * d.weight for d in card.dimensions) // 100


def test_three_payout_factors_raise_one_blocker_not_three() -> None:
    factors = tuple(
        ScoreFactor(code=code, label=code, impact=ScoreImpact.REFUSAL, detail=code)
        for code in ("payout_unquantified", "payout_rate_zero", "payout_tiered_never_covers_cost")
    )
    card = engine.score_campaign(_inputs(score=_score(factors=factors)))
    codes = [b.code for b in card.blockers]
    assert codes.count("PAYOUT_UNQUANTIFIED") == 1


def test_rejections_are_listed_before_the_things_that_merely_park() -> None:
    refused = EthicsSnapshot(verdict=Verdict.REJECT, authoritative=True, categories=("gambling",))
    card = engine.score_campaign(_with_unread_doc(ethics=refused))
    assert card.blockers[0].kind is BlockerKind.REJECT


# =============================================================================
# Clarity, and the switch the operator asked for
# =============================================================================


def test_the_clause_penalty_is_off_until_the_extraction_is_fixed() -> None:
    """``unparsed_clauses`` on the live base is 58 copies of "Payment paypal"
    and a quantity of navigation. Charging for it would score a bad scrape as
    a vague brief, so it ships off - and the dimension says so in its notes."""
    off = dim.clarity(_score(), EffectiveRules(spec=_spec()), 9, clause_penalty_enabled=False)
    on = dim.clarity(_score(), EffectiveRules(spec=_spec()), 9, clause_penalty_enabled=True)
    assert off.score > on.score
    assert any("not charged" in note for note in off.notes)


def test_the_clause_penalty_stops_counting_past_six_clauses() -> None:
    six = dim.clarity(_score(), EffectiveRules(spec=_spec()), 6, clause_penalty_enabled=True)
    fifteen = dim.clarity(_score(), EffectiveRules(spec=_spec()), 15, clause_penalty_enabled=True)
    assert six.score == fifteen.score


def test_a_parked_clause_list_still_blocks_even_with_the_penalty_off() -> None:
    """Two different statements. "A human must look" is true today whatever
    the clause quality; "this campaign is worse" is not justified yet."""
    card = engine.score_campaign(_inputs(unparsed_clauses=4))
    assert "SPEC_INCOMPLETE" in {b.code for b in card.blockers}


def test_an_unread_corpus_costs_clarity_as_well_as_confidence() -> None:
    read = dim.clarity(_score(), EffectiveRules(spec=_spec()), 0, clause_penalty_enabled=False)
    unread = dim.clarity(
        _score(),
        EffectiveRules(
            spec=_spec(),
            rulesets=(
                ExternalRuleset(
                    source_id="rs_1",
                    label="Google Docs",
                    kind=RulesetKind.DOC,
                    state=RulesetState.REFERENCED,
                    mandatory=True,
                    detected_by="test",
                ),
            ),
        ),
        0,
        clause_penalty_enabled=False,
    )
    assert read.score - unread.score == 15


def test_restrictions_no_brief_ever_states_are_not_counted_as_vagueness() -> None:
    """``allowed_content_types`` is filled on 0 of 185 briefs, ``countries`` on
    7%, ``required_hashtags`` on 5%. A flat ratio over the schema would charge
    every campaign for a property of the market. Only eight decision-relevant
    entries are counted, and these are not among them."""
    counted = {key for key, _ in dim._CLARITY_WEIGHTS}
    assert "countries" not in counted
    assert "required_hashtags" not in counted
    assert "min_followers" not in counted


def test_a_stated_but_unreadable_end_date_does_not_count_as_a_known_date() -> None:
    """22 ``deadline_unparseable`` against 21 briefs that state an end date at
    all - which is why presence is not the question."""
    spec = _spec(publication=PublicationRules(allowed_platforms=("tiktok",), ends_at="2026-09-30"))
    unreadable = _score(
        factors=(
            ScoreFactor(
                code="deadline_unparseable",
                label="unreadable",
                impact=ScoreImpact.DISCLOSURE,
                detail="'2026-09-30' is not an ISO-8601 instant",
            ),
        )
    )
    assert not dim._end_date_readable(unreadable, spec)


def test_neither_a_rights_grant_nor_a_modification_policy_costs_compliance() -> None:
    """``rights_grant`` is filled on 1 brief of 185 and ``modification_policy``
    on 4%. Saying nothing about either is the normal case and it is still a
    cost: it is the absence of a *permission*, which is the one kind of silence
    ``RulesSpec`` refuses to read as consent."""
    plain = dim.compliance(_score(), EffectiveRules(spec=_spec()), _clean_ethics(), None)
    assert plain.score == 90
    assert any("-10" in note for note in plain.notes)


@pytest.mark.parametrize(
    ("break_even", "expected"),
    [(3, 100), (18, 90), (35, 80), (99, 70), (240, 60), (480, 50), (900, 40), (4_000, 25)],
)
def test_the_profitability_ladder_reads_in_a_trace(break_even: int, expected: int) -> None:
    assert dim.profitability(_score(break_even_views=break_even)).score == expected


def test_a_measured_positive_upside_is_the_one_bonus_in_the_formula() -> None:
    plain = dim.profitability(_score(break_even_views=35))
    measured = dim.profitability(
        _score(break_even_views=35, expected_value=Money(Decimal("0.40"), "USD"))
    )
    assert measured.score - plain.score == 10


def test_an_unmeasured_upside_earns_no_bonus_rather_than_a_small_one() -> None:
    plain = dim.profitability(_score(break_even_views=35))
    negative = dim.profitability(
        _score(break_even_views=35, expected_value=Money(Decimal("-0.02"), "USD"))
    )
    assert negative.score == plain.score


def test_the_four_live_viable_campaigns_come_out_in_a_defensible_order() -> None:
    """All four are ``VIABLE`` today and indistinguishable. Measured figures
    from the live base on 2026-10-03.

    The point of the assertion is the *last* line: AiXFunded pays 6.00 USD per
    thousand views against REN.Y.C's 1.00 and breaks even at 3 views against
    18, and it must still rank lower - its pool is unpublished, its upside
    unmeasured. An excellent rate does not buy a rank.
    """
    renyc = engine.score_campaign(
        _inputs(
            score=_score(break_even_views=18, brief_minimum_views=1_000),
            spec_from_clean_text=True,
        )
    )
    aixfunded = engine.score_campaign(
        _inputs(
            score=_score(
                break_even_views=3,
                brief_minimum_views=2_000,
                revenue_per_unit=Money(Decimal("6.00"), "USD"),
                saturation=SaturationLevel.UNKNOWN,
                observation_count=0,
                confidence=ConfidenceLevel.NO_DATA,
            ),
            unparsed_clauses=15,
        )
    )
    assert renyc.score > aixfunded.score


def test_an_economic_blocker_reads_as_a_sentence_and_still_carries_its_code() -> None:
    """The card prints ``Blocker.detail``, so that string is operator-facing.

    It used to be composed as "Economic factor no_eligible_accounts fired.",
    which is an identifier wearing a full stop - found on the served board on
    2026-10-04, on a real row, once the decision block started drawing it. Every
    ``ScoreFactor`` already has a human label, so there was never anything to
    invent.

    The code stays, after the sentence rather than instead of it: it is what an
    operator greps the logs and the policy YAML for.
    """
    factors = (
        ScoreFactor(
            code="no_eligible_accounts",
            label="No eligible account is available to post",
            impact=ScoreImpact.REFUSAL,
            detail="a discrepancy worth a human's attention",
        ),
    )
    card = engine.score_campaign(_inputs(score=_score(factors=factors)))

    blocker = next(b for b in card.blockers if b.code == "CONDITION_UNSATISFIED")
    assert blocker.detail.startswith("No eligible account is available to post")
    assert "no_eligible_accounts" in blocker.detail
    assert "Economic factor" not in blocker.detail
