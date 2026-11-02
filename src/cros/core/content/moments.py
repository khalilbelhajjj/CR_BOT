"""The moment detector (SPEC 23).

Given a transcript and, when there is one, the brief that will govern the clip,
this finds the spans worth cutting and ranks them. It is pure: no database, no
clock, no provider, no file. The same transcript and the same policy produce the
same moments in the same order, which is what makes a dry run a genuine preview
rather than an approximation of one.

**What the detector is allowed to know.** Six signals, all of them derivable
from the transcript and the brief in front of it, all of them checkable by hand
afterwards. There is no signal for excitement, emotion, humour or virality,
because none of those can be computed from a transcript without inventing them -
and an invented signal with a plausible name is the most expensive kind of
fabricated number, since it looks like evidence.

**What a score means.** It ranks the candidates of one asset against each other.
It is not a prediction that a clip will be watched, accepted or paid for. CROS
has no post history; the economic engine refuses to forecast views for exactly
the same reason, and this is that rule applied to a different question.

**Where candidates may begin.** At an anchor: the start of the media, a pause,
or the segment after a completed sentence. That is a quality rule first - a clip
starting mid-word is the most visible defect a clipper can ship - and it is also
what keeps enumeration bounded. A transcript with neither punctuation nor pauses
falls back to every segment start and says so.
"""

from __future__ import annotations

import re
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
from cros.core.content.strength import OPENING_S, opening_strength
from cros.core.domain.rules_spec import ContentConstraints
from cros.core.policies.content_loader import ContentPolicy
from cros.core.ports.transcription import Transcript

ZERO = Decimal("0")
ONE = Decimal("1")
HALF = Decimal("0.5")

#: How much of a segment's text ends up in a moment's excerpt before it is cut
#: short. The column is unbounded; a human's patience is not.
EXCERPT_LIMIT = 600

_WORD_RE = re.compile(r"[^\w]+", re.UNICODE)


@dataclass(frozen=True, slots=True)
class DetectionContext:
    """Everything the detector needs that is not the transcript.

    ``now`` is passed in rather than read, exactly as the economic engine takes
    its scoring time: an engine that reads a clock cannot be tested against a
    deadline.
    """

    now: datetime
    policy: ContentPolicy
    #: The brief's constraints, when a campaign owns this asset. ``None`` means
    #: the asset was ingested without one - the detector then uses the policy's
    #: default window and says so, rather than pretending a brief existed.
    constraints: ContentConstraints | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "now", ensure_utc(self.now))


def detect(transcript: Transcript, context: DetectionContext) -> DetectionResult:
    """Rank the clippable spans of one transcript, best first.

    Never raises for an asset that simply has nothing in it. "No moments" is an
    answer, carried with the factors that explain it, because an empty index is
    a fact about the asset and a crash is a fact about the detector.
    """
    policy = context.policy
    factors: list[DetectionFactor] = []

    window = _resolve_window(context, factors)
    if window is None:
        return _empty(context, factors, window_min=ZERO, window_max=ZERO, target=ZERO)

    low, high, target = window
    segments = transcript.segments

    if not segments:
        factors.append(
            DetectionFactor(
                code="no_speech",
                label="The transcript has no segments",
                impact=DetectionImpact.REFUSAL,
                detail=(
                    "Nothing was transcribed, so there is no span to rank. The asset is "
                    "indexed with an empty index rather than failed: silence is a "
                    "property of the media, not an error."
                ),
            )
        )
        return _empty(context, factors, window_min=low, window_max=high, target=target)

    media_end = max(_time(segment.end_s) for segment in segments)
    if media_end < low:
        factors.append(
            DetectionFactor(
                code="media_shorter_than_window",
                label="The asset is shorter than the shortest permitted clip",
                impact=DetectionImpact.REFUSAL,
                detail=(
                    f"The speech runs to {media_end}s and the clip window starts at "
                    f"{low}s. No span of this asset can satisfy it."
                ),
            )
        )
        return _empty(context, factors, window_min=low, window_max=high, target=target)

    prepared = _prepare(transcript, context, factors)
    candidates, considered, truncated = _enumerate(prepared, low, high, policy)

    if truncated:
        factors.append(
            DetectionFactor(
                code="enumeration_truncated",
                label="Enumeration stopped at the policy ceiling",
                impact=DetectionImpact.REFUSAL,
                detail=(
                    f"{considered} candidates were examined, which is the "
                    "max_candidates ceiling; spans starting later in the asset were "
                    "not considered. Raise the ceiling or narrow the clip window to "
                    "sweep the whole asset."
                ),
            )
        )

    scored = [_score(start, end, prepared, low, high, target, policy) for start, end in candidates]
    kept = _select(scored, policy, factors)
    return DetectionResult(
        moments=tuple(kept),
        detector_version=policy.detector_version,
        policy_version=policy.version_tag,
        window_min_s=low,
        window_max_s=high,
        target_s=target,
        signals_available=prepared.available,
        candidates_considered=considered,
        factors=tuple(factors),
        detected_at=context.now,
    )


