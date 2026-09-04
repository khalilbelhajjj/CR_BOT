"""Asking a model to edit, and refusing an answer that is not one (SPEC 23).

The thin layer between :mod:`cros.core.content.edit_prompt`, which says what to
ask, and :mod:`cros.core.content.editor`, which decides whether the answer is
usable. It holds the one thing neither of those does: the call itself, and what
happens when the call comes back wrong.

**A refused edit is not a retried edit.** Every validation failure in the editor
names something the model got factually wrong - a source that was not offered,
a range that runs backwards, a piece two words long - and asking the same model
the same question usually produces the same answer at the same price. So this
raises, the clip stays where it was, and the operator sees why. The single
exception is a *truncated* answer, which is not a judgement at all.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from cros.core.content.angles import Angle, parse_angles
from cros.core.content.edit_prompt import (
    ANGLES_SCHEMA,
    ANGLES_SYSTEM,
    SCHEMA,
    SYSTEM,
    build,
    build_angles,
)
from cros.core.content.editor import EditDecision, SourceTranscript, parse_decision
from cros.core.content.pacing import Pacing
from cros.core.errors import ProviderError
from cros.core.logging import get_logger
from cros.core.ports.llm import LLMClient, LLMMessage, LLMRequest
from cros.core.ports.usage import ProviderCall

logger = get_logger(__name__)

#: Enough for a dozen pieces with a sentence of reasoning each, and the premise.
#: A truncated answer is refused rather than salvaged, so this is sized to make
#: truncation rare rather than to be a limit anybody relies on.
MAX_OUTPUT_TOKENS: int = 4096


@dataclass(frozen=True, slots=True)
class EditBudget:
    """The window the edit has to land in, and where each bound came from."""

    min_total_s: Decimal
    max_total_s: Decimal
    min_piece_s: Decimal
    #: The longest hook card that can be read while it is on screen, from the
    #: render policy. ``None`` asks for no card and enforces none - which is the
    #: right answer for a template that burns none, and the default so that a
    #: caller who has not thought about it does not get a requirement it cannot
    #: satisfy.
    max_hook_chars: int | None = None
    #: How much silence a cut may keep at its ends, from the render policy.
    #: ``None`` leaves every span exactly where the transcript's segment
    #: boundaries put it, which is what happened before this existed and what a
    #: caller that has not thought about it should still get - a caller who
    #: quietly started moving cut points would be a caller nobody could audit.
    pacing: Pacing | None = None


def decide_edit(
    llm: LLMClient,
    *,
    sources: tuple[SourceTranscript, ...],
    campaign_summary: str | None,
    content_rules: str | None,
    budget: EditBudget,
    angle: str | None = None,
    coverage: bool = False,
) -> ProviderCall[EditDecision]:
    """Choose the cuts, or raise saying what the model got wrong.

    Returns the decision *and* the call's usage, so the cost of thinking about
    an edit is recorded the same way the cost of parsing a brief is. An edit
    nobody can price is an edit whose economics cannot be reconciled later.
    """
    if not sources:
        raise ProviderError(
            "There is no footage to edit",
            remediation="transcribe at least one asset for this campaign first",
        )

    request = LLMRequest(
        messages=(
            LLMMessage(role="system", content=SYSTEM),
            LLMMessage(
                role="user",
                content=build(
                    sources=sources,
                    campaign_summary=campaign_summary,
                    content_rules=content_rules,
                    min_total_s=budget.min_total_s,
                    max_total_s=budget.max_total_s,
                    min_piece_s=budget.min_piece_s,
                    max_hook_chars=budget.max_hook_chars,
                    angle=angle,
                    coverage=coverage,
                ),
            ),
        ),
        max_output_tokens=MAX_OUTPUT_TOKENS,
        json_schema=SCHEMA,
        purpose="edit_decision",
        metadata={"sources": len(sources), "angle": angle or ""},
    )

    call = llm.complete(request)
    response = call.result
    if response.was_truncated:
        raise ProviderError(
            "The editor's answer was cut off mid-decision",
            finish_reason=response.finish_reason,
            remediation=(
                "offer fewer sources, or raise MAX_OUTPUT_TOKENS; a partial edit "
                "is not a shorter edit, it is an unfinished one"
            ),
        )
    if response.parsed is None:
        raise ProviderError(
            "The editor did not answer in the shape it was asked for",
            model=response.model,
        )

    decision = parse_decision(
        response.parsed,
        sources=sources,
        min_piece_s=budget.min_piece_s,
        min_total_s=budget.min_total_s,
        max_total_s=budget.max_total_s,
        max_hook_chars=budget.max_hook_chars,
        pacing=budget.pacing,
    )
    logger.info(
        "edit.decided",
        pieces=len(decision.pieces),
        duration_s=str(decision.duration_s),
        sources_used=len({piece.source_number for piece in decision.pieces}),
        sources_offered=len(sources),
        model=response.model,
    )
    return ProviderCall(result=decision, usage=call.usage)


def find_angles(
    llm: LLMClient,
    *,
    sources: tuple[SourceTranscript, ...],
    campaign_summary: str | None,
    wanted: int,
) -> ProviderCall[tuple[Angle, ...]]:
    """Ask what distinct shorts are in this footage, before cutting any of them.

    One call for the whole batch, and the reason is the same as for the edit
    itself: distinctness is comparative. A model asked separately for ten
    angles returns the strongest one ten times, because each answer is the best
    answer to the question it was asked.
    """
    if not sources:
        raise ProviderError("There is no footage to find angles in")

    request = LLMRequest(
        messages=(
            LLMMessage(role="system", content=ANGLES_SYSTEM),
            LLMMessage(
                role="user",
                content=build_angles(
                    sources=sources, campaign_summary=campaign_summary, wanted=wanted
                ),
            ),
        ),
        max_output_tokens=MAX_OUTPUT_TOKENS,
        json_schema=ANGLES_SCHEMA,
        purpose="edit_angles",
        metadata={"sources": len(sources), "wanted": wanted},
    )

    call = llm.complete(request)
    response = call.result
    if response.was_truncated or response.parsed is None:
        raise ProviderError(
            "The angle pass did not answer usably",
            finish_reason=response.finish_reason,
            model=response.model,
        )

    angles = parse_angles(response.parsed, sources=sources, wanted=wanted)
    logger.info("edit.angles_found", wanted=wanted, kept=len(angles), model=response.model)
    return ProviderCall(result=angles, usage=call.usage)
