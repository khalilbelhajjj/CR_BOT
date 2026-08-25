"""Value objects produced by the EthicalGate (SPEC 5).

Every field here exists because it is persisted: the shape mirrors
``ethical_reviews`` one column at a time. A verdict that cannot be written down
with its prompt, its model and its policy version is not auditable, and an
unauditable gate is a gate nobody can defend six months later.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, ClassVar

from cros.core.domain.enums import Verdict

#: The reserved clearance id for *the model's own reading* of a brief, as
#: opposed to a pattern the denylist matched.
#:
#: It is not a policy category and never will be. A category is a rule somebody
#: wrote down; this is one model, on one day, saying "I cannot rule this out
#: from the brief alone" - which is frequently the honest answer and is also
#: frequently a question only a human can close, by looking at the material the
#: brief describes.
#:
#: Releasing it is the same kind of act as releasing a deterministic finding
#: and carries the same three scopes: the brief's hash, the policy version, and
#: a written reason. Two things it deliberately cannot do: release a verdict
#: the model never gave (a timeout is not a judgement, and overriding one would
#: be approving something nobody assessed), and release a REJECT - which never
#: reaches REVIEW_REQUIRED anyway, because it is terminal.
MODEL_JUDGEMENT: str = "model_judgement"


@dataclass(frozen=True, slots=True)
class DeterministicOutcome:
    """What the denylist layer alone concluded.

    ``verdict`` is ``APPROVE`` when nothing matched. That is not a statement
    that the campaign is acceptable - only that the denylist had nothing to say
    about it, which is why the model layer still runs.
    """

    verdict: Verdict
    #: ``"<category_id>:<pattern>"`` for the category that fired, else None.
    rule: str | None = None
    categories: tuple[str, ...] = ()
    matches: tuple[str, ...] = ()
    #: Categories that matched and were released by a human for this exact
    #: brief under this exact policy. They are *not* in ``categories``: the
    #: verdict is what it is after the release, and pretending otherwise would
    #: make every downstream reader re-do the subtraction. Kept so the audit
    #: trail shows a decision was taken rather than a pattern not matching.
    cleared: tuple[str, ...] = ()
    #: Hashtags the brief itself forbids, blanked before matching.
    masked_tags: tuple[str, ...] = ()

    @property
    def fired(self) -> bool:
        return self.rule is not None

    @property
    def is_terminal(self) -> bool:
        """A deterministic REJECT ends the review before any model is called."""
        return self.verdict is Verdict.REJECT


@dataclass(frozen=True, slots=True)
class EthicalVerdict:
    """The gate's final answer, with everything needed to re-derive it."""

    verdict: Verdict
    reasoning: str
    policy_version: str
    deterministic_rule: str | None = None
    categories: tuple[str, ...] = ()
    llm_model: str | None = None
    llm_prompt: str | None = None
    llm_response: str | None = None
    #: Set when the model layer was skipped or failed, explaining which.
    llm_status: str = "not_called"
    #: What the human released before this verdict was reached - *as asked
    #: for*, not as it turned out to apply. That distinction is the cache key:
    #: a release of ``crypto_assets`` on a brief where the tag masking already
    #: stopped it matching applies to nothing, and recording the empty result
    #: would make every later run miss the cache and pay for the same call
    #: again. What actually took effect is in ``extra["cleared_applied"]``.
    cleared: tuple[str, ...] = ()
    extra: dict[str, Any] = field(default_factory=dict)

    #: The ``llm_status`` values that make a verdict worth reusing. Everything
    #: else means the model layer did not answer - a timeout, a refusal, a
    #: truncation, an outage - and a deferral recorded under one of those is
    #: evidence of a bad minute, not a verdict about a brief.
    AUTHORITATIVE: ClassVar[frozenset[str]] = frozenset({"ok", "skipped_deterministic_reject"})

    @property
    def reusable(self) -> bool:
        """Whether a later run may serve this verdict instead of asking again.

        The bug this closes: every verdict was cached, including the ones that
        exist *because* the provider was down. A campaign reviewed during an
        outage parked at ``REVIEW_REQUIRED``, and every press of "Re-run gates"
        afterwards read the cached deferral back and parked it again - for as
        long as the brief and the policy were unchanged, which is for ever.
        The operator sees a button that does nothing, and the only escape from
        a five-minute outage is discarding the campaign.
        """
        return self.llm_status in self.AUTHORITATIVE

    @property
    def approved(self) -> bool:
        return self.verdict is Verdict.APPROVE

    def categories_payload(self) -> dict[str, Any]:
        """Shape written to ``ethical_reviews.categories`` (JSONB)."""
        return {
            "matched": list(self.categories),
            "llm_status": self.llm_status,
            "cleared": list(self.cleared),
            **self.extra,
        }
