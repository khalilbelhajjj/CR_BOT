"""Finding the moments in footage that nobody speaks over (SPEC 23).

The second moment detector, and it exists because the first one is correct and
answers nothing about a whole class of footage.

**What went wrong.** :mod:`cros.core.content.moments` reads a transcript: it
enumerates candidates at sentence boundaries, scores them on speech density and
ASR confidence, and ranks them. Ninety seconds of Call of Duty multiplayer
transcribes to one segment - "Reloading!" - so there is nothing to enumerate,
nothing to score, and the honest output is no moments at all. The asset indexes
empty, no clip is ever created, and nothing anywhere is broken. The operator's
report was simply that the bot had not made the video.

**What is measured instead.** Loudness, window by window, from
:class:`~cros.core.render.dynamics.LoudnessEnvelope` - the same measurement the
punch-in uses. On gameplay the loud stretches are the firefights, and the
firefights are the clip. That is a proxy, exactly as column energy was a proxy
for a speaker, so it is stated plainly rather than dressed up: **this detector
finds where the soundtrack is most intense, which is where the action is on
footage whose sound comes from the action.** It would find the loudest music on
a montage cut to a song, and that is the wrong answer; see ``suits`` below,
which is why the choice of detector is a recorded fact rather than a fallback.

**Two signals, and neither is invented.**

- ``ACTION_INTENSITY`` - how far the span's mean level sits above the asset's
  own median, rescaled. Relative to the asset because a quietly mastered
  stringout and a loud one have the same shape and different floors.
- ``ACTION_ONSET`` - how much louder the span's opening second is than the
  second before it. A clip that begins *as* the shooting starts opens on an
  event; one that begins in the middle of a firefight opens on noise.

``DURATION_FIT`` is shared with the speech detector, unchanged, because "is
this the length a short wants" is the same question whatever the sound is.

**There is deliberately no signal for how good the play was.** Whether a kill
was impressive cannot be computed from an envelope, and a signal with a
plausible name and no measurement behind it is the most expensive kind of
fabricated number - the same rule :mod:`cros.core.content.moments` states, kept
rather than quietly relaxed for a different kind of file.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from cros.core.clock import ensure_utc
from cros.core.content.models import (
    DetectionFactor,
    DetectionImpact,
    DetectionResult,
    Moment,
    SignalCode,
    SignalScore,
    quantize_score,
    quantize_time,
)
from cros.core.domain.rules_spec import ContentConstraints
from cros.core.policies.content_loader import ContentPolicy
from cros.core.render.dynamics import LoudnessEnvelope

ZERO = Decimal("0")
ONE = Decimal("1")

#: How far apart two moments must start. Without it every candidate inside one
#: long firefight scores well and the montage replays the same thirty seconds
#: from five angles - which is what the first hand-built cut of this footage
#: did before the rule existed.
DEFAULT_SEPARATION_S: Decimal = Decimal("12")

#: Below this many words a second, a transcript is not something to cut on.
#:
#: Measured rather than chosen. Gameplay with in-game callouts runs at 0.285
#: and a person explaining something at 2.323, so anything from about 0.6 to
#: 1.5 separates them; 0.8 sits in the middle of that gap. See :func:`suits`.
WORDS_PER_SECOND_FLOOR: Decimal = Decimal("0.8")

#: How long one cut is. Short enough that five of them fit a thirty-second
#: short, long enough to read as a moment rather than a flash.
DEFAULT_CUT_S: Decimal = Decimal("6")

#: Above the asset's median, in dB, at which a span counts as *fully* intense.
#: Not a threshold anything is refused for: it is the top of the scale that
#: ``ACTION_INTENSITY`` is expressed against, so a span 12dB over the median
#: scores 1 and one 3dB over scores 0.25.
INTENSITY_CEILING_DB: Decimal = Decimal("12")

#: The same, for how much louder a span's opening is than the moment before it.
#:
#: Eighteen and not nine, and the number was measured rather than chosen. At
#: nine, every moment on a real stringout scored a flat 1.000 - the openings
#: were rising 9.6 to 17.6dB - so the signal carrying the most weight became a
#: constant and the ranking collapsed onto intensity alone. A saturated signal
#: is worse than an absent one: it looks like evidence in the record and
#: separates nothing.
#:
#: Those jumps are real and they are what this signal is for. A stringout is a
#: sequence of separate plays spliced together, and the splice is where the
#: room tone changes - which is exactly where a clip should begin.
ONSET_CEILING_DB: Decimal = Decimal("18")

#: How much of the envelope is read to judge an opening.
_ONSET_WINDOW_S: Decimal = Decimal("1.0")


@dataclass(frozen=True, slots=True)
class ActionContext:
    """Everything the action detector needs that is not the envelope.

    The same shape as :class:`~cros.core.content.moments.DetectionContext` and
    for the same reason: ``now`` is passed in rather than read, because a
    detector that reads a clock cannot be tested against a deadline.
    """

    now: datetime
    policy: ContentPolicy
    constraints: ContentConstraints | None = None
    #: How far apart two moments must start.
    separation_s: Decimal = DEFAULT_SEPARATION_S
    #: How long one moment is.
    #:
    #: **A moment here is a cut, not a clip**, which is the one place this
    #: detector's output means something different from the speech detector's.
    #: A speech moment is a passage that stands on its own and becomes a clip;
    #: six seconds of gunfire does not stand on its own, and thirty continuous
    #: seconds of it is the "raw broll reel" the brief that prompted this
    #: forbids in as many words. So the detector emits cuts and the assembly
    #: joins the best of them, which is also what a human editor does with this
    #: footage.
    cut_s: Decimal = DEFAULT_CUT_S

    def __post_init__(self) -> None:
        object.__setattr__(self, "now", ensure_utc(self.now))


def suits(envelope: LoudnessEnvelope, *, words: int, media_s: Decimal) -> bool:
    """Whether this detector is the right one for this asset.

    **Asked rather than fallen back to.** A fallback fires when something
    failed, and nothing here failed: an asset nobody speaks over is not a
    broken asset, it is a different kind of footage, and the record should say
    which detector ran and why rather than implying the good one broke.

    **Words per second, and the first version of this counted seconds of
    segment instead.** That was wrong in a way worth writing down, because the
    number it produced looked measured. On a four-minute Call of Duty stringout
    it reported 75.6 seconds of speech in 246 - a third of the runtime, easily
    enough to cut a transcript on - and the whole figure came from one segment:

        159.5 - 213.7  (54.3s)  "Sorry, there we go. There we go. My kill,
                                 baby. Let's go. Let's go."

    Fourteen words across fifty-four seconds. The decoder had merged a long
    stretch of sparse callouts into a single span, and measuring that span's
    *duration* counted its silence as speech.

    Counting the words instead separates the two cases by a factor of eight,
    measured on this operator's own files: the gameplay runs at 0.285 words a
    second and a recorded guide at 2.323. The threshold sits well clear of
    both, so it is not a number that has to be tuned per asset - which is the
    property that makes it safe to decide something silent on.
    """
    if media_s <= 0 or not envelope.levels:
        return False
    return Decimal(words) / media_s < WORDS_PER_SECOND_FLOOR


def detect_action(envelope: LoudnessEnvelope, context: ActionContext) -> DetectionResult:
    """Rank the loudest well-separated spans of an asset, or find nothing.

    Finding nothing is a real outcome: an envelope flat enough to have no peaks
    is footage with no events in it, and inventing five would be worse than
    saying so.
    """
    factors: list[DetectionFactor] = []
    window_min, window_max, target = _window(context, factors)
    levels = envelope.levels

    per_span = int(context.cut_s / envelope.window_s) if envelope.window_s > 0 else 0
    if per_span < 1 or len(levels) <= per_span:
        factors.append(
            DetectionFactor(
                code="media_shorter_than_the_window",
                label="The asset is shorter than one clip",
                impact=DetectionImpact.REFUSAL,
                detail=(
                    f"A {context.cut_s}s cut needs at least that much sound to choose "
                    f"from, and the envelope covers {len(levels) * envelope.window_s}s."
                ),
            )
        )
        return _empty(context, factors, window_min, window_max, target)

    floor = _median(list(levels))
    spread = _median(sorted(levels)[len(levels) // 2 :]) - floor
    if spread < Decimal("1"):
        factors.append(
            DetectionFactor(
                code="no_peaks_in_the_sound",
                label="The soundtrack has no loud passages",
                impact=DetectionImpact.REFUSAL,
                detail=(
                    "Every window is within a decibel of the median, so nothing in "
                    "this asset stands out as an event. Ranking it would be ranking "
                    "noise."
                ),
            )
        )
        return _empty(context, factors, window_min, window_max, target)

    scored: list[tuple[Decimal, int, tuple[SignalScore, ...]]] = []
    onset_window = max(1, int(_ONSET_WINDOW_S / envelope.window_s))
    for start in range(len(levels) - per_span):
        signals = (
            _intensity(levels, start, per_span, floor, context.policy),
            _onset(levels, start, onset_window, context.policy),
            _duration_fit(context.cut_s, context.policy),
        )
        scored.append((_score(signals), start, signals))

    scored.sort(key=lambda entry: (-entry[0], entry[1]))
    moments = _select(scored, envelope, context, per_span)
    factors.append(
        DetectionFactor(
            code="detected_on_sound_not_speech",
            label="Cut on the soundtrack, because nothing is said",
            impact=DetectionImpact.DISCLOSURE,
            detail=(
                "This asset carries too little speech to cut on a transcript, so the "
                "moments below are the loudest well-separated passages of its "
                "soundtrack. On footage whose sound comes from the action that is "
                "where the action is; on footage cut to music it is the chorus."
            ),
        )
    )
    return DetectionResult(
        moments=moments,
        detector_version=context.policy.detector_version,
        policy_version=context.policy.version_tag,
        window_min_s=window_min,
        window_max_s=window_max,
        target_s=target,
        signals_available=(
            SignalCode.ACTION_INTENSITY,
            SignalCode.ACTION_ONSET,
            SignalCode.DURATION_FIT,
        ),
        candidates_considered=len(scored),
        factors=tuple(factors),
        detected_at=context.now,
    )


# =============================================================================
# The signals
# =============================================================================


def _intensity(
    levels: tuple[Decimal, ...],
    start: int,
    per_span: int,
    floor: Decimal,
    policy: ContentPolicy,
) -> SignalScore:
    """How far above the asset's own median this span sits."""
    mean = sum(levels[start : start + per_span], ZERO) / per_span
    over = mean - floor
    return SignalScore(
        code=SignalCode.ACTION_INTENSITY,
        value=quantize_score(_clamp(over / INTENSITY_CEILING_DB)),
        weight=policy.weight(SignalCode.ACTION_INTENSITY.value),
        detail=f"{over:.1f}dB above the asset's median",
    )


