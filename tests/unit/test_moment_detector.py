"""The moment detector (SPEC 23).

The properties worth protecting here are not "it finds good clips" - that is a
judgement no test can make. They are the ones that make the output trustworthy:

* it is **deterministic**, so a preview is a preview;
* an **absent signal is absent**, never silently scored as zero;
* the **score is recomputable** from the explanation it ships with;
* finding nothing is an **answer with reasons**, not a crash;
* a brief's clip length **wins over the policy's**, and an impossible one is
  refused rather than clamped into something the brief never asked for.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
import yaml

from cros.core.content import DetectionContext, SignalCode, detect
from cros.core.content.models import DetectionImpact, Moment, SignalScore, quantize_score
from cros.core.domain.rules_spec import ContentConstraints
from cros.core.policies import (
    DEFAULT_CONTENT_POLICY_PATH,
    SIGNAL_CODES,
    load_content_policy,
    reset_content_policy_cache,
)
from cros.core.ports.transcription import Transcript, TranscriptSegment

pytestmark = pytest.mark.unit

NOW = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)

#: Ten sentences, four seconds each, with a longer pause after every third.
#: Long enough to fill a 15-60s window several ways over.
SPEECH = (
    "Welcome back to the show.",
    "Today we are talking about focus.",
    "Most people think focus is about willpower.",
    "It is not about willpower at all.",
    "It is about removing what interrupts you.",
    "Let me give you a concrete example.",
    "Last year I turned off every notification.",
    "The first week of that was awful.",
    "By the third week I got more done than the whole month before.",
    "That is the entire trick.",
)


def _transcript(
    lines: tuple[str, ...] = SPEECH,
    *,
    confidence: float | None = 0.9,
    segment_s: float = 4.0,
) -> Transcript:
    segments = []
    cursor = 0.0
    for index, text in enumerate(lines):
        segments.append(TranscriptSegment(cursor, cursor + segment_s, text, confidence))
        cursor += segment_s + (0.5 if index % 3 == 2 else 0.05)
    return Transcript(
        segments=tuple(segments),
        language="en",
        model="fake-whisper-medium",
        duration_s=cursor,
    )


def _context(constraints: ContentConstraints | None = None) -> DetectionContext:
    return DetectionContext(now=NOW, policy=load_content_policy(), constraints=constraints)


# =============================================================================
# Determinism
# =============================================================================


def test_the_same_transcript_produces_the_same_moments_in_the_same_order() -> None:
    """A dry run is only a preview if the real run agrees with it."""
    first = detect(_transcript(), _context())
    second = detect(_transcript(), _context())

    assert [m.payload() for m in first.moments] == [m.payload() for m in second.moments]
    assert first.candidates_considered == second.candidates_considered


def test_ties_break_on_start_time_so_the_order_is_total() -> None:
    result = detect(_transcript(), _context())
    keys = [(-m.score, m.start_s, m.end_s) for m in result.moments]
    assert keys == sorted(keys)


# =============================================================================
# What a score is made of
# =============================================================================


def test_every_signal_the_policy_weights_is_a_signal_the_detector_knows() -> None:
    """A weight naming an unknown signal would be silently ignored."""
    assert set(SIGNAL_CODES) == {code.value for code in SignalCode}


def test_the_score_can_be_recomputed_from_the_signals_it_ships_with() -> None:
    """An explanation whose numbers do not add up is not an explanation."""
    result = detect(_transcript(), _context())
    assert result.moments

    for moment in result.moments:
        divisor = sum(signal.weight for signal in moment.signals)
        total = sum(signal.value * signal.weight for signal in moment.signals)
        assert moment.score == quantize_score(total / divisor)


def test_every_signal_value_is_a_fraction() -> None:
    result = detect(_transcript(), _context())
    for moment in result.moments:
        for signal in moment.signals:
            assert Decimal("0") <= signal.value <= Decimal("1")
        assert Decimal("0") <= moment.score <= Decimal("1")


# =============================================================================
# An absent signal is absent, not zero
# =============================================================================


def test_a_transcript_without_confidence_omits_that_signal_rather_than_zeroing_it() -> None:
    """Scoring an absent confidence at zero would penalise a provider for a
    field it never claimed to fill."""
    result = detect(_transcript(confidence=None), _context())

    assert SignalCode.ASR_CONFIDENCE not in result.signals_available
    assert all(moment.signal(SignalCode.ASR_CONFIDENCE) is None for moment in result.moments)
    assert any(factor.code == "no_asr_confidence" for factor in result.factors)


def test_dropping_a_signal_does_not_drag_every_score_down() -> None:
    """The divisor is the weights present, so removing one renormalises."""
    with_confidence = detect(_transcript(confidence=0.5), _context())
    without = detect(_transcript(confidence=None), _context())

    assert with_confidence.moments and without.moments
    # A mediocre confidence of 0.5 pulls the weighted mean down; omitting the
    # signal entirely must not pull it down further.
    assert without.moments[0].score > with_confidence.moments[0].score


def test_keyword_coverage_appears_only_when_the_brief_requires_words() -> None:
    silent = detect(_transcript(), _context())
    assert SignalCode.KEYWORD_COVERAGE not in silent.signals_available
    assert any(factor.code == "no_required_terms" for factor in silent.factors)

    demanding = detect(
        _transcript(),
        _context(ContentConstraints(required_hashtags=("#focus",))),
    )
    assert SignalCode.KEYWORD_COVERAGE in demanding.signals_available


def test_a_hashtag_is_matched_against_what_was_said_not_against_the_sigil() -> None:
    """Nobody says "hash focus" out loud, and no transcript contains a ``#``."""
    result = detect(
        _transcript(),
        _context(
            ContentConstraints(required_hashtags=("#focus",), min_duration_s=15, max_duration_s=30)
        ),
    )
    best = result.moments[0]
    coverage = best.signal(SignalCode.KEYWORD_COVERAGE)
    assert coverage is not None
    assert coverage.value == Decimal("1")
    assert "focus" in coverage.detail


