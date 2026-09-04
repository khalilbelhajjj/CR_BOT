"""Deciding what a clip will be, before anything is encoded (SPEC 24).

Pure, like ``cros.core.content`` beside it: the planner turns a moment, a
template and a brief into an executable :class:`RenderPlan` or into a refusal
with reasons, and QC checks a finished file against the plan that produced it.
Neither one opens a file or shells out to anything.
"""

from cros.core.render.captions import MIN_CUE_S, retime
from cros.core.render.models import (
    Assemble,
    AssemblyPiece,
    BurnCaptions,
    BurnHookCard,
    CaptionCue,
    CaptionSpec,
    CaptionStyle,
    CueWord,
    Cut,
    DrawText,
    FitMode,
    FramePoint,
    HookCardSpec,
    MediaProbe,
    NormaliseAudio,
    Overlay,
    OverlaySpec,
    PlanFactor,
    PlanImpact,
    PlanResult,
    Position,
    Reframe,
    RenderOp,
    RenderPlan,
    SourceMedia,
    Span,
    TemplateSpec,
    Trim,
    WatermarkSpec,
    plan_from_payload,
)
from cros.core.render.planner import plan_assembly, plan_clip
from cros.core.render.qc import CheckOutcome, QCCheck, QCReport, check_clip

__all__ = [
    "MIN_CUE_S",
    "Assemble",
    "AssemblyPiece",
    "BurnCaptions",
    "BurnHookCard",
    "CaptionCue",
    "CaptionSpec",
    "CaptionStyle",
    "CheckOutcome",
    "CueWord",
    "Cut",
    "DrawText",
    "FitMode",
    "FramePoint",
    "HookCardSpec",
    "MediaProbe",
    "NormaliseAudio",
    "Overlay",
    "OverlaySpec",
    "PlanFactor",
    "PlanImpact",
    "PlanResult",
    "Position",
    "QCCheck",
    "QCReport",
    "Reframe",
    "RenderOp",
    "RenderPlan",
    "SourceMedia",
    "Span",
    "TemplateSpec",
    "Trim",
    "WatermarkSpec",
    "check_clip",
    "plan_assembly",
    "plan_clip",
    "plan_from_payload",
    "retime",
]