def _onset(
    levels: tuple[Decimal, ...], start: int, window: int, policy: ContentPolicy
) -> SignalScore:
    """How much louder this span opens than the moment before it.

    A span at the very start of the media has nothing before it to be louder
    than, and scores zero rather than one: the opening of a file is not
    evidence that an event began there.
    """
    if start < window:
        return SignalScore(
            code=SignalCode.ACTION_ONSET,
            value=ZERO,
            weight=policy.weight(SignalCode.ACTION_ONSET.value),
            detail="starts at the beginning of the media, so nothing precedes it",
        )
    after = sum(levels[start : start + window], ZERO) / window
    before = sum(levels[start - window : start], ZERO) / window
    rise = after - before
    return SignalScore(
        code=SignalCode.ACTION_ONSET,
        value=quantize_score(_clamp(rise / ONSET_CEILING_DB)),
        weight=policy.weight(SignalCode.ACTION_ONSET.value),
        detail=f"opens {rise:.1f}dB louder than the second before it",
    )


def _duration_fit(target: Decimal, policy: ContentPolicy) -> SignalScore:
    """Shared with the speech detector, and trivially 1 here.

    Every candidate is cut to the target length, so every one fits it exactly.
    It is computed anyway rather than dropped, because ``signals_available``
    is what makes two runs' scores comparable and a signal that silently
    disappears on one kind of asset breaks that.
    """
    return SignalScore(
        code=SignalCode.DURATION_FIT,
        value=ONE,
        weight=policy.weight(SignalCode.DURATION_FIT.value),
        detail=f"cut to {target}s exactly",
    )


