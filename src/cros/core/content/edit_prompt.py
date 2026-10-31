"""The prompt that turns transcripts into an edit (SPEC 23, SPEC 24).

Separate from :mod:`cros.core.content.editor` for the reason every prompt in
this codebase is separate from the thing that parses its answer: the wording is
edited far more often than the validation, and a diff that changes one should
not touch the other.

**What the model is given.** Every transcript segment of every candidate file,
numbered, with its timestamps and its words. Nothing is summarised for it: a
summary is where the judgement it is being asked to make would already have
been made, badly, by whatever wrote the summary.

**What it is asked to return.** Segment *indices*, never seconds. That is the
whole reason the cuts land on sentence boundaries - see the editor module - and
it also means the model never has to do arithmetic on timestamps, which is the
kind of thing models get subtly wrong.

**What it is told about the campaign.** The brief's own summary and its content
rules, because a clip that is well edited and breaks the advertiser's rules is
not well edited. Where the brief forbids something the prompt says so in the
brief's words rather than paraphrasing them.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Final

from cros.core.content.editor import PieceRole, SourceTranscript

SYSTEM: Final[str] = """\
You are a short-form video editor. You are given the full transcripts of several \
source videos from one advertising campaign, and you choose what a single \
vertical short is cut from.

You are not summarising and you are not writing a script. You are choosing which \
of these exact recorded segments make a short worth watching, in what order, and \
saying why each one is there.

How a good short is built:

- It opens on a HOOK. The first piece has one job: make the second piece get \
watched. A greeting, an introduction, "welcome to", "in this video I will" and \
anything that describes what is about to happen are the opposite of a hook. \
They are the reason viewers leave. Never open on one, and never include one \
anywhere.
- Every piece after it earns its place. If a cut can be removed without the \
clip getting worse, remove it.
- It is as long as the material justifies and no longer. A tight 15 seconds \
beats a padded 40. Do not fill to reach the ceiling.
- It ends on something. A number, a consequence, a claim - not a fade into \
whatever was said next.
- Cuts between different source videos are good. They are the scene changes \
that keep attention, and they are what the campaign is paying for.
- It carries a HOOK CARD: one short line burned over the picture for the \
first seconds, which is what somebody scrolling with the sound off reads \
before deciding whether to stop. It is not a title and not a description of \
the video. It is the promise the clip keeps - the number, the claim, the \
question the footage answers - in the fewest characters that carry it.

Hard rules:

