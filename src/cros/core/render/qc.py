"""Checking a rendered file against the plan that produced it (SPEC 24, SPEC 25).

**QC answers one question: is this the file we planned?** It does not answer "is
this a good clip". There is no way to compute that from a container's metadata,
and a number with a plausible name attached to that question would be the most
expensive kind of fabrication - one that looks like it replaces the human review
it cannot. The reviewer on Telegram is the answer to the second question; this
is the answer to the first.

Everything checked here is a fact about the file: how long it runs, how big the
frame is, how many bytes it takes, whether an audio track exists. Nothing here
watches the video.

**A failure is terminal, which is why the checks are narrow.** ``QC_FAILED`` is
an end state: no retry, replay or race walks a failed clip into ``PUBLISHED``,
and producing another one means rendering a *new* clip (SPEC 25). A check that
could fail for a reason unrelated to the render would therefore throw away work
on a guess, so a check is here only when failing it means the renderer did not
do what it was told.

**A check that cannot be made is skipped and says so.** An unknown is not a
pass. A file whose frame rate the prober could not read has not been shown to
have the right frame rate, and the report says exactly that rather than quietly
counting it as one more green line.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from cros.core.policies.render_loader import RenderPolicy
from cros.core.render.models import MediaProbe, RenderPlan


class CheckOutcome(StrEnum):
    PASSED = "PASSED"
    FAILED = "FAILED"
    #: The check could not be made. Never a pass: an unknown is an unknown.
    SKIPPED = "SKIPPED"


@dataclass(frozen=True, slots=True)
class QCCheck:
    """One thing that was checked, with both numbers kept.

    ``expected`` and ``observed`` are strings and both are always present, even
    on a pass. "duration_within_tolerance: FAILED" sends someone to the logs;
    "expected 30.000s, observed 12.480s" ends the investigation.
    """

    code: str
    label: str
    outcome: CheckOutcome
    expected: str
    observed: str
    detail: str

    @property
    def failed(self) -> bool:
        return self.outcome is CheckOutcome.FAILED

    def payload(self) -> dict[str, str]:
        return {
            "code": self.code,
            "label": self.label,
            "outcome": self.outcome.value,
            "expected": self.expected,
            "observed": self.observed,
            "detail": self.detail,
        }


@dataclass(frozen=True, slots=True)
class QCReport:
    """Everything one QC pass concluded about one file."""

    checks: tuple[QCCheck, ...]
    renderer_version: str
    policy_version: str
    checked_at: datetime

    @property
    def passed(self) -> bool:
        """True when nothing failed. Skipped checks do not fail a clip.

        They are recorded instead, and they travel with the clip to the human
        review that follows a pass - which is the point: the reviewer is told
        what was not verified rather than shown a report that implies it was.
        """
        return not any(check.failed for check in self.checks)

    @property
    def failures(self) -> tuple[QCCheck, ...]:
        return tuple(check for check in self.checks if check.failed)

    @property
    def skipped(self) -> tuple[QCCheck, ...]:
        return tuple(check for check in self.checks if check.outcome is CheckOutcome.SKIPPED)

    def payload(self) -> dict[str, Any]:
        """Shape written to ``clips.qc_report``."""
        return {
            "passed": self.passed,
            "renderer_version": self.renderer_version,
            "policy_version": self.policy_version,
            "checked_at": self.checked_at.isoformat(),
            "failed": [check.code for check in self.failures],
            "skipped": [check.code for check in self.skipped],
            "checks": [check.payload() for check in self.checks],
        }

    def explain(self) -> str:
        """The sentence written to the transition's reason."""
        if not self.passed:
            failures = "; ".join(
                f"{check.label} (expected {check.expected}, got {check.observed})"
                for check in self.failures
            )
            return f"QC failed: {failures}."
        head = f"QC passed {len(self.checks) - len(self.skipped)} of {len(self.checks)} checks"
        if not self.skipped:
            return f"{head}; the file is the one that was planned."
        not_checked = ", ".join(check.code for check in self.skipped)
        return f"{head}; not checked: {not_checked}."


def check_clip(
    *,
    plan: RenderPlan,
    probe: MediaProbe,
    policy: RenderPolicy,
    now: datetime,
) -> QCReport:
    """Compare a rendered file with the plan it was rendered from.

    Whether a clip should have audio is read off the plan rather than inferred
    here. A plan with no audio operation is not the same thing as a plan for a
    silent clip - a template may simply have left the levels alone - and only
    the planner saw the source. An audio check that guessed would fail clips
    whose audio was correctly untouched.
    """
    checks = (
        _duration(plan, probe, policy),
        _frame(plan, probe),
        _size(probe, policy),
        _audio(probe, policy, expect_audio=plan.expects_audio),
        _video_codec(probe, policy),
        _fps(plan, probe),
    )
    return QCReport(
        checks=checks,
        renderer_version=plan.renderer_version,
        policy_version=policy.version_tag,
        checked_at=now,
    )


# =============================================================================
# The checks
# =============================================================================


def _duration(plan: RenderPlan, probe: MediaProbe, policy: RenderPolicy) -> QCCheck:
    """Encoders land on keyframe boundaries; containers round timestamps.

    A quarter of a second either way is an encoder being an encoder. A second is
    the wrong span, which is the failure this check exists for: a clip cut from
    the wrong place is not visible in any other measurement here.
    """
    tolerance = policy.qc.duration_tolerance_s
    drift = abs(probe.duration_s - plan.duration_s)
    within = drift <= tolerance
    return QCCheck(
        code="duration_within_tolerance",
        label="The clip runs for the planned duration",
        outcome=CheckOutcome.PASSED if within else CheckOutcome.FAILED,
        expected=f"{plan.duration_s}s +/- {tolerance}s",
        observed=f"{probe.duration_s}s",
        detail=(
            f"Off by {drift}s."
            if within
            else f"Off by {drift}s, which is more than an encoder rounding to a keyframe."
        ),
    )