def _score(signals: tuple[SignalScore, ...]) -> Decimal:
    """The weighted mean of the signals present, in [0, 1].

    Over the signals *present*, not over the whole vocabulary - the same rule
    the speech detector follows. An asset that yields three signals is scored
    against those three, so a score is comparable inside one run and never
    across two that measured different things.
    """
    total = sum((signal.weight for signal in signals), ZERO)
    if total <= 0:
        return ZERO
    return quantize_score(sum((s.contribution for s in signals), ZERO) / total)


# =============================================================================
# Choosing
# =============================================================================


def _select(
    scored: list[tuple[Decimal, int, tuple[SignalScore, ...]]],
    envelope: LoudnessEnvelope,
    context: ActionContext,
    per_span: int,
) -> tuple[Moment, ...]:
    """The best spans, far enough apart to be different events.

    Greedy over the ranked list with a separation floor. Without it the
    top-scoring windows are all inside one firefight - they overlap by one
    window each - and a montage built from them replays six seconds of the
    same fight five times.
    """
    floor = context.policy.selection.min_score
    ceiling = context.policy.selection.max_moments
    taken: list[Decimal] = []
    moments: list[Moment] = []
    for score, start, signals in scored:
        if score < floor or len(moments) >= ceiling:
            break
        at = envelope.start_s + envelope.window_s * start
        if any(abs(at - other) < context.separation_s for other in taken):
            continue
        taken.append(at)
        moments.append(
            Moment(
                start_s=quantize_time(at),
                end_s=quantize_time(at + context.cut_s),
                # The envelope's window indices, which are to this detector
                # what transcript segment indices are to the other one: what
                # lets the moment be re-derived from the measurement it came
                # from.
                segment_start=start,
                segment_end=start + per_span - 1,
                score=score,
                signals=signals,
                excerpt="(no speech; cut on the soundtrack)",
                word_count=0,
                detector_version=context.policy.detector_version,
            )
        )
    moments.sort(key=lambda moment: (-moment.score, moment.start_s))
    return tuple(moments)


