"""The decision record a 0-100 score produces, and the vocabulary it needs.

**Why a second scoring layer at all.** ``economics/engine.py`` already answers
"is this worth doing" and answers it well - 31 factors, each one a real
observation about a real brief. What it cannot do is *rank*: ``_verdict`` folds
the factors on presence, so one ``REFUSAL`` among forty disclosures produces
``UNSCOREABLE`` and four very different campaigns come out identical. Measured
2026-10-03 on the live database: 185 campaigns, 28 ``VIABLE``, 157
``UNSCOREABLE``, and the four ``VIABLE`` ones with footage differ by a factor of
twelve in what they pay per view.

So this layer does not replace that verdict. It **reads the factors as
evidence** and produces an integer, which is the thing a list can be sorted by.

Three outputs, deliberately separate, because collapsing them is what makes a
score dishonest:

* **SCORE** - how good this campaign is *if* its conditions are executable.
* **CONFIDENCE** - how much of the evidence base actually existed.
* **COVERAGE** - whether the applicable ruleset is known at all.

A campaign can print ``SCORE 94 / CONFIDENCE 82 / COVERAGE 0%`` and be
``REVIEW``, and that is far more informative than scoring it 20 and pretending
the economics are bad. They are not; we simply have not read its rules.

**No float anywhere.** ``CampaignScore.payload`` already states the rule - "a
float in this payload would be a number that cannot be reproduced from the
inputs, which is the one thing a decision record may not contain" - and it
applies with more force here, because this number is what an operator presses a
button on. Every weight, sub-score and threshold below is an integer, and the
only division is floor division on integers.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Final

from cros.core.domain.enums import Remedy, Verdict
from cros.core.domain.rules_spec import RulesSpec

#: Bumped whenever a weight, ladder or anchor below changes. Stored on every
#: card for the reason ``CampaignScore`` stores ``policy_version``: a score read
#: in six months has to be explainable by the formula that produced it, not by
#: whatever the formula says today.
FORMULA_VERSION: Final[str] = "score-1.0"


@dataclass(frozen=True, slots=True)
class EthicsSnapshot:
    """What the file says about this brief's ethical review.

    A projection, not the gate's own model, for the reason ``core`` may not
    import ``cros.campaign`` and ``economics`` takes an ``AccountCapacity``
    rather than an ORM row: the domain depends on ports and projections, never
    sideways (SPEC 23). The architecture test is what caught the first draft
    importing ``EligibilityResult`` directly.

    ``authoritative`` is the gate's own ``EthicalVerdict.reusable``: a deferral
    recorded because the provider was down is *"evidence of a bad minute, not a
    verdict about a brief"*, and scoring it as a verdict would repeat the bug
    that made "Re-run gates" do nothing for a day.
    """

    verdict: Verdict | None = None
    authoritative: bool = False
    categories: tuple[str, ...] = ()
    cleared: tuple[str, ...] = ()

    @property
    def findings_open(self) -> bool:
        return bool(set(self.categories) - set(self.cleared))


@dataclass(frozen=True, slots=True)
class EligibilitySnapshot:
    """What ``eligibility/engine.py`` concluded, as the score needs it.

    Counts rather than account objects, because the score has no business
    knowing which channel qualified - only whether one did, and whether
    anything was examined at all. ``assessed`` is the distinction
    ``no_eligible_accounts`` fires 46 times on and that its own detail calls a
    discrepancy: "nothing qualified" and "nothing was looked at" are different
    facts and only the first is a verdict.
    """

    verdict: Verdict | None = None
    reason: str = ""
    eligible_accounts: int = 0
    rejected_accounts: int = 0
    remedy: Remedy | None = None
    #: ``RemedyAssessment.is_actionable`` - a bounded job rather than a wait.
    remedy_actionable: bool = True

    @property
    def assessed(self) -> bool:
        return (self.eligible_accounts + self.rejected_accounts) > 0


class RulesetKind(StrEnum):
    """What sort of thing a referenced ruleset is.

    The distinction is operational, not taxonomic: it decides whether anything
    *could* be fetched. A ``CHAT`` is a Discord invitation - there is no
    document behind it to read over HTTP, and an operator has to go and look.
    Calling that ``UNREACHABLE`` would imply a retry might work.
    """

    DOC = "DOC"
    FOLDER = "FOLDER"
    CHAT = "CHAT"
    UNKNOWN = "UNKNOWN"


class RulesetState(StrEnum):
    """How far we have got with one referenced ruleset.

    Only ``PARSED`` means its constraints are in ``EffectiveRules``. Everything
    else means the rules it carries are unknown, and unknown rules are never
    permission - see :meth:`EffectiveRules.coverage`.
    """

    REFERENCED = "REFERENCED"
    FETCHED = "FETCHED"
    PARSED = "PARSED"
    UNREACHABLE = "UNREACHABLE"
    UNSUPPORTED = "UNSUPPORTED"


#: The one state that contributes rules. A set rather than an equality test so
#: that adding a future state (a partially-read folder, say) is a decision taken
#: here rather than a comparison somebody forgot to update.
COVERING_STATES: Final[frozenset[RulesetState]] = frozenset({RulesetState.PARSED})


@dataclass(frozen=True, slots=True)
class ExternalRuleset:
    """One document, folder or conversation a campaign says governs it.

    Not persisted in this version. The detector derives these from what is
    already on file, so the whole scoring layer can be run over the backlog
    without a migration and without fetching anything - which is the only way
    to find out what the rule costs before paying it.

    ``detected_by`` names the detector rule that produced this row. A
    conservative detector earns its keep only if a false positive can be traced
    to the rule that caused it and that rule tightened.
    """

    source_id: str
    label: str
    kind: RulesetKind
    state: RulesetState
    #: Whether the brief presents this as governing rather than as a nicety.
    #: A mandatory ruleset that is not ``PARSED`` is what makes COVERAGE zero.
    mandatory: bool
    detected_by: str
    url: str | None = None
    host: str | None = None
    #: The constraints this document imposes, once something has read it.
    #: ``None`` until then, and never an empty ``RulesSpec`` standing in for
    #: "we read it and it said nothing" - those are different facts.
    spec_delta: RulesSpec | None = None

    @property
    def covers(self) -> bool:
        return self.state in COVERING_STATES


class ConditionState(StrEnum):
    """The five states of one applicable condition.

    ``UNKNOWN_MANDATORY`` is the one the whole design exists for: a condition
    the campaign imposes, which we cannot evaluate because the document stating
    it has not been read. It is not ``NOT_APPLICABLE`` and it is not
    ``SATISFIED``, and the difference between those three is the difference
    between approving a campaign we can run and approving one we cannot.
    """

    SATISFIED = "SATISFIED"
    UNSATISFIED = "UNSATISFIED"
    UNKNOWN_MANDATORY = "UNKNOWN_MANDATORY"
    NOT_APPLICABLE = "NOT_APPLICABLE"


@dataclass(frozen=True, slots=True)
class Condition:
    """One condition, its state, and where it came from.

    ``source_id`` is the provenance and it is not decoration: a card that says
    "Mexico only" is useful, and one that says "Mexico only (Google Doc)" is
    what lets an operator go and check. ``"brief"`` is the reserved id for the
    main brief.
    """

    family: str
    state: ConditionState
    detail: str
    source_id: str = "brief"
    #: Whether anything the operator can do this afternoon would satisfy it.
    #: Separates ``CONDITION_UNSATISFIED`` (park it) from
    #: ``CONDITION_UNSATISFIABLE`` (close it) - the same distinction
    #: :class:`Remedy` already draws between a bounded job and a wait.
    remediable: bool = True


@dataclass(frozen=True, slots=True)
class Conflict:
    """A constraint the brief and an external document state differently.

    ``kept`` records which value the score actually used, and the rule is
    always the same: **the more restrictive one**. A conflict is not an
    invitation to pick the convenient reading - that would be
    ``absence is not permission`` abandoned at the first disagreement.
    """

    field_path: str
    brief_value: str
    external_value: str
    kept: str
    source_id: str


@dataclass(frozen=True, slots=True)
class EffectiveRules:
    """The brief plus every ruleset that has been read, with provenance.

    **A view, never a stored spec.** ``RulesSpec`` is frozen and its docstring
    says why - "an audit trail that changes under you is not an audit trail" -
    so an external document never mutates it. This is recomputed from the brief
    and the rulesets whenever it is needed, which also means a document read
    today improves every score tomorrow with no backfill.
    """

    spec: RulesSpec
    rulesets: tuple[ExternalRuleset, ...] = ()
    #: Field path -> ``source_id``. Only fields an external document
    #: contributed or disagreed about; everything absent here came from the
    #: brief.
    provenance: Mapping[str, str] = field(default_factory=dict)
    conflicts: tuple[Conflict, ...] = ()

    @property
    def mandatory_rulesets(self) -> tuple[ExternalRuleset, ...]:
        return tuple(r for r in self.rulesets if r.mandatory)

    @property
    def unread_mandatory(self) -> tuple[ExternalRuleset, ...]:
        return tuple(r for r in self.mandatory_rulesets if not r.covers)

    @property
    def coverage(self) -> int:
        """100 when the applicable ruleset is known, 0 when it is not.

        **Binary on purpose, and the operator asked for it in these terms.** A
        percentage would say "two of the three documents are read" as though
        that were two thirds of the rules - and the unread one may be the one
        that says *only creators located in Mexico*. There is no partial
        knowledge of a corpus whose contents are unknown.

        No referenced ruleset at all is 100, not 0: we do know the corpus, and
        it is empty. The alternative would make every campaign uncoverable for
        ever and the signal worthless.
        """
        return 0 if self.unread_mandatory else 100


class BlockerKind(StrEnum):
    """Whether a blocker forbids approval or forbids the campaign."""

    REJECT = "REJECT"
    REVIEW = "REVIEW"


@dataclass(frozen=True, slots=True)
class Blocker:
    """A condition that decides the recommendation whatever the score says.

    This is the mechanism behind the rule the operator stated twice: *une
    excellente économie ne doit jamais compenser une impossibilité
    d'exécution*. A blocker is not points off. It vetoes.
    """

    code: str
    kind: BlockerKind
    detail: str


class Recommendation(StrEnum):
    """What the card offers.

    Deliberately not :class:`ScoreVerdict`. That enum answers "is it worth it"
    and maps onto state transitions; this answers "what should the operator do
    now" and maps onto buttons. A low score never reaches ``REJECT`` here -
    only a ``REJECT`` blocker does, because "probably not worth it" is the
    operator's call and ``NOT_WORTHWHILE`` is already reserved for conclusions
    no configuration change could reverse.
    """

    APPROVE = "APPROVE"
    REVIEW = "REVIEW"
    REJECT = "REJECT"


@dataclass(frozen=True, slots=True)
class DimensionScore:
    """One dimension's sub-score, and enough to re-derive it.

    ``anchored`` is reported rather than inferred from the number: a dimension
    that landed on 30 because the pool is unpublished and one that landed on 30
    by arithmetic are different facts, and only the first is an argument for
    going to read something.
    """

    code: str
    label: str
    weight: int
    score: int
    anchored: bool = False
    notes: tuple[str, ...] = ()

    @property
    def contribution(self) -> int:
        """Weighted points this dimension put into the raw score, times 100."""
        return self.score * self.weight


@dataclass(frozen=True, slots=True)
class ConfidencePart:
    """One component of CONFIDENCE, present or absent, never partial."""

    code: str
    label: str
    weight: int
    present: bool

    @property
    def earned(self) -> int:
        return self.weight if self.present else 0


@dataclass(frozen=True, slots=True)
class ScoreCard:
    """Everything the board needs, and everything a replay needs.

    The replay property is the point: re-running the formula on the inputs
    recorded here must produce this same integer. That is asserted by a test
    rather than hoped for, because a score an operator cannot reproduce is a
    score they are right not to trust.
    """

    campaign_id: uuid.UUID
    score: int
    raw: int
    confidence: int
    coverage: int
    recommendation: Recommendation
    dimensions: tuple[DimensionScore, ...]
    confidence_parts: tuple[ConfidencePart, ...]
    blockers: tuple[Blocker, ...] = ()
    conditions: tuple[Condition, ...] = ()
    conflicts: tuple[Conflict, ...] = ()
    rulesets: tuple[ExternalRuleset, ...] = ()
    formula_version: str = FORMULA_VERSION
    #: ``CampaignScore.policy_version``, carried through so a card names both
    #: the economic policy its factors came from and the formula that weighed
    #: them.
    policy_version: str = ""

    @property
    def rejecting(self) -> tuple[Blocker, ...]:
        return tuple(b for b in self.blockers if b.kind is BlockerKind.REJECT)

    @property
    def unknown_conditions(self) -> tuple[Condition, ...]:
        return tuple(c for c in self.conditions if c.state is ConditionState.UNKNOWN_MANDATORY)

    def payload(self) -> dict[str, Any]:
        """Integers and strings only - no floats, for the reason above."""
        return {
            "campaign_id": str(self.campaign_id),
            "score": self.score,
            "raw": self.raw,
            "confidence": self.confidence,
            "coverage": self.coverage,
            "recommendation": self.recommendation.value,
            "formula_version": self.formula_version,
            "policy_version": self.policy_version,
            "dimensions": [
                {
                    "code": d.code,
                    "label": d.label,
                    "weight": d.weight,
                    "score": d.score,
                    "anchored": d.anchored,
                    "notes": list(d.notes),
                }
                for d in self.dimensions
            ],
            "confidence_parts": [
                {"code": p.code, "weight": p.weight, "present": p.present}
                for p in self.confidence_parts
            ],
            "blockers": [
                {"code": b.code, "kind": b.kind.value, "detail": b.detail} for b in self.blockers
            ],
            "conditions": [
                {
                    "family": c.family,
                    "state": c.state.value,
                    "detail": c.detail,
                    "source_id": c.source_id,
                    "remediable": c.remediable,
                }
                for c in self.conditions
            ],
            "conflicts": [
                {
                    "field": c.field_path,
                    "brief_value": c.brief_value,
                    "external_value": c.external_value,
                    "kept": c.kept,
                    "source_id": c.source_id,
                }
                for c in self.conflicts
            ],
            "rulesets": [
                {
                    "source_id": r.source_id,
                    "label": r.label,
                    "kind": r.kind.value,
                    "state": r.state.value,
                    "mandatory": r.mandatory,
                    "detected_by": r.detected_by,
                    "url": r.url,
                }
                for r in self.rulesets
            ],
        }