def test_a_word_the_brief_requires_and_nobody_says_scores_zero_coverage() -> None:
    result = detect(
        _transcript(),
        _context(ContentConstraints(required_mentions=("@nobodysaysthis",))),
    )
    for moment in result.moments:
        coverage = moment.signal(SignalCode.KEYWORD_COVERAGE)
        assert coverage is not None
        assert coverage.value == Decimal("0")


# =============================================================================
# The clip window
# =============================================================================


def test_the_briefs_clip_length_beats_the_policy_default() -> None:
    policy = load_content_policy()
    result = detect(
        _transcript(),
        _context(ContentConstraints(min_duration_s=20, max_duration_s=25)),
    )
    assert (result.window_min_s, result.window_max_s) == (Decimal("20.000"), Decimal("25.000"))
    assert result.target_s == Decimal("22.500")
    assert result.target_s != Decimal(policy.clip.default_target_duration_s)
    for moment in result.moments:
        assert Decimal("20") <= moment.duration_s <= Decimal("25")


def test_no_brief_length_uses_the_policy_window_and_discloses_it() -> None:
    policy = load_content_policy()
    result = detect(_transcript(), _context())

    assert result.window_min_s == Decimal(policy.clip.default_min_duration_s)
    assert result.target_s == Decimal(policy.clip.default_target_duration_s)
    assert any(factor.code == "window_from_policy" for factor in result.factors)


def test_a_window_outside_the_hard_bounds_is_refused_not_clamped() -> None:
    """Clamping would produce clips satisfying nobody and report success."""
    result = detect(
        _transcript(),
        _context(ContentConstraints(min_duration_s=1, max_duration_s=3)),
    )
    assert not result.has_moments
    codes = {factor.code for factor in result.refusals}
    assert "brief_window_outside_bounds" in codes


def test_a_window_overlapping_the_hard_bounds_is_narrowed_and_disclosed() -> None:
    result = detect(
        _transcript(),
        _context(ContentConstraints(min_duration_s=2, max_duration_s=30)),
    )
    policy = load_content_policy()
    assert result.window_min_s == Decimal(policy.clip.hard_min_duration_s)
    assert any(factor.code == "window_narrowed_to_bounds" for factor in result.factors)


# =============================================================================
# Finding nothing is an answer
# =============================================================================


def test_an_empty_transcript_is_indexed_with_a_reason_rather_than_crashing() -> None:
    empty = Transcript(segments=(), language="en", model="fake", duration_s=0.0)
    result = detect(empty, _context())

    assert not result.has_moments
    assert {factor.code for factor in result.refusals} == {"no_speech"}
    # The empty result still renders, and the line says why rather than "0".
    assert "No moments" in result.explain()
    assert "no segments" in result.explain()


def test_media_shorter_than_the_shortest_clip_says_so() -> None:
    short = Transcript(
        segments=(TranscriptSegment(0.0, 3.0, "Too short to clip.", 0.9),),
        language="en",
        model="fake",
        duration_s=3.0,
    )
    result = detect(short, _context())

    assert not result.has_moments
    assert {factor.code for factor in result.refusals} == {"media_shorter_than_window"}


def test_a_transcript_with_no_punctuation_and_no_pauses_falls_back_and_says_so() -> None:
    """A transcript with neither is a transcript, not an error."""
    segments = tuple(
        TranscriptSegment(index * 6.05, index * 6.05 + 6.0, text.rstrip(".").lower(), 0.9)
        for index, text in enumerate(SPEECH)
    )
    unpunctuated = Transcript(
        segments=segments, language="en", model="fake", duration_s=segments[-1].end_s
    )
    result = detect(unpunctuated, _context())

    assert any(factor.code == "no_sentence_boundaries" for factor in result.factors)
    assert result.has_moments