# =============================================================================
# The clip window
# =============================================================================


def _resolve_window(
    context: DetectionContext, factors: list[DetectionFactor]
) -> tuple[Decimal, Decimal, Decimal] | None:
    """``(low, high, target)`` in seconds, or ``None`` when the brief cannot be met.

    The brief decides whenever it says anything; the policy fills in what it does
    not; the hard bounds apply either way. A brief whose window overlaps the
    bounds is narrowed to the overlap and the narrowing is disclosed. A brief
    whose window lies wholly outside them is refused - clamping a request for
    three-second clips into a fifteen-second one produces a clip that satisfies
    nobody and reports success.
    """
    clip = context.policy.clip
    constraints = context.constraints

    brief_min = constraints.min_duration_s if constraints else None
    brief_max = constraints.max_duration_s if constraints else None

    requested_low = Decimal(brief_min if brief_min is not None else clip.default_min_duration_s)
    requested_high = Decimal(brief_max if brief_max is not None else clip.default_max_duration_s)

    if requested_low > requested_high:  # pragma: no cover - RulesSpec validates this
        factors.append(
            DetectionFactor(
                code="brief_window_inverted",
                label="The brief's clip window is inverted",
                impact=DetectionImpact.REFUSAL,
                detail=f"minimum {requested_low}s exceeds maximum {requested_high}s.",
            )
        )
        return None

    low = max(requested_low, Decimal(clip.hard_min_duration_s))
    high = min(requested_high, Decimal(clip.hard_max_duration_s))

    if low > high:
        factors.append(
            DetectionFactor(
                code="brief_window_outside_bounds",
                label="The brief asks for a clip length this detector will not cut",
                impact=DetectionImpact.REFUSAL,
                detail=(
                    f"The brief asks for {requested_low}-{requested_high}s clips and the "
                    f"detector cuts {clip.hard_min_duration_s}-{clip.hard_max_duration_s}s. "
                    "The two do not overlap, so no window was chosen rather than one "
                    "the brief would reject."
                ),
            )
        )
        return None

    if (low, high) != (requested_low, requested_high):
        factors.append(
            DetectionFactor(
                code="window_narrowed_to_bounds",
                label="The clip window was narrowed to the detector's bounds",
                impact=DetectionImpact.DISCLOSURE,
                detail=(
                    f"Asked for {requested_low}-{requested_high}s, cutting "
                    f"{low}-{high}s. Clips at the edges of the brief's range will not "
                    "be offered."
                ),
            )
        )

    if brief_min is None and brief_max is None:
        target = Decimal(clip.default_target_duration_s)
        factors.append(
            DetectionFactor(
                code="window_from_policy",
                label="No brief length was stated; the policy window was used",
                impact=DetectionImpact.DISCLOSURE,
                detail=(
                    f"Ranking towards {target}s inside {low}-{high}s. A campaign brief "
                    "stating its own length will change which moments come out."
                ),
            )
        )
    else:
        # The midpoint of the window the brief actually asked for. A brief
        # wanting 45-90s clips is not asking for the policy's 30s ones.
        target = (low + high) / 2

    return quantize_time(low), quantize_time(high), quantize_time(target)


