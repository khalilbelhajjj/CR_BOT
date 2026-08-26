"""QC: is this the file we planned? (SPEC 24, SPEC 25)

The tests are shaped by one property of the state machine: ``QC_FAILED`` is
terminal. A check that fails throws the clip away, so every check here has to
fail *only* when the renderer did not do what it was told - and everything it
cannot establish has to be skipped out loud rather than counted as a pass.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from cros.core.domain.enums import ContentType
from cros.core.policies import RenderPolicy, load_render_policy
from cros.core.render.models import Cut, RenderPlan, Trim
from cros.core.render.qc import CheckOutcome, MediaProbe, QCReport, check_clip

pytestmark = pytest.mark.unit

NOW = datetime(2026, 8, 17, 12, 0, tzinfo=UTC)


@pytest.fixture(scope="module")
def policy() -> RenderPolicy:
    return load_render_policy()


def _plan(*, fps: int | None = None, expects_audio: bool = True) -> RenderPlan:
    return RenderPlan(
        expects_audio=expects_audio,
        cuts=(
            Cut(
                source_storage_key="assets/1/source",
                start_s=Decimal("10.000"),
                end_s=Decimal("40.000"),
            ),
        ),
        content_type=ContentType.CREATIVE_CLIP,
        width=1080,
        height=1920,
        fps=fps,
        ops=(Trim(start_s=Decimal("10.000"), end_s=Decimal("40.000")),),
        template_name="vertical-captions",
        template_version=3,
        renderer_version="ffmpeg-1.0",
    )


def _probe(**kwargs: object) -> MediaProbe:
    defaults: dict[str, object] = {
        "duration_s": Decimal("30.000"),
        "width": 1080,
        "height": 1920,
        "size_bytes": 4_200_000,
        "has_audio": True,
        "video_codec": "h264",
        "audio_codec": "aac",
    }
    defaults.update(kwargs)
    return MediaProbe(**defaults)  # type: ignore[arg-type]


def _report(policy: RenderPolicy, **kwargs: object) -> QCReport:
    expects_audio = bool(kwargs.pop("expect_audio", True))
    plan = kwargs.pop("plan", None) or _plan(expects_audio=expects_audio)
    return check_clip(
        plan=plan,  # type: ignore[arg-type]
        probe=_probe(**kwargs),
        policy=policy,
        now=NOW,
    )


def _outcome(report: QCReport, code: str) -> CheckOutcome:
    return next(check.outcome for check in report.checks if check.code == code)


# =============================================================================
# The ordinary case
# =============================================================================


def test_a_file_that_matches_its_plan_passes(policy: RenderPolicy) -> None:
    report = _report(policy)

    assert report.passed
    assert not report.failures


def test_every_check_carries_both_numbers_even_when_it_passed(policy: RenderPolicy) -> None:
    """ "duration_within_tolerance: FAILED" sends someone to the logs. "expected
    30.000s, observed 12.480s" ends the investigation."""
    for check in _report(policy).checks:
        assert check.expected
        assert check.observed


# =============================================================================
# Duration
# =============================================================================


def test_rounding_to_a_keyframe_is_not_a_failure(policy: RenderPolicy) -> None:
    report = _report(policy, duration_s=Decimal("30.180"))

    assert _outcome(report, "duration_within_tolerance") is CheckOutcome.PASSED
    assert report.passed


def test_the_wrong_span_fails(policy: RenderPolicy) -> None:
    """The one failure no other measurement here would notice: a clip cut from
    the wrong place is the right size, codec and shape."""
    report = _report(policy, duration_s=Decimal("12.480"))

    assert not report.passed
    assert [check.code for check in report.failures] == ["duration_within_tolerance"]


# =============================================================================
# Frame
# =============================================================================


def test_a_frame_that_is_not_the_planned_size_fails(policy: RenderPolicy) -> None:
    """No tolerance: the renderer was given the pixel size as a number."""
    report = _report(policy, width=1078)

    assert not report.passed
    assert _outcome(report, "frame_matches_plan") is CheckOutcome.FAILED


# =============================================================================
# Size
# =============================================================================


def test_a_file_too_small_to_hold_the_clip_fails(policy: RenderPolicy) -> None:
    """A black or truncated encode has the right duration and the right frame."""
    report = _report(policy, size_bytes=2048)

    assert not report.passed
    assert _outcome(report, "size_within_bounds") is CheckOutcome.FAILED