# =============================================================================
# Bits and pieces
# =============================================================================


def _window(
    context: ActionContext, factors: list[DetectionFactor]
) -> tuple[Decimal, Decimal, Decimal]:
    """The clip length to cut to, from the brief when there is one."""
    clip = context.policy.clip
    constraints = context.constraints

    brief_min = constraints.min_duration_s if constraints else None
    brief_max = constraints.max_duration_s if constraints else None
    low = max(
        Decimal(brief_min if brief_min is not None else clip.default_min_duration_s),
        Decimal(clip.hard_min_duration_s),
    )
    high = min(
        Decimal(brief_max if brief_max is not None else clip.default_max_duration_s),
        Decimal(clip.hard_max_duration_s),
    )
    if high < low:
        factors.append(
            DetectionFactor(
                code="brief_window_is_empty",
                label="The brief's clip window has nothing in it",
                impact=DetectionImpact.DISCLOSURE,
                detail=f"The brief asks for at least {low}s and at most {high}s.",
            )
        )
        high = low
    return low, high, min(max(Decimal(clip.default_target_duration_s), low), high)


def _empty(
    context: ActionContext,
    factors: list[DetectionFactor],
    window_min: Decimal,
    window_max: Decimal,
    target: Decimal,
) -> DetectionResult:
    return DetectionResult(
        moments=(),
        detector_version=context.policy.detector_version,
        policy_version=context.policy.version_tag,
        window_min_s=window_min,
        window_max_s=window_max,
        target_s=target,
        signals_available=(),
        candidates_considered=0,
        factors=tuple(factors),
        detected_at=context.now,
    )


def _median(values: list[Decimal]) -> Decimal:
    """The middle value, and the lower of the two when there is no middle.

    A median rather than a mean throughout this package: one clipped window or
    one second of silence pulls a mean across a whole asset and does not move a
    median at all.
    """
    ordered = sorted(values)
    return ordered[len(ordered) // 2] if len(ordered) % 2 else ordered[len(ordered) // 2 - 1]


def _clamp(value: Decimal) -> Decimal:
    return max(ZERO, min(ONE, value))