# =============================================================================
# Selection
# =============================================================================


def test_returned_moments_do_not_overlap_beyond_the_policy_ratio() -> None:
    policy = load_content_policy()
    result = detect(_transcript(), _context())

    for index, moment in enumerate(result.moments):
        for other in result.moments[index + 1 :]:
            assert moment.overlap_ratio(other) <= policy.selection.max_overlap_ratio


def test_no_more_moments_are_returned_than_the_policy_allows() -> None:
    policy = load_content_policy()
    long_speech = SPEECH * 6
    result = detect(_transcript(long_speech), _context())

    assert len(result.moments) <= policy.selection.max_moments


def test_overlap_is_measured_against_the_shorter_moment() -> None:
    """A short span wholly inside a long one is the same moment cut twice."""
    result = detect(_transcript(), _context())
    assert result.moments
    best = result.moments[0]
    assert best.overlap_ratio(best) == Decimal("1")


# =============================================================================
# Rendering
# =============================================================================


def test_the_explanation_never_claims_the_score_is_a_forecast() -> None:
    result = detect(_transcript(), _context())
    assert "not a forecast" in result.explain()


def test_the_payload_carries_no_floats() -> None:
    """A decision record may not contain a number that cannot be reproduced."""
    result = detect(_transcript(), _context())
    payload = result.payload()

    def _walk(value: object) -> None:
        if isinstance(value, float):
            raise AssertionError(f"float in the payload: {value!r}")
        if isinstance(value, dict):
            for item in value.values():
                _walk(item)
        if isinstance(value, list):
            for item in value:
                _walk(item)

    _walk(payload)


def test_a_moments_reason_names_its_strongest_signals() -> None:
    result = detect(_transcript(), _context())
    reason = result.moments[0].reason()
    assert result.moments[0].timecode() in reason
    assert str(result.moments[0].score) in reason


def test_factors_are_split_into_disclosures_and_refusals() -> None:
    result = detect(_transcript(), _context())
    disclosures = result.factors_with(DetectionImpact.DISCLOSURE)
    assert disclosures
    assert all(factor.impact is DetectionImpact.DISCLOSURE for factor in disclosures)
    assert not result.refusals


# =============================================================================
# Policy edges
#
# Built by editing the shipped file, so these exercise the real loader rather
# than a hand-built object that could drift from what the YAML can express.
# =============================================================================


def _policy_with(tmp_path: Path, **sections: dict[str, object]):
    document = dict(yaml.safe_load(DEFAULT_CONTENT_POLICY_PATH.read_text(encoding="utf-8")))
    for name, overrides in sections.items():
        section = dict(document[name])
        section.update(overrides)
        document[name] = section
    path = tmp_path / "content_policy.yaml"
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    reset_content_policy_cache()
    return load_content_policy(path)


def test_enumeration_stops_at_the_ceiling_and_says_it_did(tmp_path: Path) -> None:
    """A truncation nobody is told about is a silent change of answer."""
    policy = _policy_with(tmp_path, selection={"max_candidates": 3})
    result = detect(_transcript(), DetectionContext(now=NOW, policy=policy))

    assert result.candidates_considered == 3
    assert any(factor.code == "enumeration_truncated" for factor in result.refusals)


def test_a_floor_nothing_clears_returns_nothing_and_names_the_best_it_saw(
    tmp_path: Path,
) -> None:
    """ "Lower the floor to see them" is the actionable half of the message."""
    policy = _policy_with(tmp_path, selection={"min_score": "0.99"})
    result = detect(_transcript(), DetectionContext(now=NOW, policy=policy))

    assert not result.has_moments
    factor = next(f for f in result.factors if f.code == "all_candidates_below_floor")
    assert "0.99" in factor.detail


def test_the_moment_cap_is_disclosed_when_more_cleared_the_floor(tmp_path: Path) -> None:
    policy = _policy_with(tmp_path, selection={"max_moments": 1, "max_overlap_ratio": "1.00"})
    result = detect(_transcript(), DetectionContext(now=NOW, policy=policy))

    assert len(result.moments) == 1
    assert any(factor.code == "moment_cap_reached" for factor in result.factors)