# =============================================================================
# Per-transcript preparation
#
# Everything that depends on the transcript but not on the candidate is computed
# once here. With up to max_candidates spans to score, anything left inside the
# inner loop is paid for tens of thousands of times.
# =============================================================================


@dataclass(frozen=True, slots=True)
class _Prepared:
    starts: tuple[Decimal, ...]
    ends: tuple[Decimal, ...]
    texts: tuple[str, ...]
    #: Cumulative word counts, so a span's word count is one subtraction.
    word_prefix: tuple[int, ...]
    #: Indices a candidate may start at.
    anchors: tuple[int, ...]
    #: Per segment: is the gap before it a pause, does it end a sentence.
    pause_before: tuple[bool, ...]
    ends_sentence: tuple[bool, ...]
    starts_sentence: tuple[bool, ...]
    #: Cumulative confidence x duration and duration, for a duration-weighted
    #: mean. Empty when the provider reported no per-segment confidence.
    confidence_prefix: tuple[Decimal, ...]
    duration_prefix: tuple[Decimal, ...]
    #: One bit per required term, set on the segments that say it.
    keyword_masks: tuple[int, ...]
    required_terms: tuple[str, ...]
    available: tuple[SignalCode, ...]

    @property
    def count(self) -> int:
        return len(self.starts)


def _prepare(
    transcript: Transcript, context: DetectionContext, factors: list[DetectionFactor]
) -> _Prepared:
    policy = context.policy
    segments = transcript.segments
    pause_s = policy.boundaries.pause_s

    starts = tuple(_time(segment.start_s) for segment in segments)
    ends = tuple(_time(segment.end_s) for segment in segments)
    texts = tuple(segment.text for segment in segments)

    word_prefix = [0]
    for text in texts:
        word_prefix.append(word_prefix[-1] + len(text.split()))

    ends_sentence = tuple(policy.ends_sentence(text) for text in texts)
    starts_sentence = tuple(_starts_sentence(text) for text in texts)
    pause_before = tuple(
        True if index == 0 else (starts[index] - ends[index - 1]) >= pause_s
        for index in range(len(segments))
    )

    anchors = tuple(
        index
        for index in range(len(segments))
        if index == 0 or pause_before[index] or ends_sentence[index - 1]
    )
    if len(anchors) < policy.boundaries.min_anchors_before_fallback:
        factors.append(
            DetectionFactor(
                code="no_sentence_boundaries",
                label="No sentence boundaries were detectable",
                impact=DetectionImpact.DISCLOSURE,
                detail=(
                    f"{len(anchors)} anchor(s) found: the transcript carries neither "
                    "pauses nor terminal punctuation. Every segment start was "
                    "considered instead, so clips are more likely to begin mid-thought."
                ),
            )
        )
        anchors = tuple(range(len(segments)))

    available: list[SignalCode] = [
        SignalCode.DURATION_FIT,
        SignalCode.BOUNDARY_CLEANLINESS,
        SignalCode.SENTENCE_COMPLETENESS,
        SignalCode.SPEECH_DENSITY,
        SignalCode.HOOK_STRENGTH,
    ]

    confidence_prefix: tuple[Decimal, ...] = ()
    duration_prefix: tuple[Decimal, ...] = ()
    if all(segment.confidence is not None for segment in segments) and segments:
        # Duration-weighted, not a plain mean: a 0.2s segment misheard is not
        # the same evidence as an 8s one misheard.
        confidence_running = [ZERO]
        duration_running = [ZERO]
        for index, segment in enumerate(segments):
            span = ends[index] - starts[index]
            confidence = _clamp(_ratio(segment.confidence))
            confidence_running.append(confidence_running[-1] + confidence * span)
            duration_running.append(duration_running[-1] + span)
        confidence_prefix = tuple(confidence_running)
        duration_prefix = tuple(duration_running)
        available.append(SignalCode.ASR_CONFIDENCE)
    else:
        factors.append(
            DetectionFactor(
                code="no_asr_confidence",
                label="The transcriber reported no per-segment confidence",
                impact=DetectionImpact.DISCLOSURE,
                detail=(
                    "That signal is absent from every candidate rather than scored at "
                    "zero, and the remaining weights carry the whole score."
                ),
            )
        )

    required_terms = _required_terms(context.constraints)
    keyword_masks: tuple[int, ...] = ()
    if required_terms:
        keyword_masks = tuple(_term_mask(text, required_terms) for text in texts)
        available.append(SignalCode.KEYWORD_COVERAGE)
    else:
        factors.append(
            DetectionFactor(
                code="no_required_terms",
                label="The brief names no words that must be said",
                impact=DetectionImpact.DISCLOSURE,
                detail=(
                    "Keyword coverage is absent from every candidate. Nothing in the "
                    "ranking favours a span for mentioning the advertiser."
                ),
            )
        )

    return _Prepared(
        starts=starts,
        ends=ends,
        texts=texts,
        word_prefix=tuple(word_prefix),
        anchors=anchors,
        pause_before=pause_before,
        ends_sentence=ends_sentence,
        starts_sentence=starts_sentence,
        confidence_prefix=confidence_prefix,
        duration_prefix=duration_prefix,
        keyword_masks=keyword_masks,
        required_terms=required_terms,
        available=tuple(available),
    )


