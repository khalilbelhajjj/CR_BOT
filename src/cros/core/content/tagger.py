"""Proposing tags from what a clip actually says (SPEC 26).

The model layer of tag selection. It reads the clip's transcript and returns
words that describe it; :mod:`cros.core.content.tags` is what then decides
whether any of them may be posted.

**Failure is an empty proposal, never a bad one.** A timeout, a refusal, a
truncated answer, unparseable JSON, an empty transcript: all of them yield no
suggestions and a reason. This is the opposite of the ethical gate's rule and it
is the same instinct - there, the safe failure is "a human looks"; here, the
safe failure is "the post carries only what the brief required". A tag layer
that fails *open* would put a model's malfunction into a public caption.

**Nothing here is called the best.** They are proposals, and the return type
says so. Which tags actually earn views is a question with an answer, and the
answer needs published posts behind it: ``metrics`` records what was posted with
what, and M8 is where that becomes a ranking. Until then, claiming to know would
be the invented number this project exists to refuse.

**Costs are returned, not swallowed.** One call per clip, on the cheap path -
short prompt, short answer - but it is a real LLM call and it is accounted like
every other, so a campaign's cost sheet includes the tags it was posted with.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Final

from cros.core.content.tag_prompt import (
    MIN_TRANSCRIPT_CHARS,
    TAGS_SCHEMA,
    render_system_prompt,
    render_user_prompt,
)
from cros.core.domain.enums import CostCategory
from cros.core.errors import ProviderError
from cros.core.logging import get_logger
from cros.core.ports.llm import LLMClient, LLMMessage, LLMRequest
from cros.core.ports.usage import Money, ProviderCall, Usage

logger = get_logger(__name__)

PURPOSE: Final[str] = "tag_suggestion"

#: How many the model is asked for. The post-level cap in ``tags.assemble`` is
#: what actually binds; this keeps the answer short enough to stay cheap.
DEFAULT_MAXIMUM: Final[int] = 10

#: A tag longer than this is a sentence. Platforms accept them and no human
#: searches them.
MAX_TAG_CHARS: Final[int] = 40


@dataclass(frozen=True, slots=True)
class TagSuggestion:
    """What the model proposed, and why it proposed nothing when it did.

    ``reason`` is populated only when ``tags`` is empty, and it is always
    populated then. "No tags" and "no tags because the transcript was eleven
    words" are different facts, and the second is the one an operator can act
    on.
    """

    tags: tuple[str, ...] = ()
    reason: str | None = None

    @property
    def is_empty(self) -> bool:
        return not self.tags


class TagSuggester:
    """Proposes discovery tags for one clip."""

    def __init__(
        self,
        llm: LLMClient,
        *,
        maximum: int = DEFAULT_MAXIMUM,
        max_output_tokens: int = 512,
    ) -> None:
        self._llm = llm
        self._maximum = maximum
        self._max_output_tokens = max_output_tokens

    def suggest(
        self,
        *,
        transcript: str,
        niche: str | None = None,
        platform: str | None = None,
        duration_s: float | None = None,
    ) -> ProviderCall[TagSuggestion]:
        """Propose tags for a clip, or explain why there are none."""
        text = transcript.strip()
        if len(text) < MIN_TRANSCRIPT_CHARS:
            # Refused before the call, not after: there is nothing here to
            # describe, and a model asked to describe nothing describes the
            # niche instead - which is a tag about the campaign, not the clip.
            return _free(
                TagSuggestion(
                    reason=(
                        f"The transcript is {len(text)} characters, under the "
                        f"{MIN_TRANSCRIPT_CHARS} needed to describe a clip. Any tag "
                        "from it would be a guess about a video nobody watched."
                    )
                )
            )

        system = render_system_prompt(self._maximum)
        user = render_user_prompt(
            transcript=text, niche=niche, platform=platform, duration_s=duration_s
        )
        request = LLMRequest(
            messages=(LLMMessage("system", system), LLMMessage("user", user)),
            max_output_tokens=self._max_output_tokens,
            temperature=0.0,
            json_schema=TAGS_SCHEMA,
            purpose=PURPOSE,
        )

        try:
            call = self._llm.complete(request)
        except ProviderError as exc:
            logger.warning("tagger.provider_failed", code=exc.code, error=str(exc))
            return _free(
                TagSuggestion(reason=f"The model could not be reached ({exc.code}).")
            )

        if call.result.was_truncated:
            # A truncated JSON array can parse into a shorter valid one, which
            # is the dangerous case: it looks like an answer.
            logger.warning("tagger.truncated")
            return ProviderCall(
                result=TagSuggestion(reason="The model's answer was cut off."),
                usage=call.usage,
            )

        suggestion = _parse(call.result.text, maximum=self._maximum)
        logger.info(
            "tagger.suggested",
            count=len(suggestion.tags),
            reason=suggestion.reason,
            platform=platform,
        )
        return ProviderCall(result=suggestion, usage=call.usage, raw=call.raw)


def _parse(text: str, *, maximum: int) -> TagSuggestion:
    """Read the model's answer, keeping only what is usable as a tag.

    Every rejection here is silent by design - a model proposing a 200-character
    "tag" is not an operator-facing event, it is a model being a model. What is
    *not* silent is the end state: no usable tag at all comes back with a reason.
    """
    try:
        payload: Any = json.loads(text)
    except ValueError:
        logger.warning("tagger.unparseable")
        return TagSuggestion(reason="The model did not answer in the required format.")

    if not isinstance(payload, dict):
        return TagSuggestion(reason="The model did not answer in the required format.")

    raw = payload.get("tags")
    if not isinstance(raw, list):
        return TagSuggestion(reason="The model returned no tag list.")

    kept: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        tag = item.strip().lstrip("#").strip()
        if not tag or len(tag) > MAX_TAG_CHARS:
            continue
        key = tag.casefold()
        if key in seen:
            continue
        seen.add(key)
        kept.append(tag)
        if len(kept) >= maximum:
            break

    if not kept:
        return TagSuggestion(
            reason="The model proposed nothing usable for this clip.",
        )
    return TagSuggestion(tags=tuple(kept))


def _free(suggestion: TagSuggestion) -> ProviderCall[TagSuggestion]:
    """An outcome reached without calling anybody. Still accounted, at zero."""
    return ProviderCall(
        result=suggestion,
        usage=Usage(provider="none", category=CostCategory.LLM, cost=Money.zero()),
    )
