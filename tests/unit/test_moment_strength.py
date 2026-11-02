"""The strong-moment layer: the opening's words, the beats, and the judge."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from _aix_transcript import AIX_LINES
from cros.core.content.beat_judge import MAX_JUDGED, judge_request, parse_ratings
from cros.core.content.beats import detect_beats, hook_of, overlaps, with_judgement
from cros.core.content.models import Moment
from cros.core.content.strength import BASE, opening_strength
from cros.core.errors import ProviderError
from cros.core.policies import load_content_policy
from cros.core.ports.llm import LLMResponse
from cros.core.ports.transcription import Transcript, TranscriptSegment

NOW = datetime(2026, 11, 2, tzinfo=UTC)

#: The FundingPips video's opening, as the transcriber heard it. The published
#: edit of it opened on the first two lines.
FUNDING_PIPS = (
    (
        0.08,
        4.6,
        "Last two weeks you successfully passed your Funding Pips account with 100% win rate in",
    ),
    (
        4.6,
        10.36,
        "one day without a loss with all the valuations but after Funding Pips they banned you.",
    ),
    (10.36, 12.44, "Why did Funding Pips ban you?"),
    (12.44, 17.4, "You know one thing it comes to trading is all about the rules especially with"),
    (17.4, 18.4, "Funding Pips."),
    (18.4, 19.48, "It's all about the rules."),
    (19.48, 23.8, "If you do break a rule and then you get banned"),
    (23.8, 27.2, "for breaking that rule, there is no going back basically."),
    (27.2, 28.2, "There's no going back."),
    (
        29.08,
        35.0,
        "And there's a lot of ways people actually get banned from prop firms like breaking",
    ),
    (35.0, 36.0, "rules."),
    (36.0, 37.76, "I'll give you an example."),
)


def _segments(rows: tuple[tuple[float, float, str], ...]) -> tuple[TranscriptSegment, ...]:
    return tuple(TranscriptSegment(start_s=a, end_s=b, text=t, confidence=0.9) for a, b, t in rows)


def _moment(start: str, end: str, *, score: str = "0.5") -> Moment:
    return Moment(
        start_s=Decimal(start),
        end_s=Decimal(end),
        segment_start=0,
        segment_end=0,
        score=Decimal(score),
        signals=(),
        excerpt=f"{start}-{end}",
        word_count=3,
        detector_version="t",
    )


# --- The opening's words ------------------------------------------------------


def test_a_plain_statement_scores_the_base() -> None:
    value, detail = opening_strength(("The weather was mild.",))
    assert value == BASE
    assert detail == "a plain statement"


def test_a_question_a_number_and_a_claim_each_raise_it_and_are_named() -> None:
    value, detail = opening_strength(("Why did they ban a trader with a 100% win rate?",))
    assert value > Decimal("0.75")
    assert "asks a question" in detail
    assert "carries a number" in detail
    assert "ban" in detail


def test_a_step_number_is_not_a_figure() -> None:
    _, detail = opening_strength(("Step 2. Save account credentials locally.",))
    assert "carries a number" not in detail


@pytest.mark.parametrize(
    ("line", "why"),
    [
        ("And there's a lot of ways people get banned.", "leaning on what came before"),
        ("Hey guys, welcome back to the channel!", "talks about the video"),
        ("Click copy command on the challenge page.", "instruction to a screen"),
        ("Dans cette vidéo je vais te montrer pourquoi.", "talks about the video"),
        ("Donc tu vois, c'est pour ça.", "leaning on what came before"),
    ],
)
def test_an_opening_that_sinks_says_why(line: str, why: str) -> None:
    value, detail = opening_strength((line,))
    assert why in detail
    assert value < BASE + Decimal("0.2")


def test_a_sunk_opening_ranks_below_the_same_line_standing_alone() -> None:
    alone, _ = opening_strength(("Nobody tells you the biggest mistake.",))
    leaning, _ = opening_strength(("And nobody tells you the biggest mistake.",))
    assert leaning < alone


def test_french_hooks_are_read() -> None:
    _, detail = opening_strength(("Pourquoi personne ne te dit cette erreur ?",))
    assert "asks a question" in detail
    assert "makes a claim" in detail


def test_the_detector_now_ranks_the_hook_passage_first() -> None:
    from cros.core.content import DetectionContext
    from cros.core.content.moments import detect
    from cros.core.ports.transcription import Transcript

    segments = _segments(FUNDING_PIPS)
    result = detect(
        Transcript(segments=segments, language="en", model="t", duration_s=37.76),
        DetectionContext(now=NOW, policy=load_content_policy()),
    )
    assert result.moments[0].start_s == Decimal("0.080")


# --- The source's strong moments ---------------------------------------------


GAP = Decimal("0.5")


def _aix_moments() -> tuple[Moment, ...]:
    segments = _segments(AIX_LINES)
    return detect_beats(
        Transcript(segments=segments, language="en", model="t", duration_s=141.45),
        policy=load_content_policy(),
        now=NOW,
        max_s=6,
        gap_s=GAP,
    ).moments


def test_strong_moments_fit_the_originality_ceiling_and_never_touch() -> None:
    moments = _aix_moments()
    assert len(moments) >= 3
    for index, moment in enumerate(moments):
        assert Decimal("2") <= moment.duration_s <= Decimal("6")
        # Within the gate's join gap, two moments played in order are one passage.
        assert not overlaps(moment, moments[:index], gap_s=GAP)


def test_a_strong_moment_is_whole_sentences() -> None:
    policy = load_content_policy()
    for moment in _aix_moments():
        assert moment.excerpt[0].isupper() or moment.excerpt[0].isdigit()
        assert policy.ends_sentence(moment.excerpt), moment.excerpt


def test_the_strongest_moment_of_the_source_is_a_hook_not_a_step() -> None:
    best = _aix_moments()[0]
    # The two lines the published edit and the judge each opened on.
    assert best.excerpt.startswith(("Wish your AI", "Security warning!"))
    assert hook_of(best) >= Decimal("0.6")


def test_the_meta_line_is_never_a_strong_moment() -> None:
    assert not any("walk you through" in moment.excerpt for moment in _aix_moments())


def test_the_brief_s_clip_length_does_not_stretch_a_beat() -> None:
    from cros.core.domain.rules_spec import ContentConstraints

    segments = _segments(AIX_LINES)
    result = detect_beats(
        Transcript(segments=segments, language="en", model="t", duration_s=141.45),
        policy=load_content_policy(),
        now=NOW,
        constraints=ContentConstraints(min_duration_s=15, max_duration_s=60),
        max_s=6,
        gap_s=GAP,
    )
    assert result.moments
    assert all(moment.duration_s <= Decimal("6") for moment in result.moments)


def test_a_judgement_blends_half_and_half_and_reranks() -> None:
    moments = (_moment("0", "5", score="0.8"), _moment("10", "15", score="0.6"))
    rated = with_judgement(moments, {0: (2, "a greeting"), 1: (10, "a contradiction")})
    assert [moment.start_s for moment in rated] == [Decimal("10"), Decimal("0")]
    assert rated[0].score == Decimal("0.800000")
    assert rated[0].judge == "10/10 - a contradiction"
    assert "Judge 10/10 - a contradiction." in rated[0].reason()


def test_an_unrated_moment_keeps_its_score_and_stays_unjudged() -> None:
    moments = (_moment("0", "5", score="0.7"), _moment("10", "15", score="0.6"))
    rated = with_judgement(moments, {1: (9, "strong")})
    unrated = next(moment for moment in rated if moment.start_s == Decimal("0"))
    assert unrated.score == Decimal("0.7")
    assert unrated.judge == ""


# --- The judge ----------------------------------------------------------------


def _answer(parsed: object, finish: str = "stop") -> LLMResponse:
    return LLMResponse(text="{}", model="m", finish_reason=finish, parsed=parsed)  # type: ignore[arg-type]


def test_the_request_numbers_at_most_max_judged_lines() -> None:
    beats = tuple(_moment(str(i * 10), str(i * 10 + 6)) for i in range(MAX_JUDGED + 3))
    request = judge_request(beats)
    user = request.messages[-1].content
    assert f"{MAX_JUDGED}. " in user
    assert f"{MAX_JUDGED + 1}. " not in user
    assert request.json_schema is not None


def test_a_complete_answer_parses_to_indices() -> None:
    ratings = parse_ratings(
        _answer(
            {"ratings": [{"line": 2, "score": 7, "why": "b"}, {"line": 1, "score": 3, "why": "a"}]}
        ),
        judged=2,
    )
    assert ratings == {0: (3, "a"), 1: (7, "b")}


@pytest.mark.parametrize(
    "parsed",
    [
        None,
        {"ratings": "none"},
        {"ratings": [{"line": 1, "score": 11, "why": ""}, {"line": 2, "score": 5, "why": ""}]},
        {"ratings": [{"line": 3, "score": 5, "why": ""}, {"line": 2, "score": 5, "why": ""}]},
        {"ratings": [{"line": 1, "score": 5, "why": ""}, {"line": 1, "score": 5, "why": ""}]},
        {"ratings": [{"line": 1, "score": 5, "why": ""}]},
        {"ratings": [{"line": 1, "score": True, "why": ""}, {"line": 2, "score": 5, "why": ""}]},
    ],
)
def test_a_bad_answer_raises_rather_than_inventing_a_rating(parsed: object) -> None:
    with pytest.raises(ProviderError):
        parse_ratings(_answer(parsed), judged=2)


def test_a_truncated_answer_raises() -> None:
    with pytest.raises(ProviderError):
        parse_ratings(_answer({"ratings": []}, finish="length"), judged=0)
