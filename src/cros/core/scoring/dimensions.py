"""The six dimensions, as integer ladders over typed fields.

Ladders rather than curves, and that is not laziness. A ladder is reproducible
from the inputs with no floating-point arithmetic, it reads in a trace
(*"break-even 18 -> band <=25 -> 90"*), and an operator who disagrees with a
band can move one number without re-deriving a formula.

Every dimension has an **anchor**: where it lands when its input is unknown.
Every anchor is below the midpoint, because an absent fact is not a favourable
one - ``RulesSpec``'s own rule, carried into arithmetic. ``SaturationLevel``
states the strong form of it: *"UNKNOWN deliberately has no rank… so 'we do not
know' can never be aggregated away as 'fine'."* D3's anchor is 30, which is
below ``MEDIUM``'s 60, for exactly that reason.
"""

from __future__ import annotations

from decimal import Decimal
from enum import StrEnum
from typing import Final

from cros.core.domain.enums import (
    ConfidenceLevel,
    RiskLevel,
    SaturationLevel,
    Verdict,
)
from cros.core.domain.rules_spec import ModificationPolicy, PayoutModel, RulesSpec
from cros.core.economics.models import CampaignScore, ScoreImpact
from cros.core.scoring.factors import FactorEffect, rule_for
from cros.core.scoring.models import (
    Condition,
    ConditionState,
    DimensionScore,
    EffectiveRules,
    EligibilitySnapshot,
    EthicsSnapshot,
)

#: Weight per dimension, summing to 100. D1+D2 are half the score because the
#: question is "is this clip worth making", and its two halves are what it pays
#: and how many views that needs. D5 is only 10 because ethics acts as a veto
#: rather than as points - one does not represent "forbidden" as minus ten.
WEIGHTS: Final[dict[str, int]] = {
    "D1": 28,
    "D2": 22,
    "D3": 14,
    "D4": 16,
    "D5": 10,
    "D6": 10,
}

LABELS: Final[dict[str, str]] = {
    "D1": "Profitability",
    "D2": "Reachability",
    "D3": "Competition and pool",
    "D4": "Executability",
    "D5": "Compliance",
    "D6": "Brief clarity",
}

#: Where a dimension lands when its input is simply not known.
ANCHORS: Final[dict[str, int]] = {
    "D1": 20,
    "D2": 25,
    "D3": 30,
    "D4": 30,
    "D5": 25,
    "D6": 0,
}

#: D1 reads ``break_even_views``: the views at which one clip's revenue covers
#: its cost. Lower is better, and the bands are roughly logarithmic because the
#: difference between 10 and 25 views matters and the difference between 20,000
#: and 25,000 does not.
_BREAK_EVEN_BANDS: Final[tuple[tuple[int, int], ...]] = (
    (10, 100),
    (25, 90),
    (50, 80),
    (100, 70),
    (250, 60),
    (500, 50),
    (1_000, 40),
    (5_000, 25),
    (25_000, 10),
)

#: D2 reads ``required_views``: the harder of break-even and the brief's own
#: floor. This is what a clip must actually reach to be worth having made.
_REQUIRED_VIEWS_BANDS: Final[tuple[tuple[int, int], ...]] = (
    (1_000, 100),
    (2_500, 85),
    (5_000, 75),
    (10_000, 60),
    (25_000, 45),
    (50_000, 30),
    (150_000, 15),
)

#: D3 reads ``saturation``. ``UNKNOWN`` is absent on purpose: it routes to the
#: anchor rather than to a rank, which is the whole point of the enum's
#: docstring.
_SATURATION_SCORES: Final[dict[SaturationLevel, int]] = {
    SaturationLevel.LOW: 100,
    SaturationLevel.MEDIUM: 60,
    SaturationLevel.HIGH: 10,
}


def _band(value: int, bands: tuple[tuple[int, int], ...], floor: int) -> int:
    for ceiling, score in bands:
        if value <= ceiling:
            return score
    return floor


class Family(StrEnum):
    """The constraint families a campaign can impose on who may run it.

    Eight of these already have a deterministic checker in
    ``eligibility/engine.py::_brief_failure`` - platform, followers either way,
    account age, engagement, country, language, niche. That function is not
    reimplemented here and must not be: this module reads the verdict it
    produced. What is added is the *third* answer it cannot give, because it
    reads a ``RulesSpec`` and not a corpus: **the condition exists and we have
    not read the document that states it.**
    """

    PLATFORMS = "platforms"
    COUNTRIES = "countries"
    LANGUAGES = "languages"
    NICHES = "niches"
    MIN_FOLLOWERS = "min_followers"
    MAX_FOLLOWERS = "max_followers"
    ACCOUNT_AGE = "account_age"
    ENGAGEMENT = "engagement"
    CONTENT_REQUIRED = "content_required"
    CONTENT_FORBIDDEN = "content_forbidden"


