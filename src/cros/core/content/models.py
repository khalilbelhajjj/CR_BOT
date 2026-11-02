"""What a detected moment is, and what it is allowed to claim (SPEC 23).

The type that matters here is :class:`Moment`, and the field that needs the most
care is its ``score``.

**A moment's score is a ranking key. It is not a prediction.** It orders the
candidate spans of one asset against each other so the best few can be cut
first. It does not say a clip will be watched, finished, accepted or paid for -
CROS has no post history, so any such number would be invented, exactly as an
expected-views forecast would be in the economic engine. The same rule, applied
to a different question.

What the score *is* made of is carried on the moment itself: every
:class:`SignalScore` records the value, the weight and a sentence saying what
was measured. A moment can therefore be checked by hand against the transcript
it came from, which is the property that separates a ranking key from a guess.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum
from typing import Any

#: Scores, signal values and weights are all carried at six decimal places, so
#: two runs over the same transcript produce byte-identical numbers.
SCORE_QUANT = Decimal("0.000001")
#: Times in seconds. Milliseconds are the finest granularity any transcriber
#: reports and the finest FFmpeg will be asked to cut on.
TIME_QUANT = Decimal("0.001")


def quantize_score(value: Decimal) -> Decimal:
    return value.quantize(SCORE_QUANT, ROUND_HALF_UP)


def quantize_time(value: Decimal) -> Decimal:
    return value.quantize(TIME_QUANT, ROUND_HALF_UP)


class SignalCode(StrEnum):
    """The signals the detector computes.

    Every one is derivable from the transcript and the brief alone. There is
    deliberately no signal for excitement, emotion or virality: those cannot be
    computed from a transcript without inventing them, and an invented signal
    with a plausible name is worse than a missing one.

    ``cros.core.policies.content_loader.SIGNAL_CODES`` must name exactly these,
    and a unit test asserts it - a signal present here and absent there would be
    silently unweighted.
    """

    #: How close the span is to the target clip length.
    DURATION_FIT = "duration_fit"
    #: Whether it starts and ends at a pause or the edge of the media.
    BOUNDARY_CLEANLINESS = "boundary_cleanliness"
    #: Whether the text itself begins and ends as a whole sentence.
    SENTENCE_COMPLETENESS = "sentence_completeness"
    #: Words per second, scored against a band rather than a maximum.
    SPEECH_DENSITY = "speech_density"
    #: The transcriber's own mean confidence. Available only when every segment
    #: in the span reports one.
    ASR_CONFIDENCE = "asr_confidence"
    #: How much of what the brief requires is actually said in the span.
    #: Available only when the brief requires something.
    KEYWORD_COVERAGE = "keyword_coverage"
    #: How strongly the span opens: a question, a number, a claim, a turn -
    #: and none of the openings that sink one. Read off the words of its first
    #: seconds by :mod:`cros.core.content.strength`, every rule named in the
    #: detail. Not excitement: whether those words are on the page.
    HOOK_STRENGTH = "hook_strength"

    # --- Footage nobody speaks over -----------------------------------------
    #
    # Computed by :mod:`cros.core.content.action` from the loudness envelope
    # rather than from a transcript, because gameplay has no transcript to
    # compute anything from. They are as derivable and as checkable as the six
    # above - a person with the file and a level meter can reproduce both - and
    # the rule that forbids a signal for excitement or virality still stands:
    # neither of these claims the play was good, only that the sound got loud.

    #: How far the span's mean level sits above the asset's own median.
    ACTION_INTENSITY = "action_intensity"
    #: How much louder the span opens than the second before it.
    ACTION_ONSET = "action_onset"


class DetectionImpact(StrEnum):
    """What a factor does to the detection.

    Only two, and the missing third is the point: detection has no equivalent of
    the economic engine's ``REJECTION``. Finding no moments in an asset is not a
    verdict against the asset - it is an empty index, and the asset still
    reaches ``INDEXED``. Nothing here is terminal, so nothing here pretends to
    be.
    """

    #: Reported, changes nothing. Most of the value of a detection is in these:
    #: they are what an operator overrules an empty result on.
    DISCLOSURE = "DISCLOSURE"
    #: The detector declined to look, or could only look partially. The asset is
    #: indexed with whatever was found and a human is told what was not done.
    REFUSAL = "REFUSAL"


@dataclass(frozen=True, slots=True)
class DetectionFactor:
    """One reason the detection came out the way it did."""

    code: str
    label: str
    impact: DetectionImpact
    detail: str

    def payload(self) -> dict[str, str]:
        return {
            "code": self.code,
            "label": self.label,
            "impact": self.impact.value,
            "detail": self.detail,
        }


@dataclass(frozen=True, slots=True)
class SignalScore:
    """One component of a moment's score, with what it measured.

    ``value`` is in [0, 1]. ``weight`` comes from the content policy. Both are
    carried rather than folded away, because "0.82" explains nothing and
    "ends mid-sentence, so half the boundary credit was withheld" explains
    everything.
    """

    code: SignalCode
    value: Decimal
    weight: Decimal
    detail: str

    def __post_init__(self) -> None:
        if not (0 <= self.value <= 1):
            raise ValueError(f"{self.code.value} value must be in [0, 1], got {self.value}")
        if self.weight < 0:
            raise ValueError(f"{self.code.value} weight must not be negative, got {self.weight}")

    @property
    def contribution(self) -> Decimal:
        return self.value * self.weight

    def payload(self) -> dict[str, str]:
        return {
            "code": self.code.value,
            "value": str(self.value),
            "weight": str(self.weight),
            "detail": self.detail,
        }


@dataclass(frozen=True, slots=True)
class Moment:
    """One span of an asset worth cutting, and why it was ranked where it was.

    Times are ``Decimal`` seconds rather than ``float``. The transcript supplies
    floats, they are converted once at the boundary, and everything downstream -
    the score, the audit payload, eventually the FFmpeg seek - reads the same
    exact value. A cut point that differs in the last bit between the record and
    the render is a cut point nobody can reproduce.
    """

    start_s: Decimal
    end_s: Decimal
    #: Index of the first and last transcript segment covered, both inclusive.
    #: They are what lets a moment be re-derived from the stored transcript.
    segment_start: int
    segment_end: int
    #: Weighted mean of the signals present, in [0, 1]. A ranking key.
    score: Decimal
    signals: tuple[SignalScore, ...]
    excerpt: str
    word_count: int
    detector_version: str
    #: What the model judge said of this moment - "8/10 - a contradiction" -
    #: when one read it. Then ``score`` is the blend of the signals and that
    #: rating, half each; empty means ``score`` is the signals alone.
    judge: str = ""

    def __post_init__(self) -> None:
        if self.start_s < 0:
            raise ValueError(f"start_s must be >= 0, got {self.start_s}")
        if self.end_s <= self.start_s:
            raise ValueError(f"end_s ({self.end_s}) must be after start_s ({self.start_s})")
        if self.segment_end < self.segment_start:
            raise ValueError(
                f"segment_end ({self.segment_end}) precedes segment_start ({self.segment_start})"
            )

    # --- Queries ------------------------------------------------------------

    @property
    def duration_s(self) -> Decimal:
        return self.end_s - self.start_s

    @property
    def segment_count(self) -> int:
        return self.segment_end - self.segment_start + 1

    def signal(self, code: SignalCode) -> SignalScore | None:
        """One signal, or ``None`` when it was not available for this asset."""
        return next((s for s in self.signals if s.code is code), None)

    def overlap_s(self, other: Moment) -> Decimal:
        """Seconds these two moments share. Zero when they are disjoint."""
        start = max(self.start_s, other.start_s)
        end = min(self.end_s, other.end_s)
        return end - start if end > start else Decimal("0")

    def overlap_ratio(self, other: Moment) -> Decimal:
        """Shared seconds as a fraction of the *shorter* moment.

        The shorter one on purpose: a twelve-second span wholly inside a
        sixty-second one is the same moment cut twice, and dividing by the
        longer would report that as a fifth of an overlap.
        """
        shortest = min(self.duration_s, other.duration_s)
        if shortest <= 0:  # pragma: no cover - __post_init__ forbids this
            return Decimal("0")
        return self.overlap_s(other) / shortest

    # --- Rendering ----------------------------------------------------------

    def timecode(self) -> str:
        """``mm:ss.mmm-mm:ss.mmm``, which is what an operator reads."""
        return f"{_timecode(self.start_s)}-{_timecode(self.end_s)}"

    def reason(self) -> str:
        """The sentence written to ``moments.reason``.

        Names the two strongest signals rather than all six: a reason nobody
        finishes reading is not a reason.
        """
        ranked = sorted(self.signals, key=lambda s: (-s.contribution, s.code.value))
        leading = "; ".join(signal.detail for signal in ranked[:2]) or "no signals available"
        judged = f" Judge {self.judge}." if self.judge else ""
        return f"{self.timecode()} ({self.duration_s}s), score {self.score}: {leading}.{judged}"

    def payload(self) -> dict[str, Any]:
        """Shape written to the ``MOMENT_DETECTED`` audit event.

        Free of floats by construction, like the economic engine's payload and
        for the same reason: a decision record may not contain a number that
        cannot be reproduced from its inputs.
        """
        return {
            "start_s": str(self.start_s),
            "end_s": str(self.end_s),
            "duration_s": str(self.duration_s),
            "segment_start": self.segment_start,
            "segment_end": self.segment_end,
            "score": str(self.score),
            "word_count": self.word_count,
            "detector_version": self.detector_version,
            "excerpt": self.excerpt,
            "signals": [signal.payload() for signal in self.signals],
            "judge": self.judge,
        }


@dataclass(frozen=True, slots=True)
class DetectionResult:
    """Everything one detection run concluded about one asset."""

    #: Best first. Ties break on start time, so the order is total and a re-run
    #: over the same transcript produces the same list in the same order.
    moments: tuple[Moment, ...]
    detector_version: str
    #: ``version_tag`` of the content policy: the human version plus a digest
    #: prefix, so a past detection stays explainable after the file changes.
    policy_version: str
    #: The clip window actually used, after the brief and the hard bounds.
    window_min_s: Decimal
    window_max_s: Decimal
    target_s: Decimal
    #: Signals that could be computed at all for this asset and brief. Fixed for
    #: the whole run, which is what makes the scores within it comparable.
    signals_available: tuple[SignalCode, ...]
    candidates_considered: int
    factors: tuple[DetectionFactor, ...]
    detected_at: datetime

    # --- Queries ------------------------------------------------------------

    @property
    def has_moments(self) -> bool:
        return bool(self.moments)

    @property
    def best(self) -> Moment | None:
        return self.moments[0] if self.moments else None

    def factors_with(self, impact: DetectionImpact) -> tuple[DetectionFactor, ...]:
        return tuple(f for f in self.factors if f.impact is impact)

    @property
    def refusals(self) -> tuple[DetectionFactor, ...]:
        return self.factors_with(DetectionImpact.REFUSAL)

    # --- Rendering ----------------------------------------------------------

    def payload(self) -> dict[str, Any]:
        return {
            "detector_version": self.detector_version,
            "policy_version": self.policy_version,
            "window_s": [str(self.window_min_s), str(self.window_max_s)],
            "target_s": str(self.target_s),
            "signals_available": [code.value for code in self.signals_available],
            "candidates_considered": self.candidates_considered,
            "moment_count": len(self.moments),
            "detected_at": self.detected_at.isoformat(),
            "moments": [moment.payload() for moment in self.moments],
            "factors": [factor.payload() for factor in self.factors],
        }

    def explain(self) -> str:
        """One line an operator can read at 2am.

        Always says "ranked", never "best performing". An operator who reads a
        score of 0.81 as a forecast has been misled by the tool.
        """
        window = f"{self.window_min_s}-{self.window_max_s}s"
        if not self.moments:
            why = "; ".join(f.label for f in self.factors) or "no candidate cleared the floor"
            return (
                f"No moments in a {window} window from "
                f"{self.candidates_considered} candidates: {why}."
            )
        head = (
            f"{len(self.moments)} moment(s) ranked from {self.candidates_considered} "
            f"candidates in a {window} window"
        )
        best = self.moments[0]
        return (
            f"{head}; best {best.timecode()} at {best.score} "
            f"(a ranking key over this asset, not a forecast)."
        )


def _timecode(seconds: Decimal) -> str:
    total = int(seconds)
    millis = int((seconds - total) * 1000)
    return f"{total // 60:02d}:{total % 60:02d}.{millis:03d}"
