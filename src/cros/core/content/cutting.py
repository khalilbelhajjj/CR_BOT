"""Deciding, without asking anybody, what to cut an indexed asset into (SPEC 23).

Pure. The rule that turns "this asset has ten ranked moments" into "cut these
five with that template", so that the thing which runs it on a timer has no
judgement of its own.

**The gap this closes.** Three pipelines existed and none of them touched: a
campaign walks to ``RECOMMENDED`` and stops for a human, an asset walks to
``INDEXED`` and stops, a clip walks from ``MOMENT_DETECTED`` to review. Nothing
turned an indexed asset into a clip, so ``MOMENT_DETECTED`` was a state only a
person typing a command could produce. Every automatic step downstream of it
was unreachable, and the operator's report was that the bot did not make the
videos - which was exactly right.

**The cut chosen automatically is the one that costs nothing.** An asset with
speech can be cut by asking a model which passages make a short; that call is
billed, and a timer that spends money is the thing this deployment switched off
on 2026-09-08 after one burned 1.80 USD in an hour. So the automatic cut is
always the montage - the moments are already ranked by the detector, so
choosing is taking the top of a list - and the model-edited cut stays a command
somebody types.

**A template is never guessed.** Two templates for one content type are two
different products, and picking either is a decision. Where the campaign names
one, that is the answer; where exactly one exists, there is nothing to decide;
otherwise this refuses and names the candidates, which reaches the operator as
a question rather than as a clip in the wrong shape.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

#: How many moments a montage joins, and the same number the ``--montage``
#: command uses. Five six-second cuts make the thirty seconds the content
#: policy targets.
DEFAULT_PIECES: int = 5

#: Below two, an edit is not an edit - ``create_assembly`` refuses it, and a
#: single span is the "raw broll reel" that briefs which require editing
#: forbid in as many words.
MIN_PIECES: int = 2


@dataclass(frozen=True, slots=True)
class CutPlan:
    """What to cut, with what, or why nothing can be."""

    #: The moments to join, in playing order. Empty when ``refusal`` is set.
    moment_ids: tuple[str, ...]
    template_name: str = ""
    #: What a person has to decide or fix, in their words. Empty when the cut
    #: can go ahead.
    refusal: str = ""

    @property
    def can_cut(self) -> bool:
        return not self.refusal


def plan_cut(
    *,
    ranked_moment_ids: tuple[str, ...],
    ranked_starts: tuple[Decimal, ...],
    campaign_template: str | None,
    available_templates: tuple[str, ...],
    already_cut: int,
    pieces: int = DEFAULT_PIECES,
) -> CutPlan:
    """One asset's automatic cut, or the sentence explaining why there is none.

    ``ranked_moment_ids`` and ``ranked_starts`` are parallel and already in the
    detector's order - best first - because ranking is the detector's job and
    re-deciding it here would be a second opinion nobody asked for.

    **Already cut is a refusal, not a second clip.** The asset keeps the state
    it was in after its first clip, so anything running on a timer sees it
    again on the next tick. Without this it would cut a new clip every time,
    for ever, from the same five moments.
    """
    if already_cut:
        return CutPlan(
            moment_ids=(),
            refusal=(
                f"already cut into {already_cut} clip(s); "
                "another one is a command somebody types, not something a timer does"
            ),
        )

    if len(ranked_moment_ids) < MIN_PIECES:
        return CutPlan(
            moment_ids=(),
            refusal=(
                f"only {len(ranked_moment_ids)} moment(s) were detected and an edit "
                f"needs {MIN_PIECES}; the footage may not suit the detector that ran"
            ),
        )

    template = _template(campaign_template, available_templates)
    if not template:
        return CutPlan(
            moment_ids=(),
            refusal=(
                "no template was chosen for this campaign and there are "
                f"{len(available_templates)} to choose from: "
                f"{', '.join(sorted(available_templates))}. "
                "Two templates are two different products and picking one is a decision."
            )
            if available_templates
            else "no active template exists for this content type",
        )

    chosen = ranked_moment_ids[:pieces]
    starts = ranked_starts[:pieces]
    # Ranked to choose, chronological to play. A montage whose shots run in
    # score order is a highlight reel played backwards; the ranking decides
    # *which* moments are in it and nothing more.
    order = sorted(range(len(chosen)), key=lambda index: starts[index])
    return CutPlan(
        moment_ids=tuple(chosen[index] for index in order),
        template_name=template,
    )


def _template(chosen: str | None, available: tuple[str, ...]) -> str:
    """The template to cut with, or empty when that is somebody's decision.

    A campaign's own choice wins even when it names something not in
    ``available``: the caller looks it up and refuses on a name that does not
    resolve, which is a better error than silently substituting another
    template for the one an operator asked for.
    """
    if chosen:
        return chosen
    return available[0] if len(available) == 1 else ""