- Choose whole segments by index. Never invent a timestamp.
- A piece may span several consecutive segments of one source. It may not span \
two sources.
- Order is yours. A piece from the end of one video may open the clip.
- Each piece keeps its own audio, so each has to make sense heard on its own. \
Never cut into the middle of an argument the viewer has not heard the start of.
- Obey the campaign's content rules exactly. If it forbids a claim, no chosen \
segment may make that claim.
- The hook card may only say something the chosen segments already say. It \
is burned into the video, so a claim invented for it is a claim the campaign \
is publishing on somebody's behalf. Quote the footage or summarise it, never \
add to it, and obey the content rules in it exactly as everywhere else.
"""

#: The answer's shape. Requested as a schema rather than described in prose,
#: because a shape a model is free to improvise is a shape that has to be
#: repaired by hand on the days it improvises.
SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "required": ["premise", "hook_card", "pieces"],
    "additionalProperties": False,
    "properties": {
        "premise": {
            "type": "string",
            "description": "One sentence: what this clip is and why it works.",
        },
        "hook_card": {
            "type": "string",
            "description": (
                "The line burned over the first seconds of the clip, in as few "
                "characters as it takes. A claim the chosen footage actually "
                "makes - never a new one, and never a description of the video."
            ),
        },
        "caption": {
            "type": "string",
            "description": (
                "The caption to post with it, obeying every wording, hashtag "
                "and disclosure the campaign requires. Empty if the campaign "
                "states none."
            ),
        },
        "pieces": {
            "type": "array",
            "minItems": 2,
            "items": {
                "type": "object",
                "required": ["source", "first_segment", "last_segment", "role", "why"],
                "additionalProperties": False,
                "properties": {
                    "source": {"type": "integer", "description": "The source number."},
                    "first_segment": {"type": "integer"},
                    "last_segment": {
                        "type": "integer",
                        "description": "Inclusive. Equal to first_segment for one segment.",
                    },
                    "role": {
                        "type": "string",
                        "enum": [member.value for member in PieceRole],
                    },
                    "why": {
                        "type": "string",
                        "description": (
                            "One sentence on what this cut is doing in the clip. "
                            "Not what it says - what it is for."
                        ),
                    },
                },
            },
        },
    },
}


def build(
    *,
    sources: tuple[SourceTranscript, ...],
    campaign_summary: str | None,
    content_rules: str | None,
    min_total_s: Decimal,
    max_total_s: Decimal,
    min_piece_s: Decimal,
    max_hook_chars: int | None = None,
    angle: str | None = None,
    coverage: bool = False,
) -> str:
    """The user message: the campaign, the budget, and every word available.

    ``angle`` is how a second clip differs from the first. The same footage
    supports several shorts and this call is deterministic, so without it every
    run returns the same edit - correctly, and uselessly. It constrains the
    *subject*, never the craft: the hook rule, the length rule and the content
    rules all still bind.
    """
    lines: list[str] = []

    if coverage:
        lines.append("# The shape of this clip")
        lines.append(
            "This one is the complete overview: what the offer is, how it works, "
            "what the rules are, and what the viewer gets. Take one strong beat "
            "from as many different sources as the length allows, and order them "
            "so somebody who knows nothing understands the whole thing by the end. "
            "Breadth is the point - but a beat that adds nothing is still cut, and "
            "the opening is still a hook rather than an introduction."
        )
        lines.append("")

    if angle:
        lines.append("# The angle for this clip")
        lines.append(
            f"Cut a short about: {angle}. "
            "Choose only segments that serve this angle. If the footage does not "
            "support it well, say so by choosing the closest thing it does support "
            "rather than padding with material about something else."
        )
        lines.append("")

    lines.append("# The campaign")
    lines.append(campaign_summary or "(no summary was parsed from the brief)")
    if content_rules:
        lines.append("")
        lines.append("Content rules that bind every cut you choose:")
        lines.append(content_rules)

    lines.append("")
    lines.append("# The clip you are cutting")
    lines.append(
        f"Between {min_total_s}s and {max_total_s}s in total. Shorter is better when "
        f"the material allows it. No single piece under {min_piece_s}s - below that "
        "the join is audible before it is visible."
    )
    lines.append(
        "At least three pieces, taken from separate moments of the footage - never "
        "the next stretch after the previous piece - and in an order of your own, "
        "never the footage's. No piece plays the source for more than a few "
        "seconds. A clip that is one passage of someone else's video with text "
        "over it is struck by TikTok as unoriginal content, and is refused."
    )
    if max_hook_chars is not None:
        # Stated, because the alternative is a hook written at a comfortable
        # length, refused downstream for being unreadable in the seconds it has,
        # and a whole call paid for twice.
        lines.append(
            f"The hook card is at most {max_hook_chars} characters - that is how "
            "many can be read in the time it is on screen, not a style preference. "
            "Count them."
        )

    lines.append("")
    lines.append("# The footage")
    lines.append(
        "Every segment of every source, numbered. Choose by these numbers. "
        "Timestamps are shown so you can judge pace; you never return them."
    )
    for source in sources:
        lines.append("")
        lines.append(f"## Source {source.number}: {source.label}")
        lines.append(f"({source.duration_s}s, {len(source.segments)} segments)")
        for segment in source.segments:
            lines.append(f"[{segment.index}] {segment.start_s}-{segment.end_s}  {segment.text}")

    return "\n".join(lines)


# =============================================================================
# Finding the angles, before any of them is edited
# =============================================================================

ANGLES_SYSTEM: Final[str] = """\
You are a short-form content strategist. You are given the full transcripts of \
several source videos from one advertising campaign, and you name the distinct \
shorts that are actually in them.

You are not writing the clips. You are deciding what they are about.

What makes a good list:

- Every angle is a different *post*, not a different wording. If two of your \
angles would use the same passage, they are one angle and you have one fewer \
than you thought.
- Each one is a reason somebody stops scrolling: a surprising number, a \
contradiction, a mistake people make, a thing that sounds impossible. Not a \
topic - "the dashboard" is a topic and nobody watches a topic.
- Say which sources it lives in. An angle you cannot point at is one you \
invented rather than found.
- Return fewer than asked for rather than padding. Footage that holds four \
shorts holds four, and the fifth would be the same post twice - which the \
platforms treat as spam and the advertiser treats as one submission.
"""

ANGLES_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "required": ["angles"],
    "additionalProperties": False,
    "properties": {
        "angles": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "required": ["subject", "rationale", "sources"],
                "additionalProperties": False,
                "properties": {
                    "subject": {
                        "type": "string",
                        "description": (
                            "What this short is about, written as an instruction to "
                            "an editor. One sentence."
                        ),
                    },
                    "rationale": {
                        "type": "string",
                        "description": "Why somebody would stop scrolling for it.",
                    },
                    "sources": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "description": "The source numbers this angle lives in.",
                    },
                },
            },
        }
    },
}


def build_angles(
    *,
    sources: tuple[SourceTranscript, ...],
    campaign_summary: str | None,
    wanted: int,
) -> str:
    """The user message for the angle pass: everything, and how many to find."""
    lines = [
        "# The campaign",
        campaign_summary or "(no summary was parsed from the brief)",
        "",
        "# What to return",
        f"Up to {wanted} distinct shorts. Fewer if the footage does not hold "
        f"{wanted} genuinely different ones.",
        "",
        "# The footage",
        "Every segment of every source, numbered.",
    ]
    for source in sources:
        lines.append("")
        lines.append(f"## Source {source.number}: {source.label}")
        for segment in source.segments:
            lines.append(f"[{segment.index}] {segment.text}")
    return "\n".join(lines)
