"""Not cutting a word in half (SPEC 24).

The rule this exists for, in the operator's own example: a frame reading
``MAXIMUM`` was cropped to ``AXIMUM``. Nothing in the pipeline was wrong. The
span was right, the plan was right, QC passed - the frame is exactly the size
that was planned - and the clip published a word that does not exist.

**Text is not a subject, it is a forbidden edge.** Every instinct here is to
treat burned-in text the way the crop treats a speaker: find it and centre on
it. That is the wrong shape. A speaker is a thing the crop should contain; a
line of text is a thing the crop's *edges* must not pass through. Those are
different constraints, and the second one is satisfied by almost every
position - including, usually, the one the framing already chose.

So this does not decide where the crop goes. It takes the position
:mod:`cros.core.render.framing` decided and answers one question: do this
crop's two edges land inside a run of text? If they do not, nothing changes,
and that is the common case.

**When they do, there are only two moves, and the second one is the one people
forget.**

- **Slide.** Move the centre to the nearest position whose edges fall in the
  gaps between runs. Cheap, invisible, and enough whenever the text is
  narrower than the crop.
- **Widen.** When no position works - the text is wider than the crop can
  hold, which is what a full-width lower third or a headline always is - the
  answer is not a better crop. It is *less* crop: cap the fill zoom so the
  whole width survives, and let the blurred fill take the height back.

That second move is why this returns a zoom cap rather than only a position,
and it is very likely the actual fix for the shipped template. ``vertical.json``
falls back to ``BLUR`` at ``fill_zoom`` 1.8, which discards 44% of the width on
every cut that is not a two-shot - so a full-width caption burned into the
source loses its first and last words no matter where the crop is centred, and
no amount of sliding recovers them.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

#: How far outside a run an edge has to be to count as clear, as a fraction of
#: the width. A crop edge landing exactly on the last stroke of a letter is a
#: letter with its side shaved off, which reads as a font defect rather than as
#: a crop.
_MARGIN: Decimal = Decimal("0.012")

#: How finely candidate positions are searched, as a fraction of the width.
#: Finer than the dead zone in :mod:`cros.core.render.framing` by a factor of
#: ten, because a slide that keeps the text whole is allowed to be smaller than
#: a move the framing would have bothered to make.
_STEP: Decimal = Decimal("0.005")


@dataclass(frozen=True, slots=True)
class TextRun:
    """One horizontal extent of static, stroke-like detail, as fractions.

    "Static" is the whole of what separates this from the salience measurement.
    A newspaper held up to camera, a lower third and a subtitle burned in by
    the source are all full of high-frequency detail *that does not move*; a
    face is detail that moves constantly. So a run is only a run if it was
    still across the frames it was measured in - which is also why a scrolling
    ticker is correctly not one, and why the crop is free to cut through it.
    """

    left: Decimal
    right: Decimal

    def __post_init__(self) -> None:
        if not 0 <= self.left < self.right <= 1:
            raise ValueError(f"a text run spans left..right within the width, got {self}")

    def contains(self, x: Decimal) -> bool:
        return self.left - _MARGIN <= x <= self.right + _MARGIN


@dataclass(frozen=True, slots=True)
class TextGuardResult:
    """What the guard decided, and enough to say why in the plan's factors."""

    centre_x: Decimal
    #: ``None`` leaves the template's ``fill_zoom`` alone. A number is the most
    #: the fill may zoom before text is lost, and it is always <= what was
    #: asked for.
    zoom_cap: Decimal | None
    #: What happened, for :class:`~cros.core.render.models.PlanFactor`.
    verdict: str


def guard(
    centre_x: Decimal,
    runs: Sequence[TextRun],
    *,
    window_ratio: Decimal,
) -> TextGuardResult:
    """Keep the crop's edges out of the text, by sliding or by widening.

    ``window_ratio`` is the share of the source width the crop keeps - exactly
    what :func:`cros.core.render.framing.crop_window_ratio` computes, so the
    two see the same crop.

    The order is not arbitrary. Sliding is tried first and exhaustively,
    because it costs nothing and changes nothing anybody notices. Only when no
    position in the whole width is clear does the zoom cap appear, because
    widening the picture is a visible trade - more blurred fill, a smaller
    subject - and it should never be spent on a problem a slide would have
    solved.
    """
    if not runs or window_ratio >= 1:
        return TextGuardResult(centre_x=centre_x, zoom_cap=None, verdict="no_text")

    half = window_ratio / 2
    if _clear(centre_x, runs, half):
        return TextGuardResult(centre_x=centre_x, zoom_cap=None, verdict="already_clear")

    slid = _nearest_clear(centre_x, runs, half)
    if slid is not None:
        return TextGuardResult(centre_x=slid, zoom_cap=None, verdict="slid")

    # Nothing fits. The widest run is what has to survive, and the crop has to
    # be at least that wide to hold it - which, expressed as a fill zoom, is
    # 1/width. Capped at 1 because a zoom below that would show less than the
    # frame, which is not a thing this codebase can express.
    widest = max(run.right - run.left for run in runs)
    needed = min(Decimal("1"), widest + 2 * _MARGIN)
    cap = Decimal("1") / needed if needed > 0 else Decimal("1")
    return TextGuardResult(
        centre_x=_centre_of_widest(runs),
        zoom_cap=max(Decimal("1"), _quantise(cap)),
        verdict="widened",
    )


def _clear(centre_x: Decimal, runs: Sequence[TextRun], half: Decimal) -> bool:
    """Whether both edges of a crop centred here miss every run.

    Only the edges are checked, and that is the point. A run *inside* the crop
    is text the viewer reads in full, which is the outcome wanted; a run the
    crop misses entirely is text the viewer never sees, which is a loss but not
    a defect. The unreadable case is the third one, where a word is bisected -
    and a bisected word is exactly an edge inside a run.
    """
    left, right = centre_x - half, centre_x + half
    for run in runs:
        if left > 0 and run.contains(left):
            return False
        if right < 1 and run.contains(right):
            return False
    return True


def _nearest_clear(centre_x: Decimal, runs: Sequence[TextRun], half: Decimal) -> Decimal | None:
    """The clear position closest to the one asked for, or ``None``.

    Searched outward in both directions at once rather than left-then-right, so
    a crop a hair to the left of clear is not answered with a position across
    the frame. The bounds keep the window inside the picture: a centre below
    ``half`` describes a crop hanging off the left edge, which FFmpeg would
    clamp anyway and which would then not be the position that was checked.
    """
    step = _STEP
    offset = step
    while offset <= Decimal("1"):
        for candidate in (centre_x - offset, centre_x + offset):
            if candidate < half or candidate > 1 - half:
                continue
            if _clear(candidate, runs, half):
                return _quantise(candidate)
        offset += step
    return None


def _centre_of_widest(runs: Sequence[TextRun]) -> Decimal:
    """The middle of the widest run.

    Where the crop goes once the zoom has been capped to hold that run. It is
    the only position that keeps the thing the cap was spent on, and on a
    lower third or a headline it is close enough to the middle that nothing
    else moves.
    """
    widest = max(runs, key=lambda run: run.right - run.left)
    return _quantise((widest.left + widest.right) / 2)


def _quantise(value: Decimal) -> Decimal:
    """Four places, matching what a frame point carries into the plan.

    Not cosmetic: an unquantised Decimal division produces twenty-eight
    significant figures, and those end up in the filtergraph string, in the
    plan's payload and in every audit record that quotes it.
    """
    return value.quantize(Decimal("0.0001"))