def test_a_file_no_platform_would_accept_fails(policy: RenderPolicy) -> None:
    report = _report(policy, size_bytes=policy.qc.max_output_bytes + 1)

    assert not report.passed
    assert _outcome(report, "size_within_bounds") is CheckOutcome.FAILED


# =============================================================================
# Audio
# =============================================================================


def test_a_dropped_audio_stream_fails(policy: RenderPolicy) -> None:
    """The common and invisible filter-chain failure."""
    report = _report(policy, has_audio=False)

    assert not report.passed
    assert _outcome(report, "audio_track_present") is CheckOutcome.FAILED


def test_a_clip_from_silent_source_is_not_failed_for_being_silent(
    policy: RenderPolicy,
) -> None:
    """The caller read the source, so the caller knows. A check that guessed
    would fail clips whose audio was correctly left alone."""
    report = _report(policy, has_audio=False, expect_audio=False)

    assert report.passed
    assert _outcome(report, "audio_track_present") is CheckOutcome.SKIPPED


def test_a_skipped_check_is_named_in_the_explanation(policy: RenderPolicy) -> None:
    """A skip is not a pass, and the reviewer is told what was not verified."""
    report = _report(policy, expect_audio=False)

    assert report.passed
    assert "not checked: audio_track_present" in report.explain()


# =============================================================================
# Codec
# =============================================================================


def test_a_codec_the_policy_did_not_choose_fails(policy: RenderPolicy) -> None:
    """It can play in review and not in the feed, which is the worst place to
    find out."""
    report = _report(policy, video_codec="vp9")

    assert not report.passed
    assert _outcome(report, "video_codec_matches_policy") is CheckOutcome.FAILED


def test_an_unreported_codec_is_skipped_not_assumed(policy: RenderPolicy) -> None:
    report = _report(policy, video_codec=None)

    assert report.passed
    assert _outcome(report, "video_codec_matches_policy") is CheckOutcome.SKIPPED


# =============================================================================
# Frame rate
# =============================================================================


def test_a_plan_that_forced_no_frame_rate_checks_none(policy: RenderPolicy) -> None:
    """Inventing an expectation - "it should be 30" - would fail perfectly good
    25fps footage."""
    report = _report(policy, fps=Decimal("25"))

    assert _outcome(report, "fps_matches_plan") is CheckOutcome.SKIPPED


def test_a_rational_frame_rate_is_within_a_frame_of_the_planned_one(
    policy: RenderPolicy,
) -> None:
    """30000/1001 is what everybody calls 30fps."""
    report = _report(policy, plan=_plan(fps=30), fps=Decimal("29.97"))

    assert _outcome(report, "fps_matches_plan") is CheckOutcome.PASSED


def test_a_frame_rate_the_renderer_ignored_fails(policy: RenderPolicy) -> None:
    report = _report(policy, plan=_plan(fps=30), fps=Decimal("60"))

    assert not report.passed
    assert _outcome(report, "fps_matches_plan") is CheckOutcome.FAILED


# =============================================================================
# The report
# =============================================================================


def test_the_report_names_the_renderer_and_the_policy(policy: RenderPolicy) -> None:
    """A clip reviewed in January and one rendered in June are known to differ
    if they do."""
    report = _report(policy)

    assert report.renderer_version == "ffmpeg-1.0"
    assert report.policy_version == policy.version_tag


def test_the_payload_lists_what_failed_without_reading_every_check(
    policy: RenderPolicy,
) -> None:
    payload = _report(policy, duration_s=Decimal("5.000"), has_audio=False).payload()

    assert payload["passed"] is False
    assert set(payload["failed"]) == {"duration_within_tolerance", "audio_track_present"}
    assert len(payload["checks"]) == len(_report(policy).checks)


def test_a_failure_explains_itself_with_both_numbers(policy: RenderPolicy) -> None:
    explanation = _report(policy, duration_s=Decimal("12.480")).explain()

    assert explanation.startswith("QC failed:")
    assert "30.000s" in explanation and "12.480s" in explanation


def test_a_probe_of_an_impossible_file_is_refused() -> None:
    """A prober that reported a negative duration did not probe anything."""
    with pytest.raises(ValueError, match="duration_s"):
        MediaProbe(duration_s=Decimal("-1"), width=1080, height=1920, size_bytes=10, has_audio=True)