def _required_terms(constraints: ContentConstraints | None) -> tuple[str, ...]:
    """Words the brief requires, normalised for matching against speech.

    Hashtags and mentions lose their sigil: nobody says "hash brandname" out
    loud, and the transcript will not contain a ``#``. The match is on
    normalised text, so a two-word brand written as one hashtag will not be
    found - a limitation worth stating rather than papering over with fuzzy
    matching nobody could reproduce.
    """
    if constraints is None:
        return ()
    raw: list[str] = []
    raw.extend(tag.lstrip("#") for tag in constraints.required_hashtags)
    raw.extend(mention.lstrip("@") for mention in constraints.required_mentions)
    if constraints.required_cta:
        raw.append(constraints.required_cta)
    normalised = [term for term in (_normalise(item) for item in raw) if term]
    # Deduplicated but order-preserving: the same brand named as a hashtag and
    # as a mention is one thing to say, not two.
    return tuple(dict.fromkeys(normalised))


def _term_mask(text: str, terms: tuple[str, ...]) -> int:
    haystack = _normalise(text)
    mask = 0
    for index, term in enumerate(terms):
        if term in haystack:
            mask |= 1 << index
    return mask


def _normalise(text: str) -> str:
    """Lowercase, punctuation to spaces, single-spaced, padded.

    Padding both ends means a single ``in`` test matches whole words only:
    ``" acme "`` does not match "acmecorp".
    """
    return f" {_WORD_RE.sub(' ', text.lower()).strip()} "


def _starts_sentence(text: str) -> bool:
    """Whether the text looks like the beginning of a sentence.

    Titlecase or a digit. For scripts without letter case this is always false,
    which lowers every candidate equally and so does not distort the ranking -
    but it does mean the signal carries less in those languages, and the detail
    on the signal says which half of it fired.
    """
    # Typographic quotes are what a real transcriber emits, so they are stripped
    # rather than read as the sentence's first character.
    stripped = text.lstrip().lstrip("\"'“‘([")  # noqa: RUF001
    if not stripped:
        return False
    first = stripped[0]
    return first.isupper() or first.isdigit()


# =============================================================================
# Candidate enumeration
# =============================================================================


