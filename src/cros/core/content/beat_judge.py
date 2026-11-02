"""Asking the local model which beats are actually strong (SPEC 23).

The detector reads the words of a beat's opening against a list - a question,
a number, a claim. That catches most hooks and misses what a list cannot see:
whether the line *makes sense on its own*, and whether the claim in it is
interesting or merely loud. So the best beats are handed to the model, which
rates each one, and the rating is blended half-and-half with the detector's
score in :func:`cros.core.content.beats.with_judgement`, when the asset is
indexed - so the strong moments the index stores are already the judged ones.

**Half, not all.** The detector's half is what keeps a beat cut on a sentence
and ranked by rules a person can check; a model's opinion alone would make the
montage as unarguable as it is unrepeatable.

**A failure is not a verdict.** A truncated answer, a missing field, a rating
off the scale or a beat number that does not exist raises
:class:`~cros.core.errors.ProviderError`, and the caller keeps the detector's
ranking and says so. Nothing here invents a rating for a beat the model did
not rate.

Pure: beats in, a request out; a response in, ratings out.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Final

from cros.core.content.models import Moment
from cros.core.errors import ProviderError
from cros.core.ports.llm import LLMMessage, LLMRequest, LLMResponse

#: How many beats one call reads. The montage takes five; eight leaves the judge
#: room to demote three of them, and keeps the prompt small enough for a
#: local 8B model on a CPU to answer in about a minute.
MAX_JUDGED: Final[int] = 8

PURPOSE: Final[str] = "beat_judge"

SYSTEM: Final[str] = """\
You are a short-form video editor. You are shown numbered lines from one \
video's transcript. Each line could become one piece of a vertical short.

Rate every line from 0 to 10 for one thing: would this line, heard on its own \
with nothing before it, make a viewer stop scrolling?

- 9-10: a question, contradiction, surprising number or bold claim that \
demands the rest of the video.
- 6-8: concrete and clear on its own; worth keeping.
- 3-5: understandable but flat, or needs context it does not carry.
- 0-2: a greeting, an introduction, a step-by-step instruction, filler, or a \
line that refers to something the viewer never heard ("and that's why", "so \
this one").

Judge only what is said. Never reward a line for what the video might say \
elsewhere. Give one short reason per line.
"""

SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "ratings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "line": {"type": "integer"},
                    "score": {"type": "integer", "minimum": 0, "maximum": 10},
                    "why": {"type": "string"},
                },
                "required": ["line", "score", "why"],
            },
        }
    },
    "required": ["ratings"],
}


def judge_request(beats: Sequence[Moment]) -> LLMRequest:
    """One request rating the first :data:`MAX_JUDGED` beats, numbered from 1."""
    lines = "\n".join(
        f"{index + 1}. {beat.excerpt}" for index, beat in enumerate(beats[:MAX_JUDGED])
    )
    return LLMRequest(
        messages=(
            LLMMessage(role="system", content=SYSTEM),
            LLMMessage(role="user", content=f"Lines:\n{lines}"),
        ),
        # About sixty tokens a rating, plus the envelope.
        max_output_tokens=120 + 80 * min(len(beats), MAX_JUDGED),
        json_schema=SCHEMA,
        purpose=PURPOSE,
    )


def parse_ratings(response: LLMResponse, *, judged: int) -> dict[int, tuple[int, str]]:
    """``{beat index: (0-10, why)}`` from the answer, or :class:`ProviderError`.

    ``judged`` is how many beats the request numbered. Every one of them must
    be rated exactly once: a partial answer is an incomplete decision, and
    blending half a judgement with half a ranking would rank the unrated beats
    on a different scale from the rated ones.
    """
    if response.was_truncated:
        raise ProviderError("the beat judge's answer was cut off", finish=response.finish_reason)
    payload = response.parsed
    if not isinstance(payload, dict) or not isinstance(payload.get("ratings"), list):
        raise ProviderError("the beat judge returned no ratings list", text=response.text[:200])

    ratings: dict[int, tuple[int, str]] = {}
    for item in payload["ratings"]:
        if not isinstance(item, dict):
            raise ProviderError("a beat rating is not an object", item=repr(item)[:120])
        line, score, why = item.get("line"), item.get("score"), item.get("why")
        if not isinstance(line, int) or not 1 <= line <= judged:
            raise ProviderError("a beat rating names a line that was not offered", line=line)
        if not isinstance(score, int) or isinstance(score, bool) or not 0 <= score <= 10:
            raise ProviderError("a beat rating is off the 0-10 scale", score=score)
        if line - 1 in ratings:
            raise ProviderError("a line was rated twice", line=line)
        ratings[line - 1] = (score, str(why or "").strip()[:240])

    if len(ratings) != judged:
        missing = sorted(set(range(1, judged + 1)) - {index + 1 for index in ratings})
        raise ProviderError("the beat judge left lines unrated", missing=missing)
    return ratings
