"""From evidence to one integer, a recommendation, and a list of blockers.

**The shape of the answer, and why it is three values and not one.** A single
number has to choose between two different questions - *how good is this
campaign* and *how much do we know about it* - and whichever it chooses it
answers the other one wrongly. So:

* ``SCORE`` is how good the campaign is **if** its conditions are executable.
* ``CONFIDENCE`` is how much of the evidence base actually existed.
* ``COVERAGE`` is whether the applicable ruleset is known at all.

A campaign reading ``SCORE 94 / CONFIDENCE 82 / COVERAGE 0%`` is ``REVIEW``,
and that is three facts an operator can act on. Collapsing it to ``20/100``
would assert that the economics are bad, which is false: they are excellent and
we have not read the rules.

**How missing data is stopped from inflating a score**, in three independent
layers, because one is not enough:

1. every unknown input lands on its dimension's **anchor**, always below the
   midpoint - see ``dimensions.ANCHORS``;
2. **D6** charges for vagueness directly;
3. **shrinkage** pulls the whole score toward :data:`ANCHOR` in proportion to
   what is unknown.

Shrinkage rather than a cap, and this is the one piece of arithmetic worth
defending. A cap at ``50 + CONFIDENCE/2`` would tie every sparsely-documented
campaign at the same value and destroy the ranking the score exists to provide.
Shrinkage is strictly monotone in ``raw`` at fixed confidence, so campaigns we
know equally little about keep their exact order, while across confidences a
well-documented mediocre campaign overtakes a flattering unknown one:

    raw 90, confidence 30 -> 67
    raw 75, confidence 90 -> 73

**Integers only.** ``CampaignScore.payload`` states the rule and it binds here
with more force, because this number is what somebody presses a button on.
Floor division throughout, which rounds a sub-anchor score further down - the
conservative direction, and deliberate.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Final

from cros.core.domain.enums import ConfidenceLevel, RiskLevel, SaturationLevel, Verdict
from cros.core.economics.models import CampaignScore
from cros.core.scoring import dimensions as dim
from cros.core.scoring.models import (
    Blocker,
    BlockerKind,
    Condition,
    ConditionState,
    ConfidencePart,
    EffectiveRules,
    EligibilitySnapshot,
    EthicsSnapshot,
    Recommendation,
    RulesetKind,
    ScoreCard,
)

#: Where a campaign we know nothing about lands. Not 0: zero is a claim that
#: the campaign is bad, and "we have not looked" is not that claim. Not 50
#: either, which would make ignorance average.
ANCHOR: Final[int] = 35

#: The floor of the shrinkage coefficient, as a percentage. At CONFIDENCE 0 a
#: score keeps 40% of its distance from the anchor - enough to rank the unknown
#: among themselves, little enough that it cannot reach APPROVE.
SHRINK_FLOOR: Final[int] = 40

#: Thresholds for APPROVE. Both must hold, and neither is sufficient: a score
#: of 94 that we are not confident in is not an approval, and a confident 60 is
#: not one either.
APPROVE_SCORE: Final[int] = 70
APPROVE_CONFIDENCE: Final[int] = 60

#: CONFIDENCE's components and their weights, summing to 100. ``coverage`` is
#: the heaviest because it is the only one that answers "do we know what this
#: campaign even requires of us".
CONFIDENCE_WEIGHTS: Final[tuple[tuple[str, str, int], ...]] = (
    ("coverage", "The applicable ruleset is known", 20),
    ("ethics", "An authoritative ethical verdict is on file", 20),
    ("payout_quantified", "The payout can be priced", 15),
    ("eligibility_assessed", "Eligibility was checked against at least one account", 15),
    ("observations", "At least one comparable post has been observed", 12),
    ("saturation_known", "The pool's saturation is known", 8),
    ("history_strength", "The view history is MEDIUM or HIGH confidence", 7),
    ("clean_text", "The spec was parsed from page content rather than whole-page text", 3),
)

#: The states of a mandatory ruleset that are not merely "not yet read" but
#: "nothing to read over HTTP". A Discord invitation is the case: calling it
#: UNREACHABLE would imply a retry might help.
_UNSUPPORTED_KINDS: Final[frozenset[RulesetKind]] = frozenset({RulesetKind.CHAT})


@dataclass(frozen=True, slots=True)
class ScoreInputs:
    """Everything the formula reads. Nothing is fetched and nothing is written.

    Assembled by a caller that has the database; the scoring itself is pure, so
    it can be replayed from a stored card and asserted against.
    """

    campaign_id: uuid.UUID
    rules: EffectiveRules
    score: CampaignScore | None = None
    eligibility: EligibilitySnapshot | None = None
    #: ``default_factory`` rather than a call in the default. ruff's RUF009
    #: is right about that even on a frozen class: a default built once at
    #: import time is shared by every instance that omits it.
    ethics: EthicsSnapshot = field(default_factory=EthicsSnapshot)
    risk: RiskLevel | None = None
    unparsed_clauses: int = 0
    #: True once the brief was re-read through ``readable_text``. On the live
    #: base this is false for the 79 briefs still carrying site furniture.
    spec_from_clean_text: bool = False
    #: The operator's switch. Off until the extraction work lands, because
    #: ``unparsed_clauses`` is currently 58 copies of "Payment paypal" and a
    #: quantity of navigation - charging for that would score a bad scrape as a
    #: vague brief. The *blocker* below is not gated on this: a non-empty
    #: clause list really does park the campaign today, whatever its quality.
    clause_penalty_enabled: bool = False


def confidence_of(inputs: ScoreInputs) -> tuple[int, tuple[ConfidencePart, ...]]:
    """How much of the evidence base existed, 0-100, and which parts."""
    score = inputs.score
    ethics = inputs.ethics
    eligibility = inputs.eligibility
    present = {
        "coverage": inputs.rules.coverage == 100,
        "ethics": ethics.verdict is not None and ethics.authoritative,
        "payout_quantified": inputs.rules.spec.payout.is_quantified,
        # Assessed means an account was actually examined - eligible or
        # rejected. `no_eligible_accounts` with an empty list is the opposite
        # case and the factor's own detail calls it a discrepancy.
        "eligibility_assessed": eligibility is not None and eligibility.assessed,
        "observations": score is not None and score.observation_count > 0,
        "saturation_known": score is not None and score.saturation is not SaturationLevel.UNKNOWN,
        "history_strength": score is not None
        and score.confidence in {ConfidenceLevel.MEDIUM, ConfidenceLevel.HIGH},
        "clean_text": inputs.spec_from_clean_text,
    }
    parts = tuple(
        ConfidencePart(code=code, label=label, weight=weight, present=present[code])
        for code, label, weight in CONFIDENCE_WEIGHTS
    )
    return sum(p.earned for p in parts), parts


def _ruleset_blockers(rules: EffectiveRules) -> list[Blocker]:
    """What an unread, unreachable or unreadable corpus costs.

    ``UNSUPPORTED`` is split out from ``UNREAD`` because the remediation
    differs and the operator asked for both codes by name: one is answered by a
    fetcher, the other only ever by a person opening Discord.
    """
    out: list[Blocker] = []
    unsupported = [r for r in rules.unread_mandatory if r.kind in _UNSUPPORTED_KINDS]
    unread = [r for r in rules.unread_mandatory if r.kind not in _UNSUPPORTED_KINDS]
    if unread:
        names = ", ".join(f"{r.label} ({r.state.value})" for r in unread[:4])
        out.append(
            Blocker(
                code="EXTERNAL_RULES_UNREAD",
                kind=BlockerKind.REVIEW,
                detail=f"{len(unread)} governing document(s) are not read: {names}.",
            )
        )
    if unsupported:
        names = ", ".join(r.label for r in unsupported[:4])
        out.append(
            Blocker(
                code="EXTERNAL_RULES_UNSUPPORTED",
                kind=BlockerKind.REVIEW,
                detail=(
                    f"{len(unsupported)} governing source(s) cannot be fetched and need a "
                    f"person to read them: {names}."
                ),
            )
        )
    if rules.conflicts:
        first = rules.conflicts[0]
        out.append(
            Blocker(
                code="EXTERNAL_RULES_CONFLICT",
                kind=BlockerKind.REVIEW,
                detail=(
                    f"{len(rules.conflicts)} conflict(s) between the brief and an external "
                    f"document, e.g. {first.field_path}: brief says {first.brief_value!r}, "
                    f"{first.source_id} says {first.external_value!r}; scored on "
                    f"{first.kept!r}, the stricter."
                ),
            )
        )
    return out


def _ethics_blockers(ethics: EthicsSnapshot) -> list[Blocker]:
    if ethics.verdict is None:
        return [
            Blocker(
                code="ETHICS_NOT_ASKED",
                kind=BlockerKind.REVIEW,
                detail="No ethical review is on file for this brief.",
            )
        ]
    if not ethics.authoritative:
        return [
            Blocker(
                code="ETHICS_NOT_ASKED",
                kind=BlockerKind.REVIEW,
                detail=(
                    "The recorded verdict is a deferral the provider caused, which is "
                    "evidence of a bad minute rather than a verdict about this brief."
                ),
            )
        ]
    if ethics.verdict is Verdict.REJECT:
        return [
            Blocker(
                code="ETHICS_REJECT",
                kind=BlockerKind.REJECT,
                detail=f"The ethical gate refused this campaign: {', '.join(ethics.categories)}.",
            )
        ]
    if ethics.verdict is Verdict.REVIEW_REQUIRED and ethics.findings_open:
        open_now = sorted(set(ethics.categories) - set(ethics.cleared))
        return [
            Blocker(
                code="ETHICS_OPEN",
                kind=BlockerKind.REVIEW,
                detail=f"Ethical findings not released: {', '.join(open_now)}.",
            )
        ]
    return []


def blockers_of(inputs: ScoreInputs, conditions: tuple[Condition, ...]) -> tuple[Blocker, ...]:
    """Everything that forbids approval, in the order it should be read.

    Rejections first, because one of those ends the conversation.
    """
    out: list[Blocker] = []

    for code, blocker, kind, label in dim.blocking_factors(inputs.score):
        out.append(
            Blocker(
                code=blocker,
                kind=BlockerKind.REJECT if kind == "REJECT" else BlockerKind.REVIEW,
                # The factor's own sentence, with the code after it rather than
                # instead of it. The card prints this detail, so "Economic factor
                # no_eligible_accounts fired." was an identifier wearing a full
                # stop - and the code still has to be here, because it is what an
                # operator greps the logs and the policy YAML for.
                detail=f"{label} ({code}).",
            )
        )

    out.extend(_ethics_blockers(inputs.ethics))
    out.extend(_ruleset_blockers(inputs.rules))

    # The only honest source of NOT_ASSESSED: no account was examined at all.
    # Distinct from `no_eligible_accounts`, which means one was examined and
    # did not qualify - see that factor's rule.
    if inputs.eligibility is None or not inputs.eligibility.assessed:
        out.append(
            Blocker(
                code="NOT_ASSESSED",
                kind=BlockerKind.REVIEW,
                detail=(
                    "Eligibility was never checked against an account, so whether this "
                    "campaign can be run is unknown rather than answered."
                ),
            )
        )

    if inputs.risk is RiskLevel.BLOCKED:
        out.append(
            Blocker(
                code="RISK_BLOCKED",
                kind=BlockerKind.REVIEW,
                detail="The risk engine blocked this campaign.",
            )
        )

    unknown = [c for c in conditions if c.state is ConditionState.UNKNOWN_MANDATORY]
    if unknown:
        families = ", ".join(sorted(c.family for c in unknown))
        out.append(
            Blocker(
                code="UNKNOWN_MANDATORY_CONDITION",
                kind=BlockerKind.REVIEW,
                detail=f"{len(unknown)} applicable condition(s) unknown: {families}.",
            )
        )

    unsatisfied = [c for c in conditions if c.state is ConditionState.UNSATISFIED]
    hopeless = [c for c in unsatisfied if not c.remediable]
    if hopeless:
        families = ", ".join(sorted(c.family for c in hopeless))
        out.append(
            Blocker(
                code="CONDITION_UNSATISFIABLE",
                kind=BlockerKind.REJECT,
                detail=f"Nothing the operator can do satisfies: {families}.",
            )
        )
    elif unsatisfied:
        families = ", ".join(sorted(c.family for c in unsatisfied))
        out.append(
            Blocker(
                code="CONDITION_UNSATISFIED",
                kind=BlockerKind.REVIEW,
                detail=f"Not met by any account on file: {families}.",
            )
        )

    if inputs.unparsed_clauses:
        out.append(
            Blocker(
                code="SPEC_INCOMPLETE",
                kind=BlockerKind.REVIEW,
                detail=(
                    f"{inputs.unparsed_clauses} clause(s) of this brief are not mapped onto "
                    "the schema, which is what parks it today."
                ),
            )
        )

    # Deduplicated on code, keeping the first detail: three payout factors all
    # raise PAYOUT_UNQUANTIFIED and a card listing it three times says nothing
    # the first line did not.
    seen: set[str] = set()
    unique: list[Blocker] = []
    for item in sorted(out, key=lambda b: 0 if b.kind is BlockerKind.REJECT else 1):
        if item.code in seen:
            continue
        seen.add(item.code)
        unique.append(item)
    return tuple(unique)


def shrink(raw: int, confidence: int) -> int:
    """Pull ``raw`` toward the anchor in proportion to what is unknown."""
    coefficient = SHRINK_FLOOR + (100 - SHRINK_FLOOR) * confidence // 100
    return ANCHOR + (raw - ANCHOR) * coefficient // 100


def recommend(
    score: int,
    confidence: int,
    rules: EffectiveRules,
    blockers: tuple[Blocker, ...],
    conditions: tuple[Condition, ...],
    ethics: EthicsSnapshot,
) -> Recommendation:
    """APPROVE only when every one of the operator's conditions holds.

    All eight, stated on 2026-10-03 and implemented here in the order given:
    score, confidence, coverage, no blocker, every applicable condition known
    and satisfied, an authoritative ethical APPROVE, no unread mandatory
    ruleset, no unresolved conflict.

    A low score never reaches ``REJECT``. Only a ``REJECT`` blocker does -
    "probably not worth it" is the operator's call, and ``NOT_WORTHWHILE`` is
    already reserved for conclusions no configuration change could reverse.
    """
    if any(b.kind is BlockerKind.REJECT for b in blockers):
        return Recommendation.REJECT
    if blockers:
        return Recommendation.REVIEW
    if score < APPROVE_SCORE or confidence < APPROVE_CONFIDENCE:
        return Recommendation.REVIEW
    if rules.coverage != 100 or rules.unread_mandatory or rules.conflicts:
        return Recommendation.REVIEW
    if any(
        c.state is not ConditionState.SATISFIED and c.state is not ConditionState.NOT_APPLICABLE
        for c in conditions
    ):
        return Recommendation.REVIEW
    if not (ethics.authoritative and ethics.verdict is Verdict.APPROVE):
        return Recommendation.REVIEW
    return Recommendation.APPROVE


def score_campaign(inputs: ScoreInputs) -> ScoreCard:
    """The whole formula, as a pure function over :class:`ScoreInputs`."""
    conditions = dim.conditions_of(inputs.rules, inputs.eligibility)
    sub = (
        dim.profitability(inputs.score),
        dim.reachability(inputs.score),
        dim.competition(inputs.score),
        dim.executability(inputs.score, inputs.rules, conditions, inputs.eligibility),
        dim.compliance(inputs.score, inputs.rules, inputs.ethics, inputs.risk),
        dim.clarity(
            inputs.score,
            inputs.rules,
            inputs.unparsed_clauses,
            clause_penalty_enabled=inputs.clause_penalty_enabled,
        ),
    )
    raw = sum(d.contribution for d in sub) // 100
    confidence, parts = confidence_of(inputs)
    final = shrink(raw, confidence)
    blockers = blockers_of(inputs, conditions)
    return ScoreCard(
        campaign_id=inputs.campaign_id,
        score=final,
        raw=raw,
        confidence=confidence,
        coverage=inputs.rules.coverage,
        recommendation=recommend(
            final, confidence, inputs.rules, blockers, conditions, inputs.ethics
        ),
        dimensions=sub,
        confidence_parts=parts,
        blockers=blockers,
        conditions=conditions,
        conflicts=inputs.rules.conflicts,
        rulesets=inputs.rules.rulesets,
        policy_version="" if inputs.score is None else inputs.score.policy_version,
    )