def _enumerate(
    prepared: _Prepared,
    low: Decimal,
    high: Decimal,
    policy: ContentPolicy,
) -> tuple[list[tuple[int, int]], int, bool]:
    """Every span that starts at an anchor and lasts between ``low`` and ``high``.

    Returns the spans, how many were examined, and whether the sweep stopped at
    the policy ceiling. Bounded by anchors x (window / segment length), which is
    why candidate starts are restricted in the first place.
    """
    ceiling = policy.selection.max_candidates
    candidates: list[tuple[int, int]] = []
    count = len(prepared.starts)

    for start in prepared.anchors:
        origin = prepared.starts[start]
        for end in range(start, count):
            duration = prepared.ends[end] - origin
            if duration > high:
                break
            if duration >= low:
                candidates.append((start, end))
                if len(candidates) >= ceiling:
                    return candidates, len(candidates), True

    return candidates, len(candidates), False


# =============================================================================
# Scoring
# =============================================================================


def _score(
    start: int,
    end: int,
    prepared: _Prepared,
    low: Decimal,
    high: Decimal,
    target: Decimal,
    policy: ContentPolicy,
) -> Moment:
    start_s = prepared.starts[start]
    end_s = prepared.ends[end]
    duration = end_s - start_s
    words = prepared.word_prefix[end + 1] - prepared.word_prefix[start]

    signals: list[SignalScore] = []
    for code in prepared.available:
        weight = policy.weight(code.value)
        value, detail = _signal(code, start, end, prepared, policy, duration, target, low, high)
        # Quantised here rather than only at the end, so the numbers in the
        # audit payload add up to the score in it. A score an operator cannot
        # recompute from its own explanation is not an explanation.
        signals.append(
            SignalScore(code=code, value=quantize_score(value), weight=weight, detail=detail)
        )

    divisor = sum((signal.weight for signal in signals), ZERO)
    total = sum((signal.contribution for signal in signals), ZERO)
    # A policy that weights everything at zero is refused by the loader, so this
    # is unreachable in practice; scoring at zero rather than dividing by it
    # keeps the failure a bad ranking instead of a crash.
    score = quantize_score(total / divisor) if divisor > 0 else ZERO

    return Moment(
        start_s=start_s,
        end_s=end_s,
        segment_start=start,
        segment_end=end,
        score=score,
        signals=tuple(signals),
        excerpt=_excerpt(prepared.texts[start : end + 1]),
        word_count=words,
        detector_version=policy.detector_version,
    )


def _signal(
    code: SignalCode,
    start: int,
    end: int,
    prepared: _Prepared,
    policy: ContentPolicy,
    duration: Decimal,
    target: Decimal,
    low: Decimal,
    high: Decimal,
) -> tuple[Decimal, str]:
    if code is SignalCode.DURATION_FIT:
        return _duration_fit(duration, target, low, high)
    if code is SignalCode.BOUNDARY_CLEANLINESS:
        return _boundary_cleanliness(start, end, prepared)
    if code is SignalCode.SENTENCE_COMPLETENESS:
        return _sentence_completeness(start, end, prepared)
    if code is SignalCode.SPEECH_DENSITY:
        return _speech_density(start, end, prepared, policy, duration)
    if code is SignalCode.ASR_CONFIDENCE:
        return _asr_confidence(start, end, prepared)
    if code is SignalCode.HOOK_STRENGTH:
        return _hook_strength(start, end, prepared)
    return _keyword_coverage(start, end, prepared)


def _duration_fit(
    duration: Decimal, target: Decimal, low: Decimal, high: Decimal
) -> tuple[Decimal, str]:
    """1 at the target, falling to 0 at whichever edge of the window is further.

    Normalised by the *wider* half so the two sides of an asymmetric window stay
    comparable: in a 15-60s window targeting 30s, a 60s clip is as far from the
    target as the window allows and scores 0, while a 15s one keeps some credit.
    """
    reach = max(target - low, high - target)
    if reach <= 0:
        return ONE, f"{duration}s, the only length the window permits"
    value = _clamp(ONE - abs(duration - target) / reach)
    return value, f"{duration}s against a {target}s target in a {low}-{high}s window"


