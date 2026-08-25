"""The prompt and response schema for tag suggestion.

Asked for a decision under a fixed schema, never for prose - the ethical gate's
rule, for the ethical gate's reason: free text would have to be interpreted by a
regular expression written in a hurry, and that regular expression would become
the real chooser.

**The model is shown what the clip says, not what the campaign hopes.** Tags are
proposed from the transcript, because a tag describing content that is not in
the video is the definition of a misleading tag - and on YouTube it is also
against the terms the channel agreed to. The brief's niche is passed as context,
not as a source of tags: if the brief wanted a tag it would have required one,
and it did.

**The forbidden list is deliberately NOT in this prompt.** Filtering happens in
``tags.assemble``, afterwards, in code that can be read and tested. Asking a
model to avoid something is a request; removing it from the output is a
guarantee, and a compliance rule should not be the former. Sending the list
would also hand a proposal engine the exact words a competitor is called.
"""

from __future__ import annotations

from typing import Any, Final

#: The structure the model must answer in. ``additionalProperties: false`` so a
#: model that invents a field fails validation rather than being half-read.
TAGS_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["tags"],
    "properties": {
        "tags": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "Tags describing what is actually said or shown in this clip. "
                "No leading '#'. Lowercase unless the tag is a proper name."
            ),
        },
        "reasoning": {
            "type": "string",
            "description": "One sentence on what the clip is about. Not used for ranking.",
        },
    },
}

_SYSTEM_PROMPT = """\
You propose discovery tags for one short vertical video.

Rules:
- Propose tags ONLY for what the transcript actually says or plainly implies. A
  tag for something absent from the clip is a false description of it.
- No leading '#'. No spaces inside a tag; join words instead.
- Prefer terms a viewer would search. Avoid generic filler like "video",
  "viral", "fyp", "trending" - they describe an ambition, not a subject.
- Between 4 and {maximum} tags. Fewer is correct when the clip is narrow.
- Do not repeat a tag in different casing or with punctuation removed.
- If the transcript is too short or too unclear to describe, return an empty
  list. An empty list is a valid answer and a better one than a guess.

You are proposing, not deciding. Everything you return is filtered afterwards
against obligations you have not been shown.\
"""

_USER_PROMPT = """\
Niche: {niche}
Platform: {platform}
Clip length: {duration}

Transcript of the clip:
---
{transcript}
---

Propose the tags.\
"""

#: What "too short to describe" means. Below this, a transcript is a fragment
#: and any tag drawn from it is a guess about a video nobody has watched.
MIN_TRANSCRIPT_CHARS: Final[int] = 40

#: How much of a transcript the model is shown. A Short is under three minutes,
#: so this is generous - it exists so that a mis-cut asset carrying an hour of
#: text cannot turn one tag suggestion into an expensive call.
MAX_TRANSCRIPT_CHARS: Final[int] = 6_000


def render_system_prompt(maximum: int) -> str:
    return _SYSTEM_PROMPT.format(maximum=maximum)


def render_user_prompt(
    *,
    transcript: str,
    niche: str | None = None,
    platform: str | None = None,
    duration_s: float | None = None,
) -> str:
    """The clip, as the model sees it.

    Every context field says "not stated" rather than being omitted when it is
    unknown. A missing line reads to a model as a field it should infer; an
    explicit "not stated" reads as one it should not.
    """
    text = transcript.strip()
    if len(text) > MAX_TRANSCRIPT_CHARS:
        text = text[:MAX_TRANSCRIPT_CHARS] + "\n[truncated]"
    return _USER_PROMPT.format(
        niche=niche or "not stated",
        platform=platform or "not stated",
        duration=f"{duration_s:.0f}s" if duration_s else "not stated",
        transcript=text,
    )