def _stated(spec: RulesSpec, family: Family) -> bool:
    """Whether the main brief states anything in this family."""
    audience = spec.audience
    content = spec.content
    if family is Family.PLATFORMS:
        return bool(spec.publication.allowed_platforms)
    if family is Family.COUNTRIES:
        return bool(audience.countries)
    if family is Family.LANGUAGES:
        return bool(audience.languages)
    if family is Family.NICHES:
        return bool(audience.niches)
    if family is Family.MIN_FOLLOWERS:
        return audience.min_followers is not None
    if family is Family.MAX_FOLLOWERS:
        return audience.max_followers is not None
    if family is Family.ACCOUNT_AGE:
        return audience.min_account_age_days is not None
    if family is Family.ENGAGEMENT:
        return audience.min_engagement_rate is not None
    if family is Family.CONTENT_REQUIRED:
        return bool(
            content.required_cta
            or content.required_hashtags
            or content.required_mentions
            or content.required_disclosure
        )
    return bool(content.forbidden_content)


#: The families ``_brief_failure`` actually tests an account against. The two
#: content families are not in it: a required hashtag is honoured at production
#: time (``edit_tasks``, ``publish_tasks``) and nothing checks before approval
#: whether we *could* honour it. So they are reported as feasible-by-pipeline
#: with a note, never as checked.
_CHECKED_BY_ELIGIBILITY: Final[frozenset[Family]] = frozenset(
    {
        Family.PLATFORMS,
        Family.COUNTRIES,
        Family.LANGUAGES,
        Family.NICHES,
        Family.MIN_FOLLOWERS,
        Family.MAX_FOLLOWERS,
        Family.ACCOUNT_AGE,
        Family.ENGAGEMENT,
    }
)


def conditions_of(
    rules: EffectiveRules,
    eligibility: EligibilitySnapshot | None,
) -> tuple[Condition, ...]:
    """Every applicable condition, its state, and where it came from.

    **The rule that matters is the last branch.** A family the brief says
    nothing about is ``NOT_APPLICABLE`` *only when there is no unread mandatory
    ruleset*. With one outstanding, the same silence becomes
    ``UNKNOWN_MANDATORY``: the campaign may well impose a country restriction,
    and the document that would say so has not been read. Treating that as "no
    restriction" is the precise failure the operator named - *surtout pas
    "absence = permission"*.
    """
    unread = rules.unread_mandatory
    out: list[Condition] = []
    for family in Family:
        stated = _stated(rules.spec, family)
        source = rules.provenance.get(family.value, "brief")
        if not stated:
            if unread:
                names = ", ".join(r.label for r in unread[:3])
                out.append(
                    Condition(
                        family=family.value,
                        state=ConditionState.UNKNOWN_MANDATORY,
                        detail=(
                            f"The brief states nothing here and {len(unread)} governing "
                            f"document(s) are unread ({names})."
                        ),
                        source_id=unread[0].source_id,
                    )
                )
            else:
                out.append(
                    Condition(
                        family=family.value,
                        state=ConditionState.NOT_APPLICABLE,
                        detail="The brief imposes nothing here and no ruleset is outstanding.",
                    )
                )
            continue

        if family not in _CHECKED_BY_ELIGIBILITY:
            out.append(
                Condition(
                    family=family.value,
                    state=ConditionState.SATISFIED,
                    detail=(
                        "Stated, and honoured at production time; nothing checks before "
                        "approval that it can be honoured."
                    ),
                    source_id=source,
                )
            )
            continue

        if eligibility is None or not eligibility.assessed:
            out.append(
                Condition(
                    family=family.value,
                    state=ConditionState.UNKNOWN_MANDATORY,
                    detail="Stated by the brief and never checked against any account.",
                    source_id=source,
                )
            )
        elif eligibility.verdict is Verdict.APPROVE:
            out.append(
                Condition(
                    family=family.value,
                    state=ConditionState.SATISFIED,
                    detail="An account on file meets it.",
                    source_id=source,
                )
            )
        else:
            out.append(
                Condition(
                    family=family.value,
                    state=ConditionState.UNSATISFIED,
                    detail=eligibility.reason,
                    source_id=source,
                    remediable=eligibility.remedy_actionable,
                )
            )
    return tuple(out)


