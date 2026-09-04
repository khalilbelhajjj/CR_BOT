"""Taking the dead air off a chosen cut (SPEC 23, SPEC 24).

**The defect this exists for is at every join in a montage, and it is silence.**
A cut is chosen by segment index - see :mod:`cros.core.content.editor`, where
that decision is argued - and a transcript segment is not a sentence's bounds.
It is what the decoder emitted between two of its own boundaries, and those
boundaries sit in the pause on either side of the speech: routinely a third of a
second before the first word, and often a full second after the last, where the
decoder waited to be sure the sentence had ended.

That silence is invisible in every record CROS keeps. The span is right, the
transcript is right, the plan is right, QC passes. It is only visible in the
file, as a hesitation before every piece and a longer one after it - and a
montage of six pieces carries eleven of them. On a format where a viewer leaves
in the first two seconds, the clip spends its first half-second saying nothing.

**So the boundaries are moved to the words, and only inward.** Nothing here
extends a cut: the segment range the editor chose is the outer limit, and this
tightens inside it. A cut that already begins on its first word is returned
unchanged.

**The pads are the point, not a safety margin.** Cutting exactly on a word's
measured start clips the attack of it - the decoder's boundary is where the
vowel is confidently voiced, not where the lips opened - and cutting on a word's
measured end truncates the trailing consonant and any room tone under it. A cut
that begins a hair early sounds deliberate; one that begins a hair late sounds
like a dropout. The tail pad is the larger of the two for that reason.

**A pause too long to be a decoder's boundary is not touched.** See
:attr:`Pacing.max_trim_s`. The failure this prevents is the one that costs a
whole edit rather than a tenth of a second of it.

**Word timings are not always there.** A transcript decoded before they existed
carries none, and then this returns the span it was given. Nothing is estimated
from a duration and a word count: an estimated boundary would move a real cut by
a guessed amount, which is worse than not moving it.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from itertools import pairwise
from typing import Protocol

from cros.core.content.models import quantize_time


class TimedWord(Protocol):
    """What tightening needs of a word, and nothing else.

    Structural so that the two shapes of word in this codebase - the
    transcript's and the render layer's cue word - both satisfy it without one
    importing the other. Neither of them is this module's business; where the
    speech is, is.
    """

    @property
    def start_s(self) -> Decimal: ...

    @property
    def end_s(self) -> Decimal: ...


@dataclass(frozen=True, slots=True)
class Pacing:
    """How much room a cut leaves around the speech inside it."""

    #: Kept before the first word. See the module docstring: a cut landing on
    #: the measured start clips the attack of the word.
    lead_in_s: Decimal
    #: Kept after the last word. Larger than the lead-in, because a trailing
    #: consonant and the room tone under it both fall after the decoder's
    #: boundary, and a sentence cut off at that boundary sounds like a dropout.
    tail_out_s: Decimal
    #: Below this, the boundary is left where it was. Moving a cut by three
    #: hundredths of a second is inaudible, and the honest reason not to do it
    #: is the record rather than the sound: a clip reporting that it removed
    #: 0.02s of dead air is a clip whose report nobody will read twice.
    min_trim_s: Decimal
    #: **Above this, the boundary is also left where it was** - not clamped to
    #: it, left alone entirely. The pause this module removes is the decoder's
    #: own boundary padding, which is a fraction of a second. A "pause" of
    #: several seconds is something else: a stray word timing from the aligner,
    #: a span of music the transcript has no words for, or a genuine silence the
    #: editor deliberately included. None of those is dead air at a join, and
    #: acting on any of them moves a cut by a large amount for a reason nothing
    #: has checked. Found by a test: a single word mistimed near the end of a
    #: four-second cut tightened it to a tenth of a second, which the piece
    #: floor downstream would then have refused - one bad timing costing the
    #: whole edit.
    max_trim_s: Decimal

    # --- Pauses inside the cut ---------------------------------------------
    #
    # Everything above moves the two ends of one span. These three break the
    # span into several, which is a different claim about the clip and is
    # argued at :func:`cut_pauses`.

    #: The shortest silence between two words that is worth taking out. Below
    #: it, the gap is the rhythm of the sentence rather than a pause in it, and
    #: removing it makes speech sound clipped rather than tight.
    min_pause_s: Decimal
    #: What is left where a pause was. Not zero: two sentences butted directly
    #: together sound like a sentence with a word missing, and the join is what
    #: the viewer would notice rather than the pace. This is the beat a human
    #: editor leaves.
    keep_pause_s: Decimal
    #: The shortest span a split may leave behind. A pause removed either side
    #: of three words produces a cut nobody reads as a cut - it is a stutter -
    #: so a split that would leave less than this is not made.
    min_span_s: Decimal


@dataclass(frozen=True, slots=True)
class Tightened:
    """A span with the silence taken off it, and how much that was."""

    start_s: Decimal
    end_s: Decimal
    #: Seconds removed from the front, from the back, and in total. Carried
    #: rather than recomputed by the caller, because "how much dead air was in
    #: this edit" is the number that says whether this module is earning its
    #: place, and it has to survive into the clip's own record to be asked.
    from_head_s: Decimal
    from_tail_s: Decimal

    @property
    def removed_s(self) -> Decimal:
        return quantize_time(self.from_head_s + self.from_tail_s)

    @property
    def duration_s(self) -> Decimal:
        return quantize_time(self.end_s - self.start_s)


def tighten(
    *,
    start_s: Decimal,
    end_s: Decimal,
    words: Sequence[TimedWord],
    pacing: Pacing,
) -> Tightened:
    """The same cut, beginning where the speech begins and ending where it ends.

    ``words`` are the words the transcriber placed **inside this span**, on the
    same clock the span is on. Words outside it are ignored rather than an
    error: the caller passes a whole segment's words and a span may begin
    part-way through one, which is ordinary rather than wrong.

    Returned unchanged when there are no words in the span at all. That case is
    not only a transcript without timings - it is also a span of pure silence,
    music or applause, and moving its boundaries to words it does not contain
    would produce a cut of nothing at all.
    """
    inside = [word for word in words if word.end_s > start_s and word.start_s < end_s]
    if not inside:
        return Tightened(
            start_s=start_s, end_s=end_s, from_head_s=Decimal("0"), from_tail_s=Decimal("0")
        )

    first = min(word.start_s for word in inside)
    last = max(word.end_s for word in inside)

    # ``max``/``min`` against the original are what make this one-directional.
    # A word whose timing sits outside the span - the aligner is occasionally a
    # few frames out - would otherwise widen the cut into material the editor
    # did not choose.
    head = max(start_s, min(end_s, first - pacing.lead_in_s))
    tail = min(end_s, max(start_s, last + pacing.tail_out_s))

    from_head = quantize_time(head - start_s)
    from_tail = quantize_time(end_s - tail)
    if not pacing.min_trim_s <= from_head <= pacing.max_trim_s:
        head, from_head = start_s, Decimal("0")
    if not pacing.min_trim_s <= from_tail <= pacing.max_trim_s:
        tail, from_tail = end_s, Decimal("0")

    # The last guard. The cap above catches the case that produced it, and this
    # stays because it is cheap and because the two answer different questions:
    # that one asks whether the trim is plausible, this one asks whether what
    # is left is a cut at all. A zero-length cut is not a short clip, it is a
    # plan FFmpeg cannot execute.
    if tail <= head:
        return Tightened(
            start_s=start_s, end_s=end_s, from_head_s=Decimal("0"), from_tail_s=Decimal("0")
        )

    return Tightened(
        start_s=quantize_time(head),
        end_s=quantize_time(tail),
        from_head_s=from_head,
        from_tail_s=from_tail,
    )


# =============================================================================
# The pauses inside a cut
# =============================================================================


def cut_pauses(
    *,
    start_s: Decimal,
    end_s: Decimal,
    words: Sequence[TimedWord],
    pacing: Pacing,
) -> tuple[tuple[Decimal, Decimal], ...]:
    """One cut as the spans that are left once the long pauses are taken out.

    **This is the only thing in the pipeline that makes a clip shorter than the
    speech in it is long**, and it is the difference between a montage that is
    watched and one that is correct. A talking head pauses - to think, to
    breathe, to let a point land - and every one of those seconds is a second in
    which a viewer with a thumb on the screen has nothing to hold them.

    Returned as a tuple of spans and **not** as a shorter single span, because
    that is what actually happens: the material between them is gone, and the
    clip has a join there. Anything that flattened this into one span would be
    claiming a continuous take that the file does not contain.

    Three rules keep it from doing harm:

    **Only real pauses.** ``min_pause_s`` is the line between a pause and the
    rhythm of a sentence. Under it, removing the gap does not tighten speech, it
    clips it.

    **A beat is left where the pause was.** ``keep_pause_s`` rather than zero.
    Two sentences butted directly together sound like one with a word missing,
    and the join becomes the thing the viewer notices instead of the pace.

    **Never into fragments.** A split that would leave a span shorter than
    ``min_span_s`` is not made. Cutting either side of three words produces a
    stutter, not a cut - and each span is a separate decode at render time, so
    the ones that are made should be worth making.

    A cut with no word timings, or none inside it, comes back whole. Nothing
    here infers where a pause is from anything but measured words.
    """
    inside = sorted(
        (word for word in words if word.end_s > start_s and word.start_s < end_s),
        key=lambda word: word.start_s,
    )
    if len(inside) < 2:
        return ((start_s, end_s),)

    half = pacing.keep_pause_s / 2
    spans: list[tuple[Decimal, Decimal]] = []
    cursor = start_s
    for earlier, later in pairwise(inside):
        if later.start_s - earlier.end_s < pacing.min_pause_s:
            continue
        closing = min(end_s, earlier.end_s + half)
        opening = max(start_s, later.start_s - half)
        if opening <= closing:
            continue
        if closing - cursor < pacing.min_span_s or end_s - opening < pacing.min_span_s:
            continue
        spans.append((quantize_time(cursor), quantize_time(closing)))
        cursor = opening

    if not spans:
        return ((start_s, end_s),)
    spans.append((quantize_time(cursor), quantize_time(end_s)))
    return tuple(spans)
