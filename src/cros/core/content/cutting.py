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

**The cut chosen automatically is the one that costs nothing.** A timer that
spends money is the thing this deployment switched off on 2026-09-08 after one
burned 1.80 USD in an hour, so the automatic cut is always the montage - the
moments are already ranked by the detector, so choosing is taking the top of a
list - and the whole-campaign model edit stays a command somebody types.

**Knowing comes before choosing.** The strong moments are found on the source
when it is indexed (:mod:`cros.core.content.beats`, judged by the local model
when one is wired), so by the time anything here runs the index already *is*
the ranking of the video's strong moments. This module only chooses from it:
the best few, opened by the very best on a spoken source, and refused when they
could not make a clip the originality gate would let anybody approve.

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
    ranked_ends: tuple[Decimal, ...] | None = None,
    min_pieces: int = MIN_PIECES,
    max_share: Decimal | None = None,
    open_on_best: bool = False,
    min_total_s: Decimal | None = None,
    max_total_s: Decimal | None = None,
) -> CutPlan:
    """One asset's automatic cut, or the sentence explaining why there is none.

    ``ranked_moment_ids`` and ``ranked_starts`` are parallel and already in the
    detector's order - best first - because ranking is the detector's job and
    re-deciding it here would be a second opinion nobody asked for.

    **Already cut is a refusal, not a second clip.** The asset keeps the state
    it was in after its first clip, so anything running on a timer sees it
    again on the next tick. Without this it would cut a new clip every time,
    for ever, from the same five moments.

    ``min_pieces`` and ``max_share`` are the originality gate's
    ``min_passages`` and ``max_straight_share``, checked here on the chosen
    moments' lengths (``ranked_ends``) so a montage the gate would refuse at
    approval is refused before an hour of rendering. ``open_on_best`` puts the
    strongest moment first, for a spoken source whose index is its strong
    moments; gameplay keeps plain chronological order, for the reason below.

    ``min_total_s`` and ``max_total_s`` are the brief's clip length. They bind
    the *montage*, which is what gets posted, not any one moment in it: the
    best moments are taken while they still fit under the ceiling, and a
    montage that cannot reach the floor is refused rather than padded with
    weaker ones.
    """
    if already_cut:
        return CutPlan(
            moment_ids=(),
            refusal=(
                f"already cut into {already_cut} clip(s); "
                "another one is a command somebody types, not something a timer does"
            ),
        )

    needed = max(MIN_PIECES, min_pieces)
    if max_total_s is not None and ranked_ends is not None:
        ranked_moment_ids, ranked_starts, ranked_ends = _within(
            ranked_moment_ids, ranked_starts, ranked_ends, pieces=pieces, ceiling=max_total_s
        )
    if len(ranked_moment_ids) < needed:
        return CutPlan(
            moment_ids=(),
            refusal=(
                f"only {len(ranked_moment_ids)} moment(s) were detected and an edit "
                f"needs {needed}; the footage may not suit the detector that ran"
            ),
        )
    if ranked_ends is not None:
        lengths = [end - start for start, end in zip(ranked_starts, ranked_ends, strict=True)]
        chosen_lengths = lengths[:pieces]
        total = sum(chosen_lengths, Decimal(0))
        if min_total_s is not None and total < min_total_s:
            return CutPlan(
                moment_ids=(),
                refusal=(
                    f"the best {len(chosen_lengths)} moments run {total}s and the brief "
                    f"asks for at least {min_total_s}s; padding with weaker moments "
                    "would make the clip worse, so a person decides"
                ),
            )
        if max_share is not None and total > 0 and max(chosen_lengths) / total > max_share:
            return CutPlan(
                moment_ids=(),
                refusal=(
                    f"the best {len(chosen_lengths)} moments are too few or too uneven: "
                    f"the longest is {max(chosen_lengths) / total:.0%} of them, above the "
                    f"originality gate's {max_share:.0%}, so no approvable montage can be cut"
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
    if open_on_best:
        # The first seconds are the only ones every viewer sees, so the
        # strongest moment of the source plays first and the rest keep time.
        order = [0, *(index for index in order if index != 0)]
    return CutPlan(
        moment_ids=tuple(chosen[index] for index in order),
        template_name=template,
    )


def _within(
    ids: tuple[str, ...],
    starts: tuple[Decimal, ...],
    ends: tuple[Decimal, ...],
    *,
    pieces: int,
    ceiling: Decimal,
) -> tuple[tuple[str, ...], tuple[Decimal, ...], tuple[Decimal, ...]]:
    """The best moments, in rank order, that fit under ``ceiling`` together.

    A moment too long for what is left is skipped rather than ending the
    choice: the next one down may fit, and it is still better than nothing.
    """
    kept: list[int] = []
    total = Decimal(0)
    for index in range(len(ids)):
        length = ends[index] - starts[index]
        if total + length <= ceiling:
            kept.append(index)
            total += length
        if len(kept) == pieces:
            break
    return (
        tuple(ids[i] for i in kept),
        tuple(starts[i] for i in kept),
        tuple(ends[i] for i in kept),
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