def _penalties(score: CampaignScore | None, dimension: str) -> tuple[int, list[str]]:
    """Points this dimension loses to graded factors, and what to say about it."""
    if score is None:
        return 0, []
    total = 0
    notes: list[str] = []
    for factor in score.factors:
        rule = rule_for(factor.code)
        if rule.dimension != dimension or rule.effect is not FactorEffect.PENALTY:
            continue
        total += rule.penalty
        notes.append(f"-{rule.penalty} {factor.code}")
    return total, notes


def profitability(score: CampaignScore | None) -> DimensionScore:
    """D1 - what one clip earns against what it costs to make."""
    notes: list[str] = []
    anchored = False
    if score is None or score.break_even_views is None:
        base = ANCHORS["D1"]
        anchored = True
        notes.append("break_even_views is unknown, so the anchor applies")
    else:
        base = _band(score.break_even_views, _BREAK_EVEN_BANDS, 0)
        notes.append(f"break_even_views={score.break_even_views}")
        # The one place a measured observation, rather than arithmetic on the
        # brief, moves a sub-score. Withheld when the upside is unmeasured,
        # which `expected_value_unmeasured` reports 27 times on the live base.
        value = score.expected_value
        if value is not None and value.amount > Decimal(0):
            base = min(100, base + 10)
            notes.append("+10 measured positive expected value")
    if score is not None and score.payout_model is PayoutModel.UNKNOWN:
        base = min(base, ANCHORS["D1"])
        anchored = True
        notes.append("payout model unknown, so the anchor caps it")
    penalty, more = _penalties(score, "D1")
    notes.extend(more)
    return DimensionScore(
        code="D1",
        label=LABELS["D1"],
        weight=WEIGHTS["D1"],
        score=max(0, base - penalty),
        anchored=anchored,
        notes=tuple(notes),
    )


def reachability(score: CampaignScore | None) -> DimensionScore:
    """D2 - how many views a clip must reach before it is worth having made.

    ``required_views_above_ceiling`` does **not** zero this and does not
    reject: the ladder already distinguishes 100,000 views from 625,000,000,
    both of which are on the live base, and the blocker it raises asks the
    operator rather than refusing for them.
    """
    notes: list[str] = []
    anchored = False
    if score is None or score.required_views is None:
        base = ANCHORS["D2"]
        anchored = True
        notes.append("required_views is unknown, so the anchor applies")
    else:
        base = _band(score.required_views, _REQUIRED_VIEWS_BANDS, 5)
        notes.append(f"required_views={score.required_views} ({score.binding_floor} binds)")
        if score.observation_count > 0 and score.confidence is not ConfidenceLevel.NO_DATA:
            notes.append(f"{score.observation_count} past observation(s) on file")
    penalty, more = _penalties(score, "D2")
    notes.extend(more)
    return DimensionScore(
        code="D2",
        label=LABELS["D2"],
        weight=WEIGHTS["D2"],
        score=max(0, base - penalty),
        anchored=anchored,
        notes=tuple(notes),
    )


def competition(score: CampaignScore | None) -> DimensionScore:
    """D3 - how contested the pool is, and how many posts we could make."""
    notes: list[str] = []
    anchored = False
    level = SaturationLevel.UNKNOWN if score is None else score.saturation
    known = _SATURATION_SCORES.get(level)
    if known is None:
        base = ANCHORS["D3"]
        anchored = True
        notes.append("saturation is UNKNOWN - the anchor applies, and it sits below MEDIUM")
    else:
        base = known
        notes.append(f"saturation={level.value}")
    if score is not None and score.capacity_posts is not None:
        notes.append(f"capacity={score.capacity_posts} post(s)")
    penalty, more = _penalties(score, "D3")
    notes.extend(more)
    return DimensionScore(
        code="D3",
        label=LABELS["D3"],
        weight=WEIGHTS["D3"],
        score=max(0, base - penalty),
        anchored=anchored,
        notes=tuple(notes),
    )


