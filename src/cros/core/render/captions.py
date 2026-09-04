"""Putting the transcript's words on an edit's clock (SPEC 24).

A trimmed clip has one source and one timeline, so its cues need only shifting.
An assembled clip has neither: four cuts from two files play back to back, and
the transcript segments behind them are timed against the files they came from.
Burning those times over the finished video puts a sentence on screen minutes
after it was said, over a shot from a different recording.

Until this module existed the planner **refused** captions on an edit for that
reason, and the refusal was honest as far as it went. What it left behind was a
format nobody can post: a montage with no words, on platforms where the sound is
off by default. Every clip CROS cut for the campaign that pays the most came out
that way.

The re-timing is arithmetic, not a guess, which is why it belongs here rather
than in a renderer: each piece plays for exactly as long as its span, so the
output time of anything inside piece *i* is its offset into that span plus the
duration of every piece before it.

**The words inside a cue are moved by the same arithmetic**, and they have to
be: a caption that highlights the word being spoken is only better than a still
one while the highlight is on the right word, and a montage is where it would go
wrong - four pieces from two files, each with its own idea of what time it is.
The two are re-timed together here rather than in two places for exactly that
reason.
"""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal

from cros.core.content.models import quantize_time
from cros.core.render.models import CaptionCue, CueWord, Span

#: Below this, a cue is a flash rather than a caption. A join lands wherever the
#: editor put it, so the first and last segment of every piece are usually cut
#: part-way through; a fragment that is on screen for a tenth of a second reads
#: as a rendering fault, and there are as many of them as there are joins.
MIN_CUE_S: Decimal = Decimal("0.4")


def retime(pieces: Sequence[tuple[Sequence[CaptionCue], Span]]) -> tuple[CaptionCue, ...]:
    """The cues of every piece, on the finished clip's timeline, in play order.

    ``pieces`` pairs each piece's cues - timed against **its own source** - with
    the span being taken from it. The order is the order they play.

    Cues are **clipped to the span, not dropped for crossing it**, and that is
    the decision worth arguing. A piece keeps its own audio, so a cut through
    the middle of a sentence is heard as well as seen: half the sentence is
    genuinely what the viewer gets, and a caption showing all of it would be
    subtitling words that are not in the file. Matching the audio is the only
    rule that stays true at every join.

    What *is* dropped is the sliver - see :data:`MIN_CUE_S`.

    Times are quantised the way every other time in the render layer is, so a
    plan, an audit payload and an ASS file all say the same number rather than
    three roundings of it.
    """
    retimed: list[CaptionCue] = []
    offset = Decimal("0")

    for cues, span in pieces:
        for cue in cues:
            start = max(cue.start_s, span.start_s)
            end = min(cue.end_s, span.end_s)
            if end - start < MIN_CUE_S:
                continue
            shift = offset - span.start_s
            retimed.append(
                CaptionCue(
                    start_s=quantize_time(start + shift),
                    end_s=quantize_time(end + shift),
                    text=cue.text,
                    words=_words_in(cue.words, start=start, end=end, shift=shift),
                )
            )
        offset += span.end_s - span.start_s

    return tuple(retimed)


def _words_in(
    words: Sequence[CueWord], *, start: Decimal, end: Decimal, shift: Decimal
) -> tuple[CueWord, ...]:
    """The words the viewer actually hears in this piece, on the clip's clock.

    **A word is kept or dropped whole, where a cue is clipped.** The difference
    is what each one is for. A cue is a line of text and half a line is still
    readable, so clipping it to the audio is right. A word is one highlight
    step; a word clipped to the join would light up for the fifty milliseconds
    of it that survived and then hand over, which reads as the caption
    stuttering at every cut. So the test is where the word's *middle* falls -
    if most of it is heard it belongs to this piece, and if it is not it belongs
    to neither.

    What is kept is then clamped into the cue's own window, because a word may
    straddle the boundary by a few frames and a highlight is not allowed to
    start before the line it is part of appears.
    """
    kept: list[CueWord] = []
    for word in words:
        middle = (word.start_s + word.end_s) / 2
        if not (start <= middle < end):
            continue
        word_start = max(start, min(end, word.start_s))
        word_end = max(word_start, min(end, word.end_s))
        kept.append(
            CueWord(
                start_s=quantize_time(word_start + shift),
                end_s=quantize_time(word_end + shift),
                text=word.text,
            )
        )
    return tuple(kept)
