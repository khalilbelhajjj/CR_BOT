"""When the picture should punch in, and by how much (SPEC 24).

Pure, and separate from everything that measures, for the reason
:mod:`cros.core.render.framing` is: what the audio did is a fact about a file,
and whether that is worth a zoom is a judgement that has to be arguable,
testable and identical on every run.

**What a punch-in is for.** A cut that holds one framing for forty seconds is
read as a recording; the same cut with the frame tightening on the line that
matters is read as an edit. The move is small - a tenth to a fifth - and it is
the *change* that holds attention, not the size.

**The judgement is mostly about refusing.** A zoom on every sentence is a
zoom nobody sees, and worse, it is the seasick effect that reads as a fault in
the file. So a punch has to earn itself twice over:

- **The audio has to rise.** A sentence beginning is not evidence of anything -
  there are twelve of them a minute. A sentence beginning *where the speaker
  gets louder than they have been* is where a human editor cuts, and the
  loudness envelope is the only signal in this codebase that can say so.
- **And it has to have been a while.** ``min_gap_s`` since the last punch, and
  a ceiling of ``max_punches`` across the cut. Both are absolute rather than
  proportional: attention does not scale with duration, and a ten-second cut
  with four zooms in it is the same mistake as a sixty-second cut with
  twenty-four.

**A punch is a ramp and then a hold, never a hold and then a release.** It
tightens over ``attack_s`` - fast enough to register, slow enough not to be a
glitch - and then stays. Zooming back out is what makes footage breathe in and
out like a bad slideshow; the next cut is where the frame returns to normal,
because a cut is where the eye expects a change anyway.

**And it declines entirely.** No envelope, no words, a cut too short to hold a
move, or nothing that rises: the result is ``()``, the renderer emits no zoom
filter at all, and the clip is byte-for-byte the one it rendered before this
module existed. That is the same contract ``plan_path`` keeps, and it is what
makes a feature like this safe to turn on.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from cros.core.content.models import quantize_time
from cros.core.ports.transcription import TranscriptWord
from cros.core.render.models import ZoomPoint

#: What no zoom is. Named rather than written as ``1`` in six places, because
#: the whole design turns on this being the fallback and on the renderer being
#: able to recognise a path that never leaves it.
UNZOOMED: Decimal = Decimal("1")


@dataclass(frozen=True, slots=True)
class LoudnessEnvelope:
    """How loud the source was, sampled evenly, on the **source's** clock.

    Deliberately not a full audio analysis. One number per window - the RMS of
    that window, in dBFS - is everything this module can act on, and anything
    richer would be a signal somebody has to justify. ``at_s`` is derived from
    the index and ``window_s`` rather than stored per sample: an envelope is
    tens of thousands of points and a tuple of pairs is most of a megabyte for
    no information.
    """

    #: RMS per window, in dBFS. Silence is a large negative number, not zero.
    levels: tuple[Decimal, ...]
    start_s: Decimal
    window_s: Decimal

    def at(self, when_s: Decimal) -> Decimal | None:
        """The level covering that instant, or ``None`` outside the envelope."""
        if self.window_s <= 0 or not self.levels:
            return None
        index = int((when_s - self.start_s) / self.window_s)
        if index < 0 or index >= len(self.levels):
            return None
        return self.levels[index]

    def between(self, from_s: Decimal, to_s: Decimal) -> tuple[Decimal, ...]:
        """Every level in ``[from_s, to_s)``, which may be empty."""
        if self.window_s <= 0 or not self.levels or to_s <= from_s:
            return ()
        first = max(0, int((from_s - self.start_s) / self.window_s))
        last = min(len(self.levels), int((to_s - self.start_s) / self.window_s) + 1)
        return self.levels[first:last] if last > first else ()


@dataclass(frozen=True, slots=True)
class ZoomRules:
    """When the frame may tighten, by how much, and how often."""

    #: How much louder than the cut's own median a window has to be before it
    #: counts as a rise, in dB. Relative to the cut and not to an absolute
    #: level, because a quietly recorded interview and a shouted podcast have
    #: the same shape and different floors.
    rise_db: Decimal
    #: How tight the punch goes. ``1.12`` is what an editor reaches for and
    #: ``1.25`` is where a 1080-wide source starts to look soft on a phone.
    scale: Decimal
    #: How long the tightening takes. Short enough to register as a cut in
    #: energy, long enough not to read as a dropped frame.
    attack_s: Decimal
    #: The floor between two punches.
    min_gap_s: Decimal
    #: The ceiling across one cut, whatever its length.
    max_punches: int
    #: A cut shorter than this gets no punch at all: there is nowhere to put
    #: the ramp and nothing after it to hold.
    min_cut_s: Decimal


def plan_zoom(
    words: Sequence[TranscriptWord],
    envelope: LoudnessEnvelope | None,
    *,
    start_s: Decimal,
    end_s: Decimal,
    rules: ZoomRules,
) -> tuple[ZoomPoint, ...]:
    """The zoom's path across one cut, or nothing at all.

    ``words`` and ``envelope`` are on the **source's** clock and the returned
    points are on the **cut's**, which begins at zero - the same rebasing
    ``plan_path`` does, and for the same reason: the renderer sees frames that
    the input seek has already moved, and an expression in source seconds would
    place every move minutes from where it belongs.

    Returns ``()`` when the frame should not move, which is a real and common
    answer:

    * there is no envelope, because the audio could not be measured;
    * the cut is shorter than ``min_cut_s``;
    * no word both begins a phrase and lands on a rise.
    """
    span = end_s - start_s
    if envelope is None or span < rules.min_cut_s:
        return ()

    levels = envelope.between(start_s, end_s)
    if len(levels) < 4:
        # Fewer windows than this is not an envelope, it is a handful of
        # numbers, and a median of three is not a floor worth comparing to.
        return ()
    floor = _median(list(levels))

    candidates = _phrase_starts(words, start_s=start_s, end_s=end_s)
    punches: list[Decimal] = []
    for when_s in candidates:
        if len(punches) >= rules.max_punches:
            break
        if punches and when_s - punches[-1] < rules.min_gap_s:
            continue
        # The word's own window is not the measurement: a phrase opens on a
        # consonant and the energy arrives a beat later. The loudest window in
        # the first half-second of the phrase is what "they got louder" means.
        ahead = envelope.between(when_s, when_s + Decimal("0.5"))
        if not ahead or max(ahead) - floor < rules.rise_db:
            continue
        if when_s + rules.attack_s >= end_s:
            # No room to complete the ramp before the cut ends. A punch that is
            # still moving when the frame changes is the one that reads as a
            # glitch rather than as an edit.
            continue
        punches.append(when_s)

    if not punches:
        return ()

    points: list[ZoomPoint] = [ZoomPoint(at_s=Decimal("0"), scale=UNZOOMED)]
    held = UNZOOMED
    for when_s in punches:
        begins = max(Decimal("0"), quantize_time(when_s - start_s))
        ends = quantize_time(begins + rules.attack_s)
        if begins <= points[-1].at_s:
            continue
        # Alternating: each punch tightens from wherever the last one left the
        # frame, and returns to normal on the next one. Two tightenings in a
        # row would compound to 1.25 and then 1.56, which is a crop into
        # mush - and holding forever would leave the whole back half tight.
        target = UNZOOMED if held != UNZOOMED else rules.scale
        points.append(ZoomPoint(at_s=begins, scale=held))
        points.append(ZoomPoint(at_s=ends, scale=target))
        held = target

    return tuple(points) if len(points) > 1 else ()


def _phrase_starts(
    words: Sequence[TranscriptWord], *, start_s: Decimal, end_s: Decimal
) -> list[Decimal]:
    """Where a phrase begins inside the cut, in time order.

    Two things count, and neither of them is punctuation on its own. **A pause**
    of a third of a second or more is a phrase boundary in any language and in
    any transcript, including the ones faster-whisper punctuates badly. **A
    sentence-ending mark** on the previous word is the other, and it is checked
    on the previous word rather than on this one because what is wanted is the
    word *after* the full stop.

    The first word of the cut is deliberately not a candidate. The cut itself
    is already a change of frame; punching in on top of it doubles the event
    and neither half reads.
    """
    inside = [
        word
        for word in words
        if start_s <= Decimal(str(word.start_s)) < end_s and word.text.strip()
    ]
    starts: list[Decimal] = []
    for index in range(1, len(inside)):
        previous, word = inside[index - 1], inside[index]
        gap = Decimal(str(word.start_s)) - Decimal(str(previous.end_s))
        ended = previous.text.strip().endswith((".", "!", "?", ":", "…"))
        if gap >= Decimal("0.35") or ended:
            starts.append(quantize_time(Decimal(str(word.start_s))))
    return starts


def _median(values: list[Decimal]) -> Decimal:
    """The middle value, and the lower of the two when there is no middle.

    A median rather than a mean, for the reason medians are used throughout
    this package: one clipped window or one second of silence pulls a mean
    across the whole cut and does not move a median at all.
    """
    ordered = sorted(values)
    return ordered[len(ordered) // 2] if len(ordered) % 2 else ordered[len(ordered) // 2 - 1]