def executability(
    score: CampaignScore | None,
    rules: EffectiveRules,
    conditions: tuple[Condition, ...],
    eligibility: EligibilitySnapshot | None,
) -> DimensionScore:
    """D4 - can we actually run this campaign, under all of its conditions.

    Two bases, and the lower wins. The **eligibility base** is what the
    existing engine concluded about the accounts on file; the **condition
    base** is the fraction of applicable conditions that are known and
    satisfied, capped at the anchor when any one of them is unknown.

    Taking the minimum rather than averaging is deliberate: a campaign we are
    eligible for whose country rule is unread is not "half fine".
    """
    notes: list[str] = []
    anchored = False

    if eligibility is None or not eligibility.assessed:
        eligibility_base = ANCHORS["D4"]
        anchored = True
        notes.append("eligibility was never assessed against an account, so the anchor applies")
    elif eligibility.verdict is Verdict.APPROVE:
        eligibility_base = 100
        notes.append(f"{eligibility.eligible_accounts} account(s) meet the brief")
    elif eligibility.verdict is Verdict.REJECT:
        eligibility_base = 0
        notes.append("no account qualifies and no remedy is actionable")
    elif not eligibility.remedy_actionable:
        eligibility_base = 15
        label = "unnamed" if eligibility.remedy is None else eligibility.remedy.value
        notes.append(f"remedy {label} is a wait, not a job")
    else:
        eligibility_base = 45
        label = "unnamed" if eligibility.remedy is None else eligibility.remedy.value
        notes.append(f"remedy {label} is a bounded job")

    applicable = [c for c in conditions if c.state is not ConditionState.NOT_APPLICABLE]
    unknown = [c for c in applicable if c.state is ConditionState.UNKNOWN_MANDATORY]
    if not applicable:
        condition_base = 100
        notes.append("no condition applies")
    elif unknown:
        condition_base = ANCHORS["D4"]
        anchored = True
        notes.append(f"{len(unknown)} applicable condition(s) unknown - the anchor caps it")
    else:
        satisfied = sum(1 for c in applicable if c.state is ConditionState.SATISFIED)
        condition_base = 100 * satisfied // len(applicable)
        notes.append(f"{satisfied}/{len(applicable)} applicable condition(s) satisfied")

    if rules.conflicts:
        notes.append(f"{len(rules.conflicts)} conflict(s), resolved to the stricter value")

    penalty, more = _penalties(score, "D4")
    notes.extend(more)
    return DimensionScore(
        code="D4",
        label=LABELS["D4"],
        weight=WEIGHTS["D4"],
        score=max(0, min(eligibility_base, condition_base) - penalty),
        anchored=anchored,
        notes=tuple(notes),
    )


def compliance(
    score: CampaignScore | None,
    rules: EffectiveRules,
    ethics: EthicsSnapshot,
    risk: RiskLevel | None,
) -> DimensionScore:
    """D5 - ethics, rights, and the law. Never adds points; subtracts or vetoes."""
    notes: list[str] = []
    anchored = False
    if ethics.verdict is None or not ethics.authoritative:
        base = ANCHORS["D5"]
        anchored = True
        notes.append(
            "no authoritative ethical verdict on file"
            if ethics.verdict is None
            else "the recorded verdict is not reusable (the provider did not answer)"
        )
    elif ethics.verdict is Verdict.APPROVE:
        base = 100
        notes.append("ethical gate: APPROVE")
    elif ethics.verdict is Verdict.REJECT:
        base = 0
        notes.append("ethical gate: REJECT")
    elif ethics.findings_open:
        base = 30
        notes.append(f"{len(ethics.categories)} ethical finding(s) open")
    else:
        base = 80
        notes.append(f"{len(ethics.cleared)} finding(s) released by the operator")

    if risk is RiskLevel.HIGH:
        base = max(0, base - 30)
        notes.append("-30 risk HIGH")
    elif risk is RiskLevel.BLOCKED:
        base = 0
        notes.append("risk BLOCKED")

    spec = rules.spec
    if spec.content.modification_policy is ModificationPolicy.UNKNOWN and spec.rights_grant is None:
        base = max(0, base - 10)
        notes.append("-10 neither a rights grant nor a modification policy is stated")

    penalty, more = _penalties(score, "D5")
    notes.extend(more)
    return DimensionScore(
        code="D5",
        label=LABELS["D5"],
        weight=WEIGHTS["D5"],
        score=max(0, base - penalty),
        anchored=anchored,
        notes=tuple(notes),
    )


#: D6's decision-relevant subset, weighted, summing to 100. Built from the fill
#: rates measured on the live base on 2026-10-03 rather than from the schema:
#: ``allowed_content_types`` is filled on 0 of 185 briefs, ``min_followers`` on
#: 0, ``countries`` on 7%. A flat ratio over all 25 fields would give every
#: campaign a terrible clarity score for a property of the market rather than a
#: defect of the campaign, which is why only these eight are counted - and why
#: restrictions nobody states (hashtags, countries, duration) are absent from
#: the list entirely. Their silence genuinely means "no restriction".
_CLARITY_WEIGHTS: Final[tuple[tuple[str, int], ...]] = (
    ("payout_model", 18),
    ("payout_rate", 18),
    ("ruleset_coverage", 15),
    ("platforms", 14),
    ("view_floor", 13),
    ("pool_total", 9),
    ("end_date", 7),
    ("modification_or_types", 6),
)

