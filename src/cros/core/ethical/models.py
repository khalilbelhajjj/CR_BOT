"""Value objects produced by the EthicalGate (SPEC 5).

Every field here exists because it is persisted: the shape mirrors
``ethical_reviews`` one column at a time. A verdict that cannot be written down
with its prompt, its model and its policy version is not auditable, and an
unauditable gate is a gate nobody can defend six months later.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from cros.core.domain.enums import Verdict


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
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def approved(self) -> bool:
        return self.verdict is Verdict.APPROVE

    def categories_payload(self) -> dict[str, Any]:
        """Shape written to ``ethical_reviews.categories`` (JSONB)."""
        return {"matched": list(self.categories), "llm_status": self.llm_status, **self.extra}
