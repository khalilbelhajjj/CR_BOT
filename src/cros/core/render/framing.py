"""Turning a measurement of the picture into a crop that moves (SPEC 24).

Pure, and separate from the thing that does the measuring for the reason every
policy decision in this codebase is separate from the provider that fed it: what
the pixels say is a fact about a file, and what the crop should therefore do is
a judgement that has to be arguable, testable and the same on every run.

**The judgement is almost entirely about not moving.** A crop that follows a
measurement frame by frame is worse than a crop that never moves at all - it is
the handheld footage nobody asked for, and on a phone it reads as a fault in the
video rather than as camera work. So three rules keep it still:

- **A dead zone.** The subject has to be more than ``dead_zone_ratio`` of the
  frame away from where the crop is before moving is even considered. Inside it,
  the crop is already showing them.
- **A settling time.** They have to *stay* there for ``settle_s``. Somebody
  leaning across to reach something is not a reason to reframe; somebody who has
  walked to the other side of the shot is.
- **An ease.** The move takes ``move_s``, linearly. A cut to a new framing is a
  jump; a slow slide is a camera operator.

**And it declines, often.** A scan whose frames mostly have no opinion produces
no path at all, and the crop stays exactly where every CROS crop has always been
- the middle. That is the correct answer for footage this measurement does not
suit, and it is the difference between a feature that helps some clips and one
that quietly ruins others.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from cros.core.content.models import quantize_time
from cros.core.ports.salience import SalienceSample
from cros.core.render.models import FitMode, FramePoint, SourceMedia, TemplateSpec


@dataclass(frozen=True, slots=True)
class FramingRules:
    """When a crop is allowed to move, and how fast."""

    #: How far, as a fraction of the frame's width, the picture has to be from
    #: the crop's centre before moving is considered at all.
    dead_zone_ratio: Decimal
    #: How long it has to stay outside the dead zone. Below this, a reframe is
    #: chasing a gesture.
    settle_s: Decimal
    #: How long the move takes. Linear, and slow enough to read as a camera
    #: rather than a cut.
    move_s: Decimal
    #: A sample holding less than this share of the frame's energy has no
    #: opinion and is ignored - see :attr:`SalienceSample.share`.
    min_share: Decimal
    #: The fraction of a span's samples that must have an opinion before any
    #: path is produced. Below it the footage is not something this measurement
    #: understands, and the crop stays centred.
    min_coverage: Decimal


#: What a crop has always done, and still does whenever the picture does not say
#: otherwise. Named rather than written as ``0.5`` in four places, because the
#: whole design turns on this being the fallback.
CENTRED: Decimal = Decimal("0.5")


def plan_path(
    samples: Sequence[SalienceSample],
    *,
    start_s: Decimal,
    end_s: Decimal,
    rules: FramingRules,
) -> tuple[FramePoint, ...]:
    """The crop's path across one cut, or nothing at all.

    ``samples`` are on the **source's** clock and the returned points are on the
    **cut's**, which begins at zero: the renderer sees a cut whose frames have
    already been rebased by the input seek, and an expression in source seconds
    would place every move minutes from where it belongs.

    Returns ``()`` when the crop should not move, which is a real and common
    answer:

    * fewer than two samples have an opinion at all;
    * fewer than ``min_coverage`` of them do;
    * or they all agree with each other, so the crop is already right.

    The caller renders a centred crop in each of those cases, exactly as it did
    before this module existed.
    """
    span = end_s - start_s
    if span <= 0:
        return ()

    opinionated = [
        sample
        for sample in samples
        if sample.share >= rules.min_share and start_s <= sample.at_s <= end_s
    ]
    inside = [sample for sample in samples if start_s <= sample.at_s <= end_s]
    if len(opinionated) < 2 or not inside:
        return ()
    if Decimal(len(opinionated)) / Decimal(len(inside)) < rules.min_coverage:
        return ()

    ordered = sorted(opinionated, key=lambda sample: sample.at_s)
    # The opening framing is the median of the first settling window rather than
    # the first sample: one frame decides where the clip *starts*, and one frame
    # is exactly what a stray measurement is.
    opening = _median(
        [
            sample.centre_x
            for sample in ordered
            if sample.at_s <= ordered[0].at_s + rules.settle_s
        ]
        or [ordered[0].centre_x]
    )

    points: list[FramePoint] = [FramePoint(at_s=Decimal("0"), centre_x=opening)]
    held = opening
    drifting_since: Decimal | None = None
    drifting: list[Decimal] = []

    for sample in ordered:
        if abs(sample.centre_x - held) <= rules.dead_zone_ratio:
            # Back inside. Whatever run was building is not a move - it was a
            # gesture, and the whole point of the settling time is that those
            # do not reframe anything.
            drifting_since, drifting = None, []
            continue

        if drifting_since is None:
            drifting_since, drifting = sample.at_s, [sample.centre_x]
            continue
        drifting.append(sample.centre_x)

        if sample.at_s - drifting_since < rules.settle_s:
            continue

        target = _median(drifting)
        # The move begins when the drift began, not when it was confirmed:
        # confirming takes ``settle_s``, and starting the slide then would put
        # the crop behind the subject by exactly that long.
        begins = max(Decimal("0"), quantize_time(drifting_since - start_s))
        ends = min(quantize_time(end_s - start_s), quantize_time(begins + rules.move_s))
        if ends <= points[-1].at_s:
            # The previous move has not finished. Rather than stack two eases -
            # which is where a follow starts to swim - the earlier one is left
            # to complete and this drift is reconsidered from its end.
            drifting_since, drifting = None, []
            continue
        points.append(FramePoint(at_s=begins, centre_x=held))
        points.append(FramePoint(at_s=ends, centre_x=target))
        held = target
        drifting_since, drifting = None, []

    if len(points) == 1:
        # One point is a static crop, and a static crop off the centre is still
        # worth having: it is the whole win on a speaker who never moves but
        # stands to one side.
        return () if points[0].centre_x == CENTRED else tuple(points)
    return tuple(points)


def _median(values: list[Decimal]) -> Decimal:
    """The middle value, and the lower of the two when there is no middle.

    A median rather than a mean throughout, and it is not a stylistic
    preference: one frame in which the measurement lands on a passing car pulls
    a mean across the whole shot and does not move a median at all.
    """
    ordered = sorted(values)
    return ordered[len(ordered) // 2] if len(ordered) % 2 else ordered[len(ordered) // 2 - 1]


# =============================================================================
# Whether there is a crop to place at all
# =============================================================================


def crop_window_ratio(template: TemplateSpec, source: SourceMedia) -> Decimal | None:
    """The share of the source's width a crop will keep, or ``None`` for none.

    Two things at once, and the second is the reason it returns an option type:
    the measurement in :mod:`cros.core.ports.salience` needs to know how wide a
    window to look for - the busiest third of a frame is not the busiest half -
    and the caller needs to know whether to spend a decode at all. A template
    that crops nothing horizontally has nothing to place, so it is not scanned.

    ``PAD`` never crops. ``CROP`` crops only when the source is wider, in
    proportion, than the output - a portrait source into a portrait frame loses
    height, not width. ``BLUR`` crops exactly what ``fill_zoom`` draws beyond
    the frame, which is the case that matters most in practice: a fill at 1.8
    throws away 44% of the width and has always thrown away the same 44%.
    """
    if template.fit is FitMode.PAD:
        return None
    if template.fit is FitMode.BLUR:
        return Decimal("1") / template.fill_zoom if template.fill_zoom > 1 else None
    if not source.geometry_known or not source.width or not source.height:
        # Unmeasured geometry is not a reason to guess. A scan against the wrong
        # window ratio finds the busiest region of a size the crop will not have.
        return None
    source_ratio = Decimal(source.width) / Decimal(source.height)
    output_ratio = Decimal(template.width) / Decimal(template.height)
    if source_ratio <= output_ratio:
        return None
    return output_ratio / source_ratio
