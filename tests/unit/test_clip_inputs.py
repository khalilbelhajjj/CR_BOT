"""What the clip worker reads off a row before anything is planned (SPEC 24).

The functions here sit between a JSONB column and a render plan, and they are
the ones nothing else can catch. A planner that mis-plans is refused loudly by
its own factors; a renderer that mis-renders fails QC. These quietly produce a
*valid* plan for the wrong thing - a piece with its pauses left in, a caption
with no words in it, a crop measured against a template that asked for none -
and every downstream check passes.

They are also where old rows arrive. Every clip cut before this session has an
``assembled_from`` without ``spans``, and the answer for those has to be the
clip they always were.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from cros.core.domain.enums import ContentType
from cros.core.policies import load_render_policy
from cros.core.ports.transcription import TranscriptSegment, TranscriptWord
from cros.core.render import AssemblyPiece, SourceMedia, Span, TemplateSpec
from cros.infrastructure.fakes import FakeSalienceScanner
from cros.infrastructure.workers.clip_tasks import (
    _crop_path_for,
    _cue_words,
    _followed,
    _spans_of,
)

pytestmark = pytest.mark.unit

POLICY = load_render_policy()
SOURCE = SourceMedia(
    storage_key="assets/a/source.mp4",
    duration_s=Decimal("120"),
    media_type="video/mp4",
    width=1920,
    height=1080,
)


def _template(**kwargs: object) -> TemplateSpec:
    defaults: dict[str, object] = {
        "content_type": ContentType.CREATIVE_CLIP,
        "width": 1080,
        "height": 1920,
    }
    defaults.update(kwargs)
    return TemplateSpec(**defaults)  # type: ignore[arg-type]


# =============================================================================
# The spans a stored piece is rendered as
# =============================================================================


def test_a_piece_written_with_spans_is_rendered_as_those_spans() -> None:
    spans = _spans_of(
        {
            "start_s": "0",
            "end_s": "12",
            "spans": [
                {"start_s": "0.5", "end_s": "5.0"},
                {"start_s": "6.8", "end_s": "11.7"},
            ],
        }
    )

    assert spans == (
        Span(start_s=Decimal("0.5"), end_s=Decimal("5.0")),
        Span(start_s=Decimal("6.8"), end_s=Decimal("11.7")),
    )


def test_a_row_written_before_spans_existed_is_the_clip_it_always_was() -> None:
    """Every clip cut before this session. The bounds are always there, so the
    fallback is exact rather than approximate."""
    assert _spans_of({"start_s": "3", "end_s": "9"}) == (
        Span(start_s=Decimal("3"), end_s=Decimal("9")),
    )


@pytest.mark.parametrize(
    "spans",
    [
        "not a list",
        [],
        [{"start_s": "1"}],
        [{"start_s": "1", "end_s": "nonsense"}],
        [{"start_s": "1", "end_s": "2"}, None],
    ],
)
def test_an_unreadable_span_list_falls_back_to_the_bounds(spans: Any) -> None:
    """**Falls back rather than fails**, and that is the judgement worth
    stating: a clip rendered with its pauses left in is a worse clip, not a
    wrong one, and the piece's outer bounds are always on the row. Refusing here
    would throw away a whole edit over a formatting fault in an optimisation.
    """
    assert _spans_of({"start_s": "3", "end_s": "9", "spans": spans}) == (
        Span(start_s=Decimal("3"), end_s=Decimal("9")),
    )


def test_one_bad_span_discards_the_whole_list_rather_than_part_of_it() -> None:
    """Half a set of spans is a piece missing its middle - a clip that jumps
    over material nobody chose to cut. The bounds are the only other coherent
    answer, so they are the answer."""
    assert _spans_of(
        {
            "start_s": "0",
            "end_s": "12",
            "spans": [{"start_s": "0", "end_s": "5"}, {"start_s": "6", "end_s": "bad"}],
        }
    ) == (Span(start_s=Decimal("0"), end_s=Decimal("12")),)


# =============================================================================
# The words behind a caption
# =============================================================================


def _segment(*words: tuple[float, float, str]) -> TranscriptSegment:
    return TranscriptSegment(
        start_s=0.0,
        end_s=10.0,
        text=" ".join(text for _, _, text in words),
        words=tuple(
            TranscriptWord(start_s=start, end_s=end, text=text) for start, end, text in words
        ),
    )


def test_a_segments_words_become_cue_words_with_their_timings() -> None:
    words = _cue_words(_segment((1.0, 1.4, "twelve"), (1.5, 2.2, "thousand")))

    assert [(str(w.start_s), w.text) for w in words] == [("1.0", "twelve"), ("1.5", "thousand")]


def test_a_segment_from_before_word_timings_yields_none() -> None:
    """Which is what every transcript decoded before this session is. The
    caption falls back to the still one rather than to an estimate."""
    assert _cue_words(TranscriptSegment(start_s=0.0, end_s=4.0, text="no timings")) == ()


def test_a_timed_token_with_no_word_in_it_is_dropped() -> None:
    """Some decoders emit a timed token for the pause between sentences. A
    highlight on an empty string is a highlight that appears to be on nothing."""
    words = _cue_words(_segment((1.0, 1.4, "kept"), (1.5, 1.6, "   ")))

    assert [w.text for w in words] == ["kept"]


# =============================================================================
# Whether the crop is measured at all
# =============================================================================


SPAN = Span(start_s=Decimal("0"), end_s=Decimal("10"))


def test_a_crop_is_measured_and_the_path_reaches_the_caller() -> None:
    scanner = FakeSalienceScanner(centre_x=Decimal("0.20"))

    path = _crop_path_for(
        SOURCE,
        span=SPAN,
        template=_template(fit="CROP", follow_picture=True),
        scanner=scanner,
        policy=POLICY,
    )

    assert len(scanner.requests) == 1
    assert round(scanner.requests[0].window_ratio, 3) == Decimal("0.316"), "the crop's own width"
    assert [str(point.centre_x) for point in path] == ["0.20"]


def test_a_template_that_does_not_ask_for_it_is_not_scanned_at_all() -> None:
    """Which is **every template that has not thought about it**, because the
    default is off. Skipped rather than run and discarded: it costs a decode
    pass, and a decode nobody uses is the render budget spent on a still frame.
    """
    scanner = FakeSalienceScanner(centre_x=Decimal("0.20"))

    path = _crop_path_for(
        SOURCE, span=SPAN, template=_template(fit="CROP"), scanner=scanner, policy=POLICY
    )

    assert path == ()
    assert scanner.requests == []
    assert _template().follow_picture is False, "the default is off, and that is the point"


def test_a_template_that_crops_nothing_sideways_is_not_scanned() -> None:
    scanner = FakeSalienceScanner(centre_x=Decimal("0.20"))

    _crop_path_for(
        SOURCE, span=SPAN, template=_template(fit="PAD"), scanner=scanner, policy=POLICY
    )

    assert scanner.requests == []


def test_a_scanner_that_fails_leaves_the_crop_centred_rather_than_failing_the_clip() -> None:
    """The whole design of this path. A missing measurement is the clip CROS has
    always produced; a failed render is not a clip at all."""
    assert (
        _crop_path_for(
            SOURCE,
            span=SPAN,
            template=_template(fit="CROP", follow_picture=True),
            scanner=FakeSalienceScanner(fails=True),
            policy=POLICY,
        )
        == ()
    )


def test_an_unwired_scanner_is_survivable() -> None:
    assert (
        _crop_path_for(
            SOURCE,
            span=SPAN,
            template=_template(fit="CROP", follow_picture=True),
            scanner=None,
            policy=POLICY,
        )
        == ()
    )


# =============================================================================
# A piece gets one path per span
# =============================================================================


def test_every_span_of_a_piece_is_measured_separately() -> None:
    """Each span is its own cut with its own timeline. One path across a piece
    whose pauses were removed would place the crop by a clock the render does
    not have."""
    scanner = FakeSalienceScanner(centre_x=Decimal("0.20"))
    piece = AssemblyPiece(
        source=SOURCE,
        spans=(
            Span(start_s=Decimal("0"), end_s=Decimal("5")),
            Span(start_s=Decimal("8"), end_s=Decimal("14")),
        ),
    )

    followed = _followed(
        piece,
        template=_template(fit="CROP", follow_picture=True),
        scanner=scanner,
        policy=POLICY,
    )

    assert len(scanner.requests) == 2
    assert [call.start_s for call in scanner.requests] == [Decimal("0"), Decimal("8")]
    assert len(followed.crop_paths) == 2


def test_a_piece_nothing_was_measured_for_is_returned_unchanged() -> None:
    """Identity, not a copy carrying empty paths: ``crop_paths`` being empty is
    what every downstream reader treats as "the crop is centred", and a tuple of
    empty tuples is a different thing that means the same - which is one
    representation too many."""
    piece = AssemblyPiece.whole(SOURCE, Span(start_s=Decimal("0"), end_s=Decimal("5")))

    followed = _followed(
        piece,
        template=_template(fit="PAD"),
        scanner=FakeSalienceScanner(centre_x=Decimal("0.20")),
        policy=POLICY,
    )

    assert followed is piece
