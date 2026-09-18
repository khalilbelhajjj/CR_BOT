"""Getting a JSON object out of a model that was asked for one.

Two functions, both about the same awkward fact: every provider CROS talks to
can be asked for schema-constrained output, and every one of them sometimes
declines to compile the schema - so every adapter needs the same fallback of
asking again with the schema written into the prompt, and the same tolerance
for the answer arriving inside a Markdown fence.

Extracted from ``anthropic_llm.py`` when a second adapter needed them. They are
here rather than duplicated because they decide whether a parse *validates*: a
fence-stripper that behaved differently in two adapters would mean the same
brief parsed by a local model and by Claude could disagree about whether the
model answered in JSON at all, which is not a difference anybody would look for.

Nothing here is provider-specific and nothing here validates. Whether the object
means anything is ``RulesSpec``'s business, and that judgement stays in one
place too.
"""

from __future__ import annotations

import json
from typing import Any


def with_schema(system: str, schema: dict[str, Any]) -> str:
    """The system prompt, with the schema spelled out in it.

    Only used on the unconstrained path. The full schema goes in rather than a
    summary: field *names* are the thing a model gets wrong without it, and the
    difference between a summary and the schema is a few hundred tokens against
    a campaign that would otherwise be parked for nothing.
    """
    instruction = (
        "The JSON object you return must match this JSON Schema exactly. Use "
        "these field names and no others; omit a field rather than renaming it."
    )
    rendered = json.dumps(schema, separators=(",", ":"))
    return (
        "\n\n".join([system, instruction, rendered])
        if system
        else ("\n\n".join([instruction, rendered]))
    )


def unfenced(text: str) -> str:
    """JSON out of a Markdown code fence, if it arrived in one.

    Needed mostly on the unconstrained path: a model told to answer in JSON very
    often answers ```json\\n{...}\\n```, and that is not a malformed answer, it
    is a formatted one. Stripping it here rather than in each caller keeps "the
    model did not answer in JSON" meaning what it says.
    """
    stripped = text.strip()
    if not stripped.startswith("```"):
        return stripped
    # Drop the opening fence line, which may carry a language tag.
    _, _, body = stripped.partition("\n")
    body = body.rstrip()
    if body.endswith("```"):
        body = body[: -len("```")]
    return body.strip()


__all__ = ["unfenced", "with_schema"]