def _boundary_cleanliness(start: int, end: int, prepared: _Prepared) -> tuple[Decimal, str]:
    """Half for the opening edge, half for the closing one.

    A pause is worth full credit and terminal punctuation without one is worth
    half: silence is what an editor actually cuts on, and punctuation is the
    transcriber's opinion about where a sentence ended.
    """
    if prepared.pause_before[start]:
        opening, opens = ONE, "starts at a pause"
    elif start > 0 and prepared.ends_sentence[start - 1]:
        opening, opens = HALF, "starts after a full stop but no pause"
    else:
        opening, opens = ZERO, "starts mid-flow"

    last = prepared.count - 1
    if end == last or prepared.pause_before[end + 1]:
        closing, closes = ONE, "ends at a pause"
    elif prepared.ends_sentence[end]:
        closing, closes = HALF, "ends on a full stop but no pause"
    else:
        closing, closes = ZERO, "ends mid-flow"

    return (opening + closing) / 2, f"{opens}, {closes}"


def _sentence_completeness(start: int, end: int, prepared: _Prepared) -> tuple[Decimal, str]:
    """Whether the words themselves begin and end whole.

    Related to boundary cleanliness and deliberately not merged with it: one
    measures silence in the audio, the other punctuation in the text, and a
    transcript can easily have either without the other.
    """
    opening = (
        ONE
        if (start == 0 or prepared.starts_sentence[start] or prepared.ends_sentence[start - 1])
        else ZERO
    )
    closing = ONE if prepared.ends_sentence[end] else ZERO
    opens = "opens a sentence" if opening else "opens mid-sentence"
    closes = "closes a sentence" if closing else "closes mid-sentence"
    return (opening + closing) / 2, f"{opens}, {closes}"


def _speech_density(
    start: int, end: int, prepared: _Prepared, policy: ContentPolicy, duration: Decimal
) -> tuple[Decimal, str]:
    """Words per second scored against a band, not a maximum.

    Both ends are defects: a span that is mostly silence has nothing in it, and
    one at twice conversational speed is usually a transcription artefact or an
    advert read. Above the band the value falls linearly and reaches zero at
    twice the band's ceiling.
    """
    band = policy.density
    words = prepared.word_prefix[end + 1] - prepared.word_prefix[start]
    if duration <= 0:  # pragma: no cover - candidates always have positive length
        return ZERO, "no measurable duration"
    rate = (Decimal(words) / duration).quantize(Decimal("0.001"))
    detail = (
        f"{words} words in {duration}s ({rate}/s, band "
        f"{band.min_words_per_second}-{band.max_words_per_second})"
    )

    if rate <= 0:
        return ZERO, f"silent span; {detail}"
    if rate < band.min_words_per_second:
        return _clamp(rate / band.min_words_per_second), f"below the band; {detail}"
    if rate <= band.max_words_per_second:
        return ONE, f"inside the band; {detail}"
    excess = (rate - band.max_words_per_second) / band.max_words_per_second
    return _clamp(ONE - excess), f"above the band; {detail}"


def _asr_confidence(start: int, end: int, prepared: _Prepared) -> tuple[Decimal, str]:
    """Duration-weighted mean of what the transcriber reported for this span."""
    weighted = prepared.confidence_prefix[end + 1] - prepared.confidence_prefix[start]
    spanned = prepared.duration_prefix[end + 1] - prepared.duration_prefix[start]
    if spanned <= 0:  # pragma: no cover - segments have positive length
        return ZERO, "no transcribed audio in the span"
    value = _clamp((weighted / spanned).quantize(Decimal("0.000001")))
    return value, f"transcriber confidence {value} over {spanned}s of speech"


