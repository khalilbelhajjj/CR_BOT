"""The moving caption that silently became a still one.

A template asks for the word being spoken to light up - the one thing that
makes a burned caption read as a voice rather than a paragraph. A transcript
with no word timings gets a still caption instead. The clip renders, QC passes
every check it has, and the file is simply not what was asked for.

The renderer logs it. A log line is not somewhere an operator watching on a
phone will ever look, and on a single frame the difference is invisible - which
is how a real clip reached review with the wrong captions and nothing said so.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from cros.core.domain.enums import ContentType
from cros.core.render import (
    BurnCaptions,
    CaptionCue,
    CaptionStyle,
    CueWord,
    Cut,
    PlanImpact,
    PlanResult,
    Position,
    RenderPlan,
)
from cros.infrastructure.workers.clip_tasks import _disclose_still_captions

pytestmark = pytest.mark.unit

NOW = datetime(2026, 9, 10, 12, 0, tzinfo=UTC)
_CODE = "captions_still_no_word_timings"


def _captions(style: CaptionStyle) -> BurnCaptions:
    return BurnCaptions(
        position=Position.BOTTOM,
        font_size_ratio=Decimal("0.05"),
        max_chars_per_line=18,
        max_lines=2,
        box_colour="#101820",
        text_colour="#FFFFFF",
        style=style,
    )


def _result(style: CaptionStyle) -> PlanResult:
    plan = RenderPlan(
        cuts=(
            Cut(source_storage_key="assets/a/source", start_s=Decimal("0"), end_s=Decimal("10")),
        ),
        content_type=ContentType.CREATIVE_CLIP,
        width=1080,
        height=1920,
        fps=30,
        ops=(_captions(style),),
        template_name="t",
        template_version=1,
        renderer_version="ffmpeg-1.3",
    )
    return PlanResult(plan=plan, factors=(), policy_version="1", planned_at=NOW)


def _cue(*, timed: bool) -> CaptionCue:
    words = (CueWord(start_s=Decimal("0"), end_s=Decimal("1"), text="hello"),) if timed else ()
    return CaptionCue(start_s=Decimal("0"), end_s=Decimal("2"), text="hello there", words=words)


def _codes(result: PlanResult) -> set[str]:
    return {factor.code for factor in result.factors}


class TestWhenItIsSaid:
    def test_word_style_with_no_timings_is_disclosed(self) -> None:
        result = _disclose_still_captions(_result(CaptionStyle.WORD), [_cue(timed=False)])

        assert _CODE in _codes(result)

    def test_it_is_an_adjustment_not_a_note(self) -> None:
        """The clip is not the one the template asked for. That is what an
        adjustment means here, and it is what puts it on the card."""
        result = _disclose_still_captions(_result(CaptionStyle.WORD), [_cue(timed=False)])

        factor = next(f for f in result.factors if f.code == _CODE)
        assert factor.impact is PlanImpact.ADJUSTMENT

    def test_the_remedy_is_named(self) -> None:
        """It is not a template change - the words have to come from the decoder."""
        result = _disclose_still_captions(_result(CaptionStyle.WORD), [_cue(timed=False)])

        factor = next(f for f in result.factors if f.code == _CODE)
        assert "re-transcribe" in factor.detail.lower()


class TestWhenItIsNot:
    def test_timed_words_say_nothing(self) -> None:
        result = _disclose_still_captions(_result(CaptionStyle.WORD), [_cue(timed=True)])

        assert _CODE not in _codes(result)

    def test_one_timed_cue_among_untimed_ones_says_nothing(self) -> None:
        """The renderer falls back per cue, so a mixed transcript still moves.
        Disclosing that as "no word timings" would be false."""
        cues = [_cue(timed=False), _cue(timed=True), _cue(timed=False)]

        result = _disclose_still_captions(_result(CaptionStyle.WORD), cues)

        assert _CODE not in _codes(result)

    def test_a_static_template_says_nothing(self) -> None:
        """It asked for a still caption and got one."""
        result = _disclose_still_captions(_result(CaptionStyle.STATIC), [_cue(timed=False)])

        assert _CODE not in _codes(result)

    def test_no_cues_at_all_says_nothing(self) -> None:
        """A plan that burns no captions, or one the renderer will refuse for
        its own reason. Not this function's finding either way."""
        result = _disclose_still_captions(_result(CaptionStyle.WORD), [])

        assert _CODE not in _codes(result)

    def test_a_refused_plan_is_returned_untouched(self) -> None:
        refused = PlanResult(plan=None, factors=(), policy_version="1", planned_at=NOW)

        assert _disclose_still_captions(refused, [_cue(timed=False)]) is refused