#: Clauses past this add no new fact: beyond six, what is known is "we do not
#: know what else this brief asks", and that is already said.
_CLAUSE_CAP: Final[int] = 6
_CLAUSE_PENALTY: Final[int] = 5


def clarity(
    score: CampaignScore | None,
    rules: EffectiveRules,
    unparsed_clauses: int,
    *,
    clause_penalty_enabled: bool,
) -> DimensionScore:
    """D6 - how much of this brief we can actually read.

    ``clause_penalty_enabled`` is the operator's switch, and it exists because
    of a measured fact rather than a preference: ``unparsed_clauses`` on the
    live base is 58 copies of ``Payment paypal``, 35 of ``Min Views 100,000``
    and a quantity of site navigation. Until the extraction work lands, this
    penalty would punish a bad scrape rather than a vague brief, so it ships
    off and the dimension says so.
    """
    spec = rules.spec
    present: dict[str, bool] = {
        "payout_model": spec.payout.model_type is not PayoutModel.UNKNOWN,
        "payout_rate": spec.payout.rate is not None,
        "ruleset_coverage": rules.coverage == 100,
        "platforms": bool(spec.publication.allowed_platforms),
        "view_floor": score is not None and score.brief_minimum_views is not None,
        "pool_total": score is not None and score.saturation is not SaturationLevel.UNKNOWN,
        "end_date": _end_date_readable(score, spec),
        "modification_or_types": (
            spec.content.modification_policy is not ModificationPolicy.UNKNOWN
            or bool(spec.content.allowed_content_types)
        ),
    }
    base = sum(weight for key, weight in _CLARITY_WEIGHTS if present[key])
    notes = [f"{key}={'yes' if present[key] else 'no'}" for key, _ in _CLARITY_WEIGHTS]

    if clause_penalty_enabled and unparsed_clauses:
        charged = min(unparsed_clauses, _CLAUSE_CAP)
        base = max(0, base - _CLAUSE_PENALTY * charged)
        notes.append(f"-{_CLAUSE_PENALTY * charged} for {unparsed_clauses} unparsed clause(s)")
    elif unparsed_clauses:
        notes.append(
            f"{unparsed_clauses} unparsed clause(s), not charged - the extraction is known bad"
        )

    penalty, more = _penalties(score, "D6")
    notes.extend(more)
    return DimensionScore(
        code="D6",
        label=LABELS["D6"],
        weight=WEIGHTS["D6"],
        score=max(0, base - penalty),
        notes=tuple(notes),
    )


def _end_date_readable(score: CampaignScore | None, spec: RulesSpec) -> bool:
    """An end date the engine could read as a date, not merely a string.

    ``publication.ends_at`` is deliberately text in ``RulesSpec`` - "a
    half-understood date never becomes a silently wrong deadline" - so its
    presence is not the question. ``deadline_unparseable`` fired 22 times on
    the live base against 21 briefs that state an end date at all, which is
    the whole reason this is a separate predicate.
    """
    if not spec.publication.ends_at:
        return False
    if score is None:
        return False
    unreadable = {
        f.code
        for f in score.factors
        if f.code in {"deadline_unparseable", "campaign_horizon_unstated"}
    }
    return not unreadable


def blocking_factors(score: CampaignScore | None) -> tuple[tuple[str, str, str, str], ...]:
    """``(factor code, blocker code, kind, label)`` for every factor that blocks.

    The **label** is carried out with the code because the card prints a sentence
    and the factor already has one - "No eligible account is available to post".
    Composing ``f"Economic factor {code} fired."`` instead put a code in sentence
    costume in front of the operator, which is the thing this project corrects
    rather than ships: an absent rate is words, not a zero, and a blocker is a
    reason, not an identifier.

    ``market_reachability`` is the one code whose effect depends on its impact
    as well as its name: the engine emits it as a ``REFUSAL`` when the page
    says the campaign is unreachable and as a ``DISCLOSURE`` when it is
    cleared. Reading the name alone would block every campaign whose market was
    checked and found fine.
    """
    if score is None:
        return ()
    out: list[tuple[str, str, str, str]] = []
    for factor in score.factors:
        rule = rule_for(factor.code)
        if rule.effect is FactorEffect.BLOCK_REJECT:
            out.append((factor.code, rule.blocker, "REJECT", factor.label))
        elif rule.effect is FactorEffect.BLOCK_REVIEW:
            if factor.impact is ScoreImpact.DISCLOSURE:
                continue
            out.append((factor.code, rule.blocker, "REVIEW", factor.label))
    return tuple(out)