def test_a_window_with_a_single_permitted_length_scores_every_span_as_a_perfect_fit(
    tmp_path: Path,
) -> None:
    """There is nothing to prefer when the window admits exactly one length."""
    policy = _policy_with(
        tmp_path,
        clip={
            "hard_min_duration_s": 20,
            "hard_max_duration_s": 20,
            "default_min_duration_s": 20,
            "default_max_duration_s": 20,
            "default_target_duration_s": 20,
        },
    )
    # Five-second segments butted together, so a run of four is exactly 20s.
    gapless = Transcript(
        segments=tuple(
            TranscriptSegment(index * 5.0, index * 5.0 + 5.0, text, 0.9)
            for index, text in enumerate(SPEECH)
        ),
        language="en",
        model="fake",
        duration_s=50.0,
    )
    result = detect(
        gapless,
        DetectionContext(
            now=NOW,
            policy=policy,
            constraints=ContentConstraints(min_duration_s=20, max_duration_s=20),
        ),
    )

    assert result.moments
    for moment in result.moments:
        assert moment.duration_s == Decimal("20.000")
        fit = moment.signal(SignalCode.DURATION_FIT)
        assert fit is not None
        assert fit.value == Decimal("1")
        assert "the only length the window permits" in fit.detail


def test_speech_far_above_the_band_is_ranked_below_speech_inside_it(tmp_path: Path) -> None:
    """Double conversational speed is usually an artefact or an advert read."""
    policy = _policy_with(
        tmp_path, density={"min_words_per_second": "0.1", "max_words_per_second": "0.5"}
    )
    result = detect(_transcript(), DetectionContext(now=NOW, policy=policy))

    assert result.moments
    for moment in result.moments:
        density = moment.signal(SignalCode.SPEECH_DENSITY)
        assert density is not None
        assert density.value < Decimal("1")
        assert "above the band" in density.detail


def test_a_span_with_no_words_scores_zero_density_and_says_it_is_silent() -> None:
    """A span that is mostly silence has nothing in it - but it is one signal
    of six, so the span is ranked low rather than suppressed. What the operator
    needs is the word "silent" on the moment, not its absence from the list."""
    silent = Transcript(
        segments=tuple(
            TranscriptSegment(index * 10.0, index * 10.0 + 9.0, "   ", 0.9) for index in range(4)
        ),
        language="en",
        model="fake",
        duration_s=39.0,
    )
    result = detect(silent, _context())

    assert result.moments
    density = result.moments[0].signal(SignalCode.SPEECH_DENSITY)
    assert density is not None
    assert density.value == Decimal("0")
    assert "silent span" in density.detail


# =============================================================================
# The types refuse to hold nonsense
# =============================================================================


def test_a_signal_value_outside_zero_to_one_is_refused() -> None:
    with pytest.raises(ValueError, match="must be in"):
        SignalScore(
            code=SignalCode.DURATION_FIT, value=Decimal("1.5"), weight=Decimal("1"), detail="x"
        )


def test_a_negative_signal_weight_is_refused() -> None:
    with pytest.raises(ValueError, match="negative"):
        SignalScore(
            code=SignalCode.DURATION_FIT, value=Decimal("1"), weight=Decimal("-1"), detail="x"
        )


def test_a_moment_that_ends_before_it_starts_is_refused() -> None:
    with pytest.raises(ValueError, match="must be after"):
        _moment(start=Decimal("10"), end=Decimal("5"))


def test_a_moment_starting_before_the_media_is_refused() -> None:
    with pytest.raises(ValueError, match="start_s"):
        _moment(start=Decimal("-1"), end=Decimal("5"))


def test_a_moment_whose_segments_run_backwards_is_refused() -> None:
    with pytest.raises(ValueError, match="precedes"):
        _moment(segment_start=5, segment_end=2)


def _moment(
    *,
    start: Decimal = Decimal("0"),
    end: Decimal = Decimal("20"),
    segment_start: int = 0,
    segment_end: int = 3,
) -> Moment:
    return Moment(
        start_s=start,
        end_s=end,
        segment_start=segment_start,
        segment_end=segment_end,
        score=Decimal("0.5"),
        signals=(),
        excerpt="x",
        word_count=1,
        detector_version="test-1",
    )


def test_segment_count_is_inclusive_at_both_ends() -> None:
    assert _moment(segment_start=2, segment_end=4).segment_count == 3


def test_an_empty_result_has_no_best_moment() -> None:
    empty = Transcript(segments=(), language="en", model="fake", duration_s=0.0)
    assert detect(empty, _context()).best is None


def test_one_unbroken_segment_longer_than_the_window_yields_no_candidates() -> None:
    """What a transcriber that returns the whole file as one blob produces.

    There is no span to cut without a boundary to cut on, so the answer is an
    empty index rather than a clip sliced at an arbitrary second.
    """
    blob = Transcript(
        segments=(TranscriptSegment(0.0, 200.0, "One very long unbroken utterance.", 0.9),),
        language="en",
        model="fake",
        duration_s=200.0,
    )
    result = detect(blob, _context())

    assert not result.has_moments
    assert result.candidates_considered == 0
