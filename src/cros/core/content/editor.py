"""Choosing what an edited clip is actually made of (SPEC 24).

**Why this module exists, in the operator's words.** The first assembled clip
CROS produced put a "hello" in the middle of the edit and cut wherever eight
seconds happened to end. Their verdict was that there was no intelligence in it
anywhere, and they were right: nothing in the pipeline had ever *read* the
footage. The moment detector scores silence and duration - it finds a passage
that starts and ends at a pause, which is a fact about the waveform and says
nothing about whether the passage is worth watching. Taking the first eight
seconds of each was arbitrary on top of arbitrary.

So this is the missing layer, and it is deliberately small: given every
transcript segment of every candidate file, and what the campaign is for,
decide **which segments** go in the clip, **in what order**, and **why each
one is there**. Everything downstream - the plan, the renderer, QC - already
works and is untouched.

**The one design decision that fixes the cutting itself.** The model does not
choose seconds. It chooses *segment ranges by index*, and this module turns an
index range into the timestamps the transcriber recorded for those exact
segments. A cut therefore lands on a boundary the transcriber heard, never
inside a word, and no amount of the model guessing badly can produce a
mid-sentence join. It also makes the decision checkable: an index either
exists or it does not, where a returned timestamp would have to be believed.

**What the model is asked for beyond the cuts.** A role for every piece - the
hook, the substance, the payoff - and a sentence saying why. Not decoration:
an edit whose author cannot say what the third shot is doing there is the edit
that put "hello" in the middle, and requiring the sentence is what makes that
visible before it is rendered rather than after it is watched.

**Length is an outcome, not a setting.** The operator's point that a 15s short
can be stronger than 40s is right, so the model is given a window and told to
use only what earns its place. The floor and ceiling still bind - they come
from the brief and the policy - but nothing pads to reach them.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any, Final

from cros.core.content.models import quantize_time
from cros.core.content.pacing import Pacing, cut_pauses
from cros.core.content.pacing import tighten as pacing_tighten
from cros.core.errors import ProviderError

#: How many transcript segments of one file are offered to the model. Enough to
#: cover a ten-minute talk at a few seconds a segment, small enough that eleven
#: files still fit in one prompt.
MAX_SEGMENTS_PER_SOURCE: Final[int] = 400

#: The longest a single piece may be, whatever the model asks for. A piece that
#: runs a third of the clip is not an edit, it is the old single-slice clip
#: with decoration - which is the thing this module exists to stop producing.
#: Matches ``originality.max_straight_share`` in the render policy, which TikTok's
#: 2026-10-31 strike for unoriginal content made a gate on approval: an edit
#: refused here is cheaper than a clip refused after it is rendered.
MAX_PIECE_SHARE: Final[Decimal] = Decimal("0.4")


class PieceRole(StrEnum):
    """What a piece is doing in the clip.

    A closed set, because "the model may name any role" would let it label
    everything ``CONTEXT`` and never be wrong. These are the parts a short
    actually has.
    """

    #: The first seconds. Its only job is that the next second gets watched.
    HOOK = "HOOK"
    #: The claim, the demonstration, the number - what the clip is about.
    SUBSTANCE = "SUBSTANCE"
    #: The turn: the objection answered, the surprising consequence.
    TURN = "TURN"
    #: The close. What the viewer is left holding.
    PAYOFF = "PAYOFF"


@dataclass(frozen=True, slots=True)
class Word:
    """One word inside a segment, where the transcriber placed it.

    Not offered to the model and never will be: the whole design of this module
    is that the model chooses *segments* and the timestamps come from the
    transcriber, which is what makes a mid-word cut impossible rather than
    unlikely. These are read afterwards, by :mod:`cros.core.content.pacing`, to
    find where inside the chosen segments the speech actually starts and stops.
    """

    start_s: Decimal
    end_s: Decimal


@dataclass(frozen=True, slots=True)
class Segment:
    """One transcript segment, as the transcriber recorded it."""

    index: int
    start_s: Decimal
    end_s: Decimal
    text: str
    #: Empty for a transcript decoded before word timings existed. Everything
    #: that reads them treats empty as "unknown", never as "no speech".
    words: tuple[Word, ...] = ()

    @property
    def duration_s(self) -> Decimal:
        return quantize_time(self.end_s - self.start_s)


@dataclass(frozen=True, slots=True)
class SourceTranscript:
    """One candidate file and everything said in it."""

    #: Stable within one decision. The model refers to sources by this number,
    #: never by a UUID it would have to copy correctly.
    number: int
    label: str
    segments: tuple[Segment, ...]

    def __post_init__(self) -> None:
        if not self.segments:
            raise ValueError(f"source {self.number} has no transcript segments")

    @property
    def duration_s(self) -> Decimal:
        return quantize_time(self.segments[-1].end_s - self.segments[0].start_s)


@dataclass(frozen=True, slots=True)
class EditPiece:
    """One chosen span, with the reason it was chosen."""

    source_number: int
    first_segment: int
    last_segment: int
    start_s: Decimal
    end_s: Decimal
    role: PieceRole
    why: str
    #: What is said in it, joined. Carried so a human reviewing the decision
    #: reads the words rather than a pair of timestamps.
    text: str
    #: Seconds of silence taken off the ends of this cut - see
    #: :mod:`cros.core.content.pacing`. Zero when there was none to take, and
    #: zero when the transcript carries no word timings to find it with. Kept on
    #: the piece because it is the difference between the span the model chose
    #: and the span that will be rendered, and a difference nobody records is a
    #: difference nobody can review.
    trimmed_s: Decimal = Decimal("0")
    #: What this piece is actually rendered as. One span is the ordinary case
    #: and equals ``(start_s, end_s)``; several means the long pauses inside it
    #: were taken out and a beat left where each one was.
    #:
    #: ``start_s`` and ``end_s`` stay the piece's outer bounds either way, so
    #: everything that only wants to know *where in the source this passage is*
    #: - the audit, the review card, the stored row - keeps working unchanged.
    spans: tuple[tuple[Decimal, Decimal], ...] = ()

    def __post_init__(self) -> None:
        if not self.spans:
            object.__setattr__(self, "spans", ((self.start_s, self.end_s),))

    @property
    def duration_s(self) -> Decimal:
        """**The time this piece occupies in the clip**, which is the sum of its
        spans and not the distance between its ends. Once a pause is taken out
        of the middle, those two numbers differ - and every ceiling, floor and
        total in this module is about how long the clip runs."""
        return quantize_time(sum((end - start for start, end in self.spans), Decimal(0)))

    @property
    def pauses_removed(self) -> int:
        return len(self.spans) - 1


@dataclass(frozen=True, slots=True)
class EditDecision:
    """The finished editorial decision: what to cut, in what order, and why."""

    pieces: tuple[EditPiece, ...]
    #: One line saying what this clip is, in the model's words. Becomes the
    #: clip's reason, which is what an operator sees in a list.
    premise: str
    #: The caption to post with it, honouring whatever the brief demands.
    caption: str
    #: The line burned over the opening seconds, in the model's words. Empty
    #: when the model was not asked for one - the field is the clip's, not the
    #: template's, and a template that burns no card never asks.
    hook_card: str = ""
    #: How many pieces were dropped to fit the ceiling. Recorded rather than
    #: absorbed: a clip that is not quite what the model chose should say so.
    dropped_for_ceiling: int = 0

    @property
    def duration_s(self) -> Decimal:
        return quantize_time(sum((piece.duration_s for piece in self.pieces), Decimal(0)))

    @property
    def trimmed_s(self) -> Decimal:
        """Dead air taken off the ends of the cuts, across the whole edit."""
        return quantize_time(sum((piece.trimmed_s for piece in self.pieces), Decimal(0)))

    def describe(self) -> str:
        roles = " -> ".join(piece.role.value for piece in self.pieces)
        head = f"{self.duration_s}s in {len(self.pieces)} cuts: {roles}."
        if self.dropped_for_ceiling:
            head += f" {self.dropped_for_ceiling} piece(s) dropped to fit the ceiling."
        if self.trimmed_s:
            pauses = sum(piece.pauses_removed for piece in self.pieces)
            where = "off the joins" if not pauses else f"out of it, {pauses} from mid-sentence"
            head += f" {self.trimmed_s}s of silence trimmed {where}."
        return f"{head} {self.premise}"


def segments_of(raw: list[dict[str, Any]]) -> tuple[Segment, ...]:
    """Read stored transcript segments, dropping ones with nothing in them.

    A transcriber emits empty and whitespace-only segments over music and
    silence. They are real timestamps and they are not sentences, so offering
    them as choices would let the model pick a cut whose text is "".
    """
    out: list[Segment] = []
    for entry in raw:
        text = str(entry.get("text") or "").strip()
        if not text:
            continue
        out.append(
            Segment(
                index=len(out),
                start_s=quantize_time(Decimal(str(entry["start_s"]))),
                end_s=quantize_time(Decimal(str(entry["end_s"]))),
                text=text,
                words=_words_of(entry.get("words")),
            )
        )
    return tuple(out[:MAX_SEGMENTS_PER_SOURCE])


def _words_of(raw: Any) -> tuple[Word, ...]:
    """The stored word timings of one segment, and none where they are absent.

    Unreadable entries are skipped rather than refused, which is the same call
    the transcript store makes about the same data and for the same reason: a
    word decides where a boundary is nudged to, so the cost of losing one is a
    cut a tenth of a second looser than it could have been. Refusing would cost
    the clip.
    """
    if not isinstance(raw, list):
        return ()
    words: list[Word] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        try:
            start = quantize_time(Decimal(str(entry["start_s"])))
            end = quantize_time(Decimal(str(entry["end_s"])))
        except (KeyError, TypeError, ValueError, InvalidOperation):
            continue
        if end >= start:
            words.append(Word(start_s=start, end_s=end))
    return tuple(words)


def parse_decision(
    payload: dict[str, Any],
    *,
    sources: tuple[SourceTranscript, ...],
    min_piece_s: Decimal,
    min_total_s: Decimal,
    max_total_s: Decimal,
    max_hook_chars: int | None = None,
    pacing: Pacing | None = None,
) -> EditDecision:
    """Turn the model's answer into cuts, or refuse and say what was wrong.

    **Every check here exists because the alternative is a silently bad clip.**
    A model that invents a source number, inverts a range or asks for a piece
    that is two words long will produce a plan the renderer executes perfectly,
    and the defect is only visible to whoever watches the result. So the answer
    is validated against the segments that were actually offered, and a failure
    is a refusal rather than a repair: quietly clamping a bad range would hide
    exactly the case where the model did not understand the material.
    """
    by_number = {source.number: source for source in sources}
    raw_pieces = payload.get("pieces")
    if not isinstance(raw_pieces, list) or not raw_pieces:
        raise ProviderError(
            "The editor returned no pieces",
            remediation="the model must choose at least two segment ranges",
        )
    if len(raw_pieces) < 2:
        raise ProviderError(
            "The editor returned a single piece, which is not an edit",
            pieces=len(raw_pieces),
        )

    pieces: list[EditPiece] = []
    for position, entry in enumerate(raw_pieces, start=1):
        if not isinstance(entry, dict):
            raise ProviderError(f"Piece {position} is not an object")

        number = _int(entry, "source", position)
        source = by_number.get(number)
        if source is None:
            raise ProviderError(
                f"Piece {position} names source {number}, which was not offered",
                offered=sorted(by_number),
            )

        first = _int(entry, "first_segment", position)
        last = _int(entry, "last_segment", position)
        if not 0 <= first < len(source.segments) or not 0 <= last < len(source.segments):
            raise ProviderError(
                f"Piece {position} names segments outside source {number}",
                available=f"0..{len(source.segments) - 1}",
                asked=f"{first}..{last}",
            )
        if last < first:
            raise ProviderError(
                f"Piece {position} ends before it begins",
                first_segment=first,
                last_segment=last,
            )

        # The timestamps are the transcriber's, never the model's. This is the
        # line that makes a mid-word cut impossible rather than unlikely.
        start_s = source.segments[first].start_s
        end_s = source.segments[last].end_s
        # **Before the floor is checked, not after.** A four-second segment
        # range holding two and a half seconds of speech is a two-and-a-half
        # second piece, and the floor is there to keep a cut long enough to be
        # heard as a cut. Checking the untightened span would let silence count
        # towards it - which is the same as having no floor for the pieces that
        # need one most.
        trimmed = Decimal("0")
        spans: tuple[tuple[Decimal, Decimal], ...] = ((start_s, end_s),)
        if pacing is not None:
            piece_words = [
                word for segment in source.segments[first : last + 1] for word in segment.words
            ]
            chosen = pacing_tighten(start_s=start_s, end_s=end_s, words=piece_words, pacing=pacing)
            start_s, end_s, trimmed = chosen.start_s, chosen.end_s, chosen.removed_s
            # The ends first, then the middle. Order matters: cutting the
            # pauses out of a span that still carries its leading silence would
            # find that silence as a gap before the first word and leave a beat
            # of it behind, when the whole of it should go.
            spans = cut_pauses(start_s=start_s, end_s=end_s, words=piece_words, pacing=pacing)
            trimmed = quantize_time(
                trimmed
                + (end_s - start_s)
                - sum((span_end - span_start for span_start, span_end in spans), Decimal(0))
            )
        duration = quantize_time(sum((end - start for start, end in spans), Decimal(0)))
        if duration < min_piece_s:
            raise ProviderError(
                f"Piece {position} runs {duration}s, below the {min_piece_s}s floor",
                remediation="widen the segment range, or drop the piece",
            )

        role = entry.get("role")
        if role not in {member.value for member in PieceRole}:
            raise ProviderError(
                f"Piece {position} has no usable role",
                role=str(role),
                allowed=sorted(member.value for member in PieceRole),
            )

        why = str(entry.get("why") or "").strip()
        if not why:
            raise ProviderError(
                f"Piece {position} carries no reason",
                remediation=(
                    "every cut has to say what it is doing there; a piece nobody "
                    "can justify is the piece that puts a greeting in the middle"
                ),
            )

        pieces.append(
            EditPiece(
                source_number=number,
                first_segment=first,
                last_segment=last,
                start_s=start_s,
                end_s=end_s,
                role=PieceRole(role),
                why=why,
                text=" ".join(segment.text for segment in source.segments[first : last + 1]),
                trimmed_s=trimmed,
                spans=spans,
            )
        )

    total = quantize_time(sum((piece.duration_s for piece in pieces), Decimal(0)))

    # **Over the ceiling is trimmed, not refused, and only in one direction.**
    # The model is choosing segments, not adding up their durations, so a clip
    # that lands a few seconds long is an arithmetic slip rather than a failure
    # to understand the footage - which is what every other check here catches.
    # What is dropped is the last SUBSTANCE piece and never the hook or the
    # payoff: those two are the structure, and a clip that loses its ending to
    # fit a ceiling is worse than one that is three seconds long.
    dropped = 0
    while total > max_total_s:
        droppable = [
            index
            for index, piece in enumerate(pieces)
            if piece.role in (PieceRole.SUBSTANCE, PieceRole.TURN)
        ]
        if not droppable or len(pieces) <= 2:
            raise ProviderError(
                f"The edit totals {total}s, above the {max_total_s}s ceiling",
                remediation=(
                    "only the hook and the payoff are left, so nothing can be "
                    "dropped without losing the shape of the clip"
                ),
            )
        pieces.pop(droppable[-1])
        dropped += 1
        total = quantize_time(sum((piece.duration_s for piece in pieces), Decimal(0)))

    if total < min_total_s:
        raise ProviderError(
            f"The edit totals {total}s, below the {min_total_s}s floor",
            remediation="choose another piece rather than stretching one",
        )
    longest = max(piece.duration_s for piece in pieces)
    if total > 0 and longest / total > MAX_PIECE_SHARE:
        raise ProviderError(
            f"One piece is {longest}s of a {total}s clip",
            remediation=(
                "an edit whose longest cut is more than 40% of it is a single "
                "slice with decoration; split it or choose differently"
            ),
        )

    if pieces[0].role is not PieceRole.HOOK:
        raise ProviderError(
            "The edit does not open on a hook",
            opens_with=pieces[0].role.value,
            remediation="the first piece decides whether the second is watched",
        )

    premise = str(payload.get("premise") or "").strip()
    if not premise:
        raise ProviderError("The editor did not say what the clip is")

    # **Refused rather than shortened, and only when one was asked for.**
    # ``max_hook_chars`` is the render policy's, and it is a reading time
    # expressed in characters - so an over-long hook is not a formatting problem
    # to trim away, it is a promise that cannot be read before the clip has
    # moved on. Cutting it here would produce a card ending mid-word, and the
    # renderer would burn it faithfully.
    hook = str(payload.get("hook_card") or "").strip()
    if max_hook_chars is not None:
        if not hook:
            raise ProviderError(
                "The editor did not write the hook card",
                remediation=(
                    "the template burns a line over the opening seconds and the words "
                    "for it are the clip's; there is nowhere else to get them"
                ),
            )
        if len(hook) > max_hook_chars:
            raise ProviderError(
                f"The hook card is {len(hook)} characters and at most "
                f"{max_hook_chars} can be read while it is on screen",
                hook_card=hook,
                remediation="a shorter hook, not a smaller font",
            )

    return EditDecision(
        pieces=tuple(pieces),
        premise=premise,
        caption=str(payload.get("caption") or "").strip(),
        hook_card=hook,
        dropped_for_ceiling=dropped,
    )


def _int(entry: dict[str, Any], field: str, position: int) -> int:
    try:
        return int(entry[field])
    except (KeyError, TypeError, ValueError) as exc:
        raise ProviderError(f"Piece {position} has no usable {field}") from exc