def _frame(plan: RenderPlan, probe: MediaProbe) -> QCCheck:
    """Exact, with no tolerance: the renderer was told the pixel size."""
    matches = (probe.width, probe.height) == (plan.width, plan.height)
    return QCCheck(
        code="frame_matches_plan",
        label="The frame is the planned size",
        outcome=CheckOutcome.PASSED if matches else CheckOutcome.FAILED,
        expected=f"{plan.width}x{plan.height}",
        observed=f"{probe.width}x{probe.height}",
        detail=(
            "Exact match."
            if matches
            else "A frame the renderer was given as a number should not come back different."
        ),
    )


def _size(probe: MediaProbe, policy: RenderPolicy) -> QCCheck:
    """Both ends matter, and for opposite reasons.

    Under the floor is an encode that produced almost nothing - a black clip, a
    truncated file - which no other check here would notice. Over the ceiling is
    a file no platform will accept.
    """
    low, high = policy.qc.min_output_bytes, policy.qc.max_output_bytes
    within = low <= probe.size_bytes <= high
    if probe.size_bytes < low:
        detail = "Too small to hold the clip that was planned; the encode produced almost nothing."
    elif probe.size_bytes > high:
        detail = "Larger than the policy ceiling, which is what a platform will refuse."
    else:
        detail = "Within the policy's bounds."
    return QCCheck(
        code="size_within_bounds",
        label="The file size is plausible",
        outcome=CheckOutcome.PASSED if within else CheckOutcome.FAILED,
        expected=f"{low}-{high} bytes",
        observed=f"{probe.size_bytes} bytes",
        detail=detail,
    )


def _audio(probe: MediaProbe, policy: RenderPolicy, *, expect_audio: bool) -> QCCheck:
    """That a track exists. Not that anything is in it.

    Silence is not detectable from a container and is not claimed to be. This
    catches the common and invisible failure - a filter chain that dropped the
    audio stream - and leaves "is it audible" to the person watching.
    """
    if not expect_audio:
        return QCCheck(
            code="audio_track_present",
            label="An audio track exists",
            outcome=CheckOutcome.SKIPPED,
            expected="not checked",
            observed="present" if probe.has_audio else "absent",
            detail="The source had no audio, so a silent clip is what was planned.",
        )
    if not policy.qc.require_audio:
        return QCCheck(
            code="audio_track_present",
            label="An audio track exists",
            outcome=CheckOutcome.SKIPPED,
            expected="not checked",
            observed="present" if probe.has_audio else "absent",
            detail="The render policy does not require an audio track.",
        )
    return QCCheck(
        code="audio_track_present",
        label="An audio track exists",
        outcome=CheckOutcome.PASSED if probe.has_audio else CheckOutcome.FAILED,
        expected="present",
        observed="present" if probe.has_audio else "absent",
        detail=(
            "A track exists; whether anything is audible in it is the reviewer's question."
            if probe.has_audio
            else "The filter chain dropped the audio stream. Nothing else here would notice."
        ),
    )


def _video_codec(probe: MediaProbe, policy: RenderPolicy) -> QCCheck:
    """What the policy says every clip is made with.

    A clip in another codec may play perfectly in review and not at all in the
    feed, which is the worst place to find out.
    """
    expected = policy.encode.video_codec
    if probe.video_codec is None:
        return QCCheck(
            code="video_codec_matches_policy",
            label="The video codec is the policy's",
            outcome=CheckOutcome.SKIPPED,
            expected=expected,
            observed="unknown",
            detail="The prober did not report a codec, so this was not verified.",
        )
    matches = probe.video_codec == expected
    return QCCheck(
        code="video_codec_matches_policy",
        label="The video codec is the policy's",
        outcome=CheckOutcome.PASSED if matches else CheckOutcome.FAILED,
        expected=expected,
        observed=probe.video_codec,
        detail=(
            "As configured."
            if matches
            else "A clip in another codec can play in review and not in the feed."
        ),
    )


def _fps(plan: RenderPlan, probe: MediaProbe) -> QCCheck:
    """Only when the plan asked for a specific rate.

    A plan that left the frame rate alone has no expectation to check, and
    inventing one - "it should be 30" - would fail clips of perfectly good 25fps
    footage.
    """
    if plan.fps is None:
        return QCCheck(
            code="fps_matches_plan",
            label="The frame rate is the planned one",
            outcome=CheckOutcome.SKIPPED,
            expected="the source's own rate",
            observed="unknown" if probe.fps is None else str(probe.fps),
            detail="The plan did not force a frame rate, so there is nothing to check it against.",
        )
    if probe.fps is None:
        return QCCheck(
            code="fps_matches_plan",
            label="The frame rate is the planned one",
            outcome=CheckOutcome.SKIPPED,
            expected=str(plan.fps),
            observed="unknown",
            detail="The prober did not report a frame rate, so this was not verified.",
        )
    # Frame rates are rationals - 30000/1001 is "30fps" - so a whole-frame
    # tolerance is the honest comparison rather than equality.
    drift = abs(probe.fps - Decimal(plan.fps))
    within = drift <= Decimal("1")
    return QCCheck(
        code="fps_matches_plan",
        label="The frame rate is the planned one",
        outcome=CheckOutcome.PASSED if within else CheckOutcome.FAILED,
        expected=f"{plan.fps} fps +/- 1",
        observed=f"{probe.fps} fps",
        detail=(
            "Within a frame of the planned rate."
            if within
            else "The renderer did not apply the frame rate it was given."
        ),
    )
