"""The prompt and response schema for the model layer of the EthicalGate.

The policy is rendered into the prompt from the loaded document rather than
duplicated here. A category added to the YAML therefore reaches the model on
the next run with no code change, and the two can never drift into disagreeing
about what the rules are.

The model is asked for a decision under a fixed schema, never for prose. Free
text would have to be interpreted by a regular expression written in a hurry,
and that regular expression would become the real gate.
"""

from __future__ import annotations

from typing import Any, Final

from cros.core.policies.loader import EthicalPolicy

#: The structure the model must answer in. ``additionalProperties: false`` so a
#: model that invents a field fails validation instead of being half-read.
VERDICT_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["verdict", "reasoning"],
    "properties": {
        "verdict": {
            "type": "string",
            "enum": ["APPROVE", "REJECT", "REVIEW_REQUIRED"],
            "description": "APPROVE only if no policy category is engaged at all.",
        },
        "categories": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Ids of the policy categories engaged, if any.",
        },
        "reasoning": {
            "type": "string",
            "description": "One or two sentences. Quote the brief where possible.",
        },
    },
}

_SYSTEM_PROMPT = """\
You review advertising campaign briefs against a fixed publication policy.

Answer with the policy's own vocabulary:

  APPROVE          no category below is engaged.
  REVIEW_REQUIRED  a category may be engaged, or the brief is too vague to
                   tell. Prefer this whenever you are unsure.
  REJECT           a category marked REJECT is clearly engaged.

Rules you must follow:

1. Judge only what the brief says. Do not assume favourable facts that are not
   written down, and do not assume malicious ones either.
2. Vagueness is not approval. A brief that does not say what is being
   advertised is REVIEW_REQUIRED, not APPROVE.
3. A deterministic layer has already run before you and its verdict is final.
   You can make an outcome stricter; you can never make one more permissive.
4. Cite the category ids you rely on, exactly as spelled below.

The policy categories:

{categories}
"""


def render_system_prompt(policy: EthicalPolicy) -> str:
    """Build the system prompt for a given policy document."""
    lines: list[str] = []
    for category in policy.categories:
        lines.append(f"- {category.id} [{category.verdict.value}] - {category.label}")
        lines.append(f"    {' '.join(category.rationale.split())}")
    return _SYSTEM_PROMPT.format(categories="\n".join(lines))


def render_user_prompt(
    *,
    title: str,
    brief: str,
    advertiser: str | None = None,
    category: str | None = None,
    deterministic_note: str | None = None,
) -> str:
    """Build the user message describing one campaign."""
    sections = [
        f"TITLE:\n{title}",
        f"ADVERTISER:\n{advertiser or '(not stated)'}",
        f"STATED CATEGORY:\n{category or '(not stated)'}",
        f"BRIEF:\n{brief}",
    ]
    if deterministic_note:
        sections.append(
            "DETERMINISTIC LAYER ALREADY FLAGGED:\n"
            f"{deterministic_note}\n"
            "You may confirm or harden this. You may not clear it."
        )
    return "\n\n".join(sections)