def _hook_strength(start: int, end: int, prepared: _Prepared) -> tuple[Decimal, str]:
    """The opening's words, scored by :func:`opening_strength`.

    The opening is every segment that *begins* within ``OPENING_S`` of the
    span's start, so a long first sentence is read whole rather than cut off
    at a second it happens to cross.
    """
    limit = prepared.starts[start] + OPENING_S
    last = start
    while last < end and prepared.starts[last + 1] < limit:
        last += 1
    return opening_strength(prepared.texts[start : last + 1])


def _keyword_coverage(start: int, end: int, prepared: _Prepared) -> tuple[Decimal, str]:
    """The share of the brief's required words actually said in the span."""
    mask = 0
    for index in range(start, end + 1):
        mask |= prepared.keyword_masks[index]
    total = len(prepared.required_terms)
    hits = bin(mask).count("1")
    said = [term.strip() for index, term in enumerate(prepared.required_terms) if mask >> index & 1]
    detail = (
        f"says {hits} of {total} required term(s): {', '.join(said)}"
        if said
        else f"says none of the {total} required term(s)"
    )
    return Decimal(hits) / Decimal(total), detail


# =============================================================================
# Selection
# =============================================================================


def _select(
    scored: list[Moment], policy: ContentPolicy, factors: list[DetectionFactor]
) -> list[Moment]:
    """Floor, then rank, then suppress overlaps, then cap.

    The ordering is total - score, then start, then end - so a re-run over the
    same transcript returns the same moments in the same order. An arbitrary tie
    break would make the top of the list depend on dictionary ordering, which is
    not something an operator should have to reason about.
    """
    if not scored:
        return []

    floor = policy.selection.min_score
    above = [moment for moment in scored if moment.score >= floor]
    if not above:
        best = max(moment.score for moment in scored)
        factors.append(
            DetectionFactor(
                code="all_candidates_below_floor",
                label="No candidate cleared the score floor",
                impact=DetectionImpact.DISCLOSURE,
                detail=(
                    f"{len(scored)} candidates were ranked and the best scored {best}, "
                    f"below the min_score floor of {floor}. Lower the floor to see them."
                ),
            )
        )
        return []

    above.sort(key=lambda moment: (-moment.score, moment.start_s, moment.end_s))

    limit = policy.selection.max_moments
    overlap = policy.selection.max_overlap_ratio
    kept: list[Moment] = []
    for moment in above:
        if any(moment.overlap_ratio(chosen) > overlap for chosen in kept):
            continue
        kept.append(moment)
        if len(kept) == limit:
            break

    if len(kept) == limit and len(above) > limit:
        factors.append(
            DetectionFactor(
                code="moment_cap_reached",
                label="More moments cleared the floor than the policy returns",
                impact=DetectionImpact.DISCLOSURE,
                detail=(
                    f"{len(above)} candidates cleared the floor; the best {limit} "
                    "non-overlapping ones are returned."
                ),
            )
        )
    return kept


# =============================================================================
# Helpers
# =============================================================================


def _empty(
    context: DetectionContext,
    factors: list[DetectionFactor],
    *,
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


def _excerpt(texts: tuple[str, ...]) -> str:
    joined = " ".join(text.strip() for text in texts).strip()
    if len(joined) <= EXCERPT_LIMIT:
        return joined
    return joined[: EXCERPT_LIMIT - 1].rstrip() + "…"


def _ratio(value: float | None) -> Decimal:
    """A provider's float in [0, 1] as an exact Decimal, to six places."""
    return quantize_score(Decimal(str(value if value is not None else 0.0)))


def _time(value: float) -> Decimal:
    """A transcriber's float second as an exact Decimal, to the millisecond.

    Converted through ``str`` rather than ``Decimal(float)``: the latter carries
    the full binary expansion, which would make two equal-looking timings unequal
    and the score irreproducible.
    """
    return quantize_time(Decimal(str(value)))


def _clamp(value: Decimal) -> Decimal:
    return min(ONE, max(ZERO, value))
