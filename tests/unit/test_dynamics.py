"""When the frame pushes in, and what FFmpeg is told to do about it (SPEC 24).

Three things are pinned here, and they are the three that would fail silently.

**The refusals**, because a punch-in that fires on everything is the seasick
effect that reads as a fault in the file, and nothing downstream would ever
complain about it. **The rebasing onto the cut's clock**, because a path in
source seconds renders as a zoom that never arrives - the expression is
evaluated against a cut that starts at zero. **The three ``zoompan`` options**,
because each of their defaults produces a clip that plays: ``d=90`` runs it at a
thirtieth speed, ``fps=25`` drifts against its own audio, and a wrong ``s``
pads. All three pass QC.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from cros.core.ports.transcription import TranscriptWord
from cros.core.render.dynamics import LoudnessEnvelope, ZoomRules, plan_zoom
from cros.core.render.models import ZoomPoint
from cros.infrastructure.video.ffmpeg_renderer import _zoom_filter

pytestmark = pytest.mark.unit


RULES = ZoomRules(
    rise_db=Decimal("6"),
    scale=Decimal("1.12"),
    attack_s=Decimal("0.25"),
    min_gap_s=Decimal("3"),
    max_punches=3,
    min_cut_s=Decimal("4"),
)


def _words(count: int = 40, *, every: int = 8) -> tuple[TranscriptWord, ...]:
    """Speech at two words a second, with a sentence ending every ``every``."""
    return tuple(
        TranscriptWord(
            start_s=index * 0.5,
            end_s=index * 0.5 + 0.3,
            text="mot." if index % every == every - 1 else "mot",
        )
        for index in range(count)
    )


def _envelope(*, loud_at: tuple[float, ...] = (), floor: str = "-20") -> LoudnessEnvelope:
    """A flat floor, with a burst in the two windows covering each instant."""
    levels = [Decimal(floor)] * 200
    for when in loud_at:
        index = int(when / 0.2)
        levels[index] = levels[index + 1] = Decimal("-8")
    return LoudnessEnvelope(levels=tuple(levels), start_s=Decimal("0"), window_s=Decimal("0.2"))


# =============================================================================
# What it refuses
# =============================================================================


class TestItDeclines:
    """Every one of these renders a clip identical to the one CROS made before
    this module existed, which is the property that makes the feature safe."""

    def test_without_an_envelope_because_the_audio_could_not_be_read(self) -> None:
        assert (
            plan_zoom(_words(), None, start_s=Decimal("0"), end_s=Decimal("20"), rules=RULES) == ()
        )

    def test_on_a_cut_too_short_to_hold_the_ramp(self) -> None:
        envelope = _envelope(loud_at=(4.0,))
        assert (
            plan_zoom(_words(), envelope, start_s=Decimal("0"), end_s=Decimal("3"), rules=RULES)
            == ()
        )

    def test_when_the_speaker_never_gets_louder(self) -> None:
        """A sentence beginning is not evidence of anything - there are twelve
        of them a minute. The rise is what separates one from the rest."""
        flat = _envelope()
        assert (
            plan_zoom(_words(), flat, start_s=Decimal("0"), end_s=Decimal("20"), rules=RULES) == ()
        )

    def test_when_the_rise_lands_nowhere_near_a_phrase(self) -> None:
        """Loud in the middle of a sentence is somebody raising their voice
        mid-clause, and cutting the frame there lands on half a word."""
        envelope = _envelope(loud_at=(5.4,))
        assert (
            plan_zoom(_words(), envelope, start_s=Decimal("0"), end_s=Decimal("20"), rules=RULES)
            == ()
        )

    def test_when_the_policy_asks_for_none(self) -> None:
        """``max_punches: 0`` is how the whole feature is turned off without
        editing anything else, so it has to reach here as zero punches."""
        rules = ZoomRules(
            rise_db=RULES.rise_db,
            scale=RULES.scale,
            attack_s=RULES.attack_s,
            min_gap_s=RULES.min_gap_s,
            max_punches=0,
            min_cut_s=RULES.min_cut_s,
        )
        envelope = _envelope(loud_at=(4.0, 8.0, 12.0))
        assert (
            plan_zoom(_words(), envelope, start_s=Decimal("0"), end_s=Decimal("20"), rules=rules)
            == ()
        )


# =============================================================================
# What it does
# =============================================================================


class TestItPunches:
    def test_a_rise_on_a_phrase_boundary_tightens_the_frame(self) -> None:
        envelope = _envelope(loud_at=(4.0,))
        path = plan_zoom(_words(), envelope, start_s=Decimal("0"), end_s=Decimal("20"), rules=RULES)

        assert path[0] == ZoomPoint(at_s=Decimal("0"), scale=Decimal("1"))
        assert path[1] == ZoomPoint(at_s=Decimal("4.000"), scale=Decimal("1"))
        assert path[2] == ZoomPoint(at_s=Decimal("4.250"), scale=Decimal("1.12"))

    def test_the_path_is_on_the_cut_s_clock_and_not_the_source_s(self) -> None:
        """The defect this prevents is invisible in every record.

        The renderer seeks the input, so a cut beginning at 0:04 of the file has
        frames starting at zero. A path left in source seconds is an expression
        that never fires, and the clip renders perfectly with no zoom in it.
        """
        envelope = _envelope(loud_at=(8.0,))
        path = plan_zoom(_words(), envelope, start_s=Decimal("4"), end_s=Decimal("20"), rules=RULES)

        assert path[1].at_s == Decimal("4.000"), "8s of the source is 4s into a cut starting at 4s"

    def test_a_second_punch_releases_rather_than_compounding(self) -> None:
        """Two tightenings in a row would reach 1.25 and then 1.40, which is a
        crop into mush - and holding forever leaves the whole back half tight."""
        envelope = _envelope(loud_at=(4.0, 8.0))
        path = plan_zoom(_words(), envelope, start_s=Decimal("0"), end_s=Decimal("20"), rules=RULES)

        scales = [point.scale for point in path]
        assert max(scales) == Decimal("1.12")
        assert scales[-1] == Decimal("1")

    def test_no_more_punches_than_the_ceiling(self) -> None:
        envelope = _envelope(loud_at=(4.0, 8.0, 12.0, 16.0, 20.0, 24.0))
        path = plan_zoom(
            _words(60), envelope, start_s=Decimal("0"), end_s=Decimal("28"), rules=RULES
        )

        ramps = sum(1 for point in path if point.scale == Decimal("1.12"))
        assert ramps <= RULES.max_punches

    def test_the_first_word_of_a_cut_is_never_a_candidate(self) -> None:
        """The cut is already a change of frame. Punching on top of it doubles
        the event and neither half reads."""
        envelope = _envelope(loud_at=(0.0, 4.0))
        path = plan_zoom(_words(), envelope, start_s=Decimal("0"), end_s=Decimal("20"), rules=RULES)

        assert all(point.at_s == 0 or point.at_s >= Decimal("4") for point in path)


# =============================================================================
# What FFmpeg is told
# =============================================================================


class TestTheFilter:
    """The three defaults that each produce a clip that plays and is wrong."""

    PATH = (
        ZoomPoint(at_s=Decimal("0"), scale=Decimal("1")),
        ZoomPoint(at_s=Decimal("2.000"), scale=Decimal("1")),
        ZoomPoint(at_s=Decimal("2.250"), scale=Decimal("1.12")),
    )

    def test_one_output_frame_per_input_frame(self) -> None:
        """``d`` defaults to 90, which emits ninety frames per input frame: the
        clip runs at a thirtieth speed with the audio still the right length."""
        assert ":d=1:" in _zoom_filter(self.PATH, 30, width=1080, height=1920)

    def test_the_output_rate_is_stated_and_is_the_plan_s(self) -> None:
        """``fps`` defaults to 25. On a 30fps output that retimes the video
        against its own audio, and every frame in the result is correct."""
        assert ":fps=30" in _zoom_filter(self.PATH, 30, width=1080, height=1920)

    def test_the_output_size_is_the_frame_it_was_handed(self) -> None:
        """``zoompan`` pads to ``s`` when they disagree."""
        assert ":s=1080x1920:" in _zoom_filter(self.PATH, 30, width=1080, height=1920)

    def test_the_clock_is_the_frame_counter_and_not_t(self) -> None:
        """The container is on FFmpeg 5.1 and the host on 9.0, which is the gap
        that already produced the ``crop:eval`` trap. ``on`` exists on both."""
        expression = _zoom_filter(self.PATH, 30, width=1080, height=1920)
        assert "(on/30)" in expression

    def test_no_filter_at_all_for_a_frame_that_never_moves(self) -> None:
        """An empty string, not a filter evaluating to 1. A clip rendered today
        must produce the same filtergraph as one rendered before this existed,
        or every plan in the audit log stops being comparable."""
        held = (
            ZoomPoint(at_s=Decimal("0"), scale=Decimal("1")),
            ZoomPoint(at_s=Decimal("5"), scale=Decimal("1")),
        )
        assert _zoom_filter((), 30, width=1080, height=1920) == ""
        assert _zoom_filter(held, 30, width=1080, height=1920) == ""

    def test_no_filter_when_the_output_rate_is_unknown(self) -> None:
        """A plan that states no rate keeps whatever the source runs at, which
        is not knowable here - and guessing is what ``fps=25`` already does."""
        assert _zoom_filter(self.PATH, None, width=1080, height=1920) == ""
