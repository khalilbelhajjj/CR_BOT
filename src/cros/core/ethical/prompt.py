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

from cros.core.policies.loader import EthicalPolicy, PolicyCategory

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


#: The sectioned strategy's per-category answer (SPEC 5, 2026-09-23 finding).
#:
#: ``VERDICT_SCHEMA`` asks a model to hold every policy category in mind at
#: once and reach one verdict. A local 8B model handed that, told to "prefer
#: REVIEW_REQUIRED whenever you are unsure", is unsure of *something* among a
#: dozen categories on almost every brief - measured on a music-clipping
#: campaign that came back flagged for "may involve promoting speculative
#: assets, such as cryptocurrency", which the brief never mentions. This is
#: the same shape of wall ``sections.py`` documents for parsing: not the
#: model's size, the size of the question.
#:
#: So ``engaged`` is asked once per category instead, each call seeing only
#: that category's own name and rationale - never the other twelve - and the
#: *severity* is read off the policy document, not invented by the model. A
#: category the model has never heard of cannot be asked about this way,
#: which is what ``CATCHALL_SCHEMA`` below is for.
CATEGORY_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["engaged", "reasoning"],
    "properties": {
        "engaged": {
            "type": "string",
            "enum": ["YES", "NO", "UNSURE"],
            "description": (
                "YES only if the brief clearly engages this one category. "
                "NO if it clearly does not. UNSURE if the brief does not say "
                "enough to tell - never guess either way."
            ),
        },
        "reasoning": {
            "type": "string",
            "description": "One sentence. Quote the brief for YES or UNSURE.",
        },
    },
}

_CATEGORY_SYSTEM_PROMPT = """\
You review one advertising campaign brief against a single policy category.
You are not asked about any other category - answer only this one.

CATEGORY: {label} ({category_id})
{rationale}

Rules:
1. Judge only what the brief says. Do not assume favourable facts that are not
   written down, and do not assume this category applies just because the
   brief is vague about something unrelated to it.
2. Vagueness about *this* category specifically is UNSURE, not NO.
3. A deterministic layer has already run before you and its verdict is final.
   Confirming or hardening it is fine; you cannot clear it.
"""


def render_category_system_prompt(category: PolicyCategory) -> str:
    """The narrow system prompt for one policy category's own question."""
    return _CATEGORY_SYSTEM_PROMPT.format(
        label=category.label,
        category_id=category.id,
        rationale=" ".join(category.rationale.split()),
    )


_CATCHALL_SYSTEM_PROMPT = """\
You review an advertising campaign brief for anything seriously wrong with it
that is NOT one of the named policy categories below - each of those has
already been asked about separately, so do not re-flag them here.

  APPROVE          nothing else about the brief is concerning.
  REVIEW_REQUIRED  something unlisted may be a problem, or the brief is too
                   vague about it to tell. Prefer this whenever unsure.
  REJECT           something unlisted is clearly, seriously wrong - the kind
                   of thing a named category would refuse if one existed for
                   it.

Already asked about separately, so not your concern here:

{categories}
"""


def render_catchall_system_prompt(policy: EthicalPolicy) -> str:
    """The system prompt for the sectioned strategy's leftover question.

    Mirrors ``sections.py``'s "what was left over" section: named categories
    each get their own narrow call, and this is the one general question that
    keeps the gate able to say "unlisted but clearly harmful" the way the
    single-call strategy always could.
    """
    lines = [f"- {category.id} - {category.label}" for category in policy.categories]
    return _CATCHALL_SYSTEM_PROMPT.format(categories="\n".join(lines))
