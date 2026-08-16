"""The deterministic first layer of the EthicalGate (SPEC 5.2).

Pure functions over text and a policy. No model, no network, no clock - which
is what makes this layer trustworthy: it returns the same verdict for the same
input on every machine, forever, and it keeps working when the LLM provider is
down.

It runs *first* for two reasons. A deterministic REJECT costs nothing and stops
the campaign before a paid call is made. And a verdict reached without a model
is a verdict no model can talk us out of.
"""

from __future__ import annotations

from cros.core.domain.enums import Verdict
from cros.core.ethical.models import DeterministicOutcome
from cros.core.policies.loader import EthicalPolicy


def screening_text(*parts: str | None) -> str:
    """Join the fields a campaign is screened on into one haystack.

    Title and brief are screened together rather than separately: a brief that
    stays clean while the title says "casino bonus" is still a gambling
    campaign, and either field alone would miss it.
    """
    return "\n".join(part for part in parts if part)


def evaluate(text: str, policy: EthicalPolicy) -> DeterministicOutcome:
    """Match ``text`` against every category in ``policy``.

    All categories are evaluated, not just up to the first hit: an operator
    reading the audit trail needs to see everything the brief tripped, and the
    reported verdict is the most severe of them.
    """
    matched_ids: list[str] = []
    matched_patterns: list[str] = []
    verdicts: list[Verdict] = []
    #: The rule named on the row is the one that drove the verdict.
    driving_rule: str | None = None
    driving_rank = -1

    for category in policy.categories:
        pattern = category.match(text)
        if pattern is None:
            continue

        matched_ids.append(category.id)
        matched_patterns.append(pattern)
        verdicts.append(category.verdict)

        if category.verdict.rank > driving_rank:
            driving_rank = category.verdict.rank
            driving_rule = f"{category.id}:{pattern}"

    return DeterministicOutcome(
        verdict=Verdict.strictest(*verdicts),
        rule=driving_rule,
        categories=tuple(matched_ids),
        matches=tuple(matched_patterns),
    )
