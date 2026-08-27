"""What a clip is going to be, decided before anything is encoded (SPEC 24).

M3 answers "which span is worth cutting". This answers "and what exactly do we
cut it into" - the frame, the fit, the captions, the trim - and it answers it as
*data*, before FFmpeg is invoked and independently of it.

**A plan is an instruction, not a description of a file.** Everything here is
decided from the moment, the template and the brief. Nothing is measured off a
rendered file, because nothing is rendered yet. What the renderer produced is
checked separately, against this plan, by QC - and the whole reason the plan is
a value rather than a filtergraph string is that a filtergraph cannot be
compared to anything afterwards.

**A template is data with a schema, not a config blob.** ``templates.spec`` is
JSONB, which means anything at all can be written into it. :class:`TemplateSpec`
is what makes it a template: a frozen, validated document that refuses fields it
does not know, so a typo is a refusal at the point of editing instead of a
silently missing watermark in a published clip.

**Times stay ``Decimal``.** The moment's cut points came out of M3 exact; they
reach the FFmpeg seek exact. A cut point that differs in the last bit between
the record and the render is a cut point nobody can reproduce.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from math import gcd
from typing import Annotated, Any, ClassVar, Final

from pydantic import BaseModel, ConfigDict, Field, model_validator

from cros.core.content.models import quantize_time
from cros.core.domain.enums import ContentType

#: Ratios of the output height, so a template renders the same at 1080x1920 and
#: at 720x1280. An absolute pixel size would be a different design at every
#: resolution and would go wrong silently on the smaller one.
RATIO_QUANT: Final[Decimal] = Decimal("0.001")


class FitMode(StrEnum):
    """How source frames are made to fit the output frame.

    There is deliberately no ``STRETCH``. Distorting a face to fill a frame is
    the kind of defect that survives review - because the reviewer is watching
    the words - and that every viewer notices in the feed.
    """

    #: Whole frame kept, bars added. Nothing of the source is lost.
    PAD = "PAD"
    #: Frame filled, edges lost. The usual choice for 16:9 into 9:16, and the
    #: reason ``safe_area_ratio`` exists in the policy.
    CROP = "CROP"
    #: **Both, and it is what the other two are each half of.** The source is
    #: scaled to *fill* the frame, blurred, and used as the background; the
    #: whole unclipped source is laid over it. Nothing is lost and no black bar
    #: appears.
    #:
    #: It exists because the first two were tried on real footage and both were
    #: wrong in opposite directions. ``CROP`` on a 16:9 screen recording
    #: discards about 68% of the width - the operator's word for it was
    #: "catastrophique" - and ``PAD`` keeps everything and leaves the picture a
    #: small strip in the middle of a phone screen, which was "petite et ne
    #: couvre pas toute la fenetre". This is what an editor reaches for instead,
    #: and it is why every short-form template ships it.
    BLUR = "BLUR"


class Position(StrEnum):
    TOP = "TOP"
    CENTER = "CENTER"
    BOTTOM = "BOTTOM"


class PlanImpact(StrEnum):
    """What a factor did to the plan.

    Three, where detection had two: planning can change what it produces, which
    detection never does. An ``ADJUSTMENT`` is the honest record of that - the
    clip that comes out is not the one that was asked for, and the difference is
    written down rather than absorbed.
    """

    #: Reported, changed nothing.
    DISCLOSURE = "DISCLOSURE"
    #: The plan differs from what was asked because a rule required it.
    ADJUSTMENT = "ADJUSTMENT"
    #: No plan. Nothing will be rendered and a human is told why.
    REFUSAL = "REFUSAL"


@dataclass(frozen=True, slots=True)
class PlanFactor:
    """One reason the plan came out the way it did."""

    code: str
    label: str
    impact: PlanImpact
    detail: str

    def payload(self) -> dict[str, str]:
        return {
            "code": self.code,
            "label": self.label,
            "impact": self.impact.value,
            "detail": self.detail,
        }


# =============================================================================
# The template
# =============================================================================


class CaptionSpec(BaseModel):
    """Burned-in captions. Off unless a template asks for them.

    Burned captions are a modification of the video, which is why TYPE D cannot
    have them and why the brief's modification policy is checked before they are
    planned.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    enabled: bool = False
    position: Position = Position.BOTTOM
    #: As a fraction of output height - see :data:`RATIO_QUANT`.
    font_size_ratio: Decimal = Decimal("0.045")
    max_chars_per_line: Annotated[int, Field(ge=8, le=80)] = 42
    max_lines: Annotated[int, Field(ge=1, le=4)] = 2
    #: Hex RGB. Rendered behind the text, because white-on-white is unreadable
    #: and a caption nobody can read is a modification with no benefit.
    box_colour: str = "#000000"
    text_colour: str = "#FFFFFF"


class OverlaySpec(BaseModel):
    """Fixed text burned into every clip from this template.

    A required disclosure or a handle. Distinct from captions: this text is the
    same for every clip, so it is the template's, not the transcript's.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    text: Annotated[str, Field(min_length=1, max_length=120)]
    position: Position = Position.TOP
    font_size_ratio: Decimal = Decimal("0.035")
    text_colour: str = "#FFFFFF"


class WatermarkSpec(BaseModel):
    """An image composited over the clip, read from object storage."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    storage_key: Annotated[str, Field(min_length=1, max_length=512)]
    position: Position = Position.TOP
    #: Fraction of output width the mark occupies.
    scale_ratio: Decimal = Decimal("0.180")
    opacity: Decimal = Decimal("0.850")


class TemplateSpec(BaseModel):
    """The validated contents of ``templates.spec``.

    ``extra="forbid"`` is load-bearing. A template is edited by hand, and the
    failure mode of a hand-edited config is a misspelled key that reads as
    "feature off" - here, a watermark a brief required and a clip did not carry.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    content_type: ContentType
    width: Annotated[int, Field(gt=0)]
    height: Annotated[int, Field(gt=0)]
    #: ``None`` keeps whatever the source runs at. Re-timing footage is a
    #: modification with no upside for a clip that is already the right length.
    fps: Annotated[int, Field(gt=0)] | None = None
    fit: FitMode = FitMode.CROP
    #: Hex RGB for the bars ``PAD`` adds.
    background: str = "#000000"
    #: How much larger than the frame the picture is drawn before being cropped
    #: back to it, for ``BLUR`` only. See :attr:`Reframe.zoom`. ``1`` shows the
    #: whole source and leaves two thirds of a vertical frame to the blur.
    fill_zoom: Decimal = Decimal("1")
    captions: CaptionSpec = CaptionSpec()
    overlays: tuple[OverlaySpec, ...] = ()
    watermark: WatermarkSpec | None = None
    #: Bring the clip to the policy's loudness target. Platforms normalise on
    #: ingest anyway; doing it here means the file that was reviewed is the file
    #: whose levels were checked.
    normalise_audio: bool = True
    #: A ceiling this template imposes on top of the brief's. ``None`` means the
    #: brief and the policy decide alone.
    max_duration_s: Annotated[int, Field(gt=0)] | None = None

    @model_validator(mode="after")
    def _even_dimensions(self) -> TemplateSpec:
        # H.264 with 4:2:0 chroma cannot encode odd dimensions. FFmpeg would
        # fail late, in a subprocess, with a message about a filter chain.
        if self.width % 2 or self.height % 2:
            raise ValueError(
                f"width and height must both be even for 4:2:0 encoding, got "
                f"{self.width}x{self.height}"
            )
        return self

    @model_validator(mode="after")
    def _zoom_belongs_to_a_fill(self) -> TemplateSpec:
        """Zoom is only meaningful behind a blurred fill.

        ``CROP`` already fills the frame and a zoom on top of it would discard
        more of the source for nothing visible; ``PAD`` exists to lose nothing,
        and a zoom that crops is that mode's opposite. Refused rather than
        ignored: a template that asks for something the renderer will not do
        should say so at the point it is written, not render differently from
        what it reads like.
        """
        if self.fill_zoom == 1:
            return self
        if self.fit is not FitMode.BLUR:
            raise ValueError(
                f"fill_zoom is only meaningful with fit=BLUR, and this template asks "
                f"for {self.fill_zoom} with fit={self.fit.value}"
            )
        if not (1 <= self.fill_zoom <= 4):
            raise ValueError(f"fill_zoom must be between 1 and 4, got {self.fill_zoom}")
        return self

    @model_validator(mode="after")
    def _no_modification_means_none(self) -> TemplateSpec:
        """TYPE D templates may not modify anything, including silently.

        The check lives here rather than in the planner because a template that
        claims to be TYPE D and burns captions is wrong on its own terms - there
        is no source material that would make it right.
        """
        if self.content_type is not ContentType.NO_MODIFICATION:
            return self
        modifications = self.modifications()
        if modifications:
            raise ValueError(
                f"a {ContentType.NO_MODIFICATION.value} template may not modify the "
                f"source, but this one would: {', '.join(modifications)}"
            )
        return self

    # --- Queries ------------------------------------------------------------

    def modifications(self) -> tuple[str, ...]:
        """Everything this template would change about the source, named.

        Geometry is not in the list: whether resizing to WxH is a change depends
        on what the source already is, which a template cannot know. The planner
        adds that one.
        """
        changes: list[str] = []
        if self.captions.enabled:
            changes.append("burned captions")
        if self.overlays:
            changes.append(f"{len(self.overlays)} text overlay(s)")
        if self.watermark is not None:
            changes.append("a watermark")
        if self.normalise_audio:
            changes.append("audio normalisation")
        if self.fps is not None:
            changes.append(f"a forced {self.fps} fps")
        if self.max_duration_s is not None:
            changes.append(f"a {self.max_duration_s}s ceiling")
        return tuple(changes)

    @property
    def aspect_ratio(self) -> str:
        """``"9:16"`` - the form a brief states its requirement in."""
        divisor = gcd(self.width, self.height)
        return f"{self.width // divisor}:{self.height // divisor}"


# =============================================================================
# The source
# =============================================================================


@dataclass(frozen=True, slots=True)
class SourceMedia:
    """What is known about the file a clip will be cut from.

    ``width``, ``height`` and ``has_audio`` are ``None`` when nothing has probed
    the container yet. Absent, not assumed: the planner discloses that it fitted
    a frame it had not seen rather than pretending the source was 1920x1080.
    """

    storage_key: str
    duration_s: Decimal
    media_type: str
    width: int | None = None
    height: int | None = None
    has_audio: bool | None = None
    #: True when the footage already has subtitles burned into its pixels.
    #:
    #: Nothing can read this off a container - burned text is picture, not a
    #: track - so it is a fact somebody records about the file, and it defaults
    #: to False because that is what most footage is. It matters because a
    #: template that burns captions over material that already carries them
    #: produces two sets of words on one frame, one of them a smaller,
    #: differently-worded copy of the other. The planner leaves its own captions
    #: off rather than adding the second set.
    carries_subtitles: bool = False

    def __post_init__(self) -> None:
        if self.duration_s <= 0:
            raise ValueError(f"duration_s must be positive, got {self.duration_s}")

    @property
    def geometry_known(self) -> bool:
        return self.width is not None and self.height is not None


@dataclass(frozen=True, slots=True)
class Span:
    """The piece of the source a clip is cut from.

    Not a :class:`~cros.core.content.models.Moment`: a moment carries a score,
    the signals behind it and the transcript segments it covers, and none of
    that changes what gets cut. Taking the narrower type means a plan can be
    made from a stored moment row - which does not keep segment indices - and
    that a hand-chosen span is as plannable as a detected one.
    """

    start_s: Decimal
    end_s: Decimal

    def __post_init__(self) -> None:
        if self.start_s < 0:
            raise ValueError(f"start_s must be >= 0, got {self.start_s}")
        if self.end_s <= self.start_s:
            raise ValueError(f"end_s ({self.end_s}) must be after start_s ({self.start_s})")

    @property
    def duration_s(self) -> Decimal:
        return self.end_s - self.start_s


@dataclass(frozen=True, slots=True)
class Cut:
    """One piece of one file, and the unit an assembled clip is built from.

    A :class:`Span` says *when*; a cut says *when, out of what*. The difference
    exists because an edited clip takes its pieces from more than one source,
    and a plan that named its file once could only ever describe a single
    continuous slice.

    That limitation was not academic. A campaign brief the operator was working
    from required "clean cuts, rearranged shots, and constant scene changes"
    and prohibited "simply re-uploading raw footage" - and a one-span plan
    produces exactly the thing prohibited, however carefully the span is
    chosen.
    """

    source_storage_key: str
    start_s: Decimal
    end_s: Decimal

    def __post_init__(self) -> None:
        if not self.source_storage_key:
            raise ValueError("a cut must name the file it comes from")
        if self.start_s < 0:
            raise ValueError(f"start_s must be >= 0, got {self.start_s}")
        if self.end_s <= self.start_s:
            raise ValueError(f"end_s ({self.end_s}) must be after start_s ({self.start_s})")

    @property
    def duration_s(self) -> Decimal:
        return quantize_time(self.end_s - self.start_s)

    def payload(self) -> dict[str, str]:
        return {
            "source_storage_key": self.source_storage_key,
            "start_s": str(self.start_s),
            "end_s": str(self.end_s),
        }

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> Cut:
        return cls(
            source_storage_key=str(payload["source_storage_key"]),
            start_s=Decimal(str(payload["start_s"])),
            end_s=Decimal(str(payload["end_s"])),
        )


@dataclass(frozen=True, slots=True)
class MediaProbe:
    """What was measured on a file that exists.

    Distinct from :class:`SourceMedia`, which is what is known *before*
    rendering and may be full of ``None``. Everything here except the codecs and
    the frame rate is required: a prober that could not read the duration or the
    frame size of a file it has just produced has not probed it.
    """

    duration_s: Decimal
    width: int
    height: int
    size_bytes: int
    has_audio: bool
    video_codec: str | None = None
    audio_codec: str | None = None
    fps: Decimal | None = None

    def __post_init__(self) -> None:
        if self.duration_s < 0:
            raise ValueError(f"duration_s must not be negative, got {self.duration_s}")
        if self.width <= 0 or self.height <= 0:
            raise ValueError(f"frame size must be positive, got {self.width}x{self.height}")
        if self.size_bytes < 0:
            raise ValueError(f"size_bytes must not be negative, got {self.size_bytes}")


@dataclass(frozen=True, slots=True)
class CaptionCue:
    """One line of burned-in caption, and when it is on screen.

    Cues travel with the render *request* rather than inside the plan. The plan
    says captions are burned in and with what geometry - a decision, and one
    worth keeping in an audit event. The words come from the stored transcript
    and would turn every event into a copy of it.
    """

    start_s: Decimal
    end_s: Decimal
    text: str

    def __post_init__(self) -> None:
        if self.end_s <= self.start_s:
            raise ValueError(f"end_s ({self.end_s}) must be after start_s ({self.start_s})")
        if not self.text.strip():
            raise ValueError("a caption cue with no text is not a cue")


# =============================================================================
# The operations
# =============================================================================


@dataclass(frozen=True, slots=True)
class Trim:
    """Cut ``[start_s, end_s)`` out of the source. Always the first operation."""

    start_s: Decimal
    end_s: Decimal
    kind: ClassVar[str] = "trim"

    def payload(self) -> dict[str, str]:
        return {"kind": self.kind, "start_s": str(self.start_s), "end_s": str(self.end_s)}


@dataclass(frozen=True, slots=True)
class Assemble:
    """Join several cuts, in order, into one clip. Replaces :class:`Trim`.

    Present only when there is real editing to do. A plan with one cut carries
    a ``Trim``, because "assembled from one piece" is a claim about the clip
    that is not true, and the audit reason a human reads should not make it.

    **The cuts keep their audio.** The alternative - a visual montage over a
    single continuous soundtrack - is what a human editor would reach for, and
    it needs a separate audio spine this renderer does not have. So the pacing
    here comes from how many pieces there are and how long each one runs, and
    the planner refuses pieces too short to survive being heard: a two-second
    chop out of the middle of a sentence is a scene change and a broken
    sentence, and the second one is what a viewer notices.
    """

    cuts: tuple[Cut, ...]
    kind: ClassVar[str] = "assemble"

    def __post_init__(self) -> None:
        if len(self.cuts) < 2:
            raise ValueError(
                f"an assembly joins at least two cuts, got {len(self.cuts)}; "
                "a single span is a Trim"
            )

    @property
    def duration_s(self) -> Decimal:
        return quantize_time(sum((cut.duration_s for cut in self.cuts), Decimal(0)))

    def payload(self) -> dict[str, Any]:
        return {"kind": self.kind, "cuts": [cut.payload() for cut in self.cuts]}


@dataclass(frozen=True, slots=True)
class Reframe:
    """Bring the frame to ``width x height`` by padding, cropping or filling."""

    width: int
    height: int
    fit: FitMode
    background: str
    #: How much larger than the frame's width the picture is drawn before it is
    #: cropped back to it. ``1`` is the whole source, edge to edge.
    #:
    #: It exists because "nothing is lost" and "the screen is used" are not the
    #: same property, and ``BLUR`` at zoom 1 delivers the first at the cost of
    #: the second: a 16:9 recording is 607 pixels of a 1920-tall frame, so
    #: **68% of a phone screen is the blurred copy** and the picture is a strip
    #: through the middle. Zooming trades width for height at a rate the
    #: geometry fixes - 1.8 fills 57% of the frame and keeps 56% of the source
    #: width - and the planner discloses what it cost.
    zoom: Decimal = Decimal("1")
    kind: ClassVar[str] = "reframe"

    def payload(self) -> dict[str, str]:
        return {
            "kind": self.kind,
            "width": str(self.width),
            "height": str(self.height),
            "fit": self.fit.value,
            "background": self.background,
            "zoom": str(self.zoom),
        }


@dataclass(frozen=True, slots=True)
class BurnCaptions:
    """Burn the transcript's words over the clip."""

    position: Position
    font_size_ratio: Decimal
    max_chars_per_line: int
    max_lines: int
    box_colour: str
    text_colour: str
    kind: ClassVar[str] = "burn_captions"

    def payload(self) -> dict[str, str]:
        return {
            "kind": self.kind,
            "position": self.position.value,
            "font_size_ratio": str(self.font_size_ratio),
            "max_chars_per_line": str(self.max_chars_per_line),
            "max_lines": str(self.max_lines),
            "box_colour": self.box_colour,
            "text_colour": self.text_colour,
        }


@dataclass(frozen=True, slots=True)
class DrawText:
    """Burn one fixed string over the clip."""

    text: str
    position: Position
    font_size_ratio: Decimal
    text_colour: str
    kind: ClassVar[str] = "draw_text"

    def payload(self) -> dict[str, str]:
        return {
            "kind": self.kind,
            "text": self.text,
            "position": self.position.value,
            "font_size_ratio": str(self.font_size_ratio),
            "text_colour": self.text_colour,
        }


@dataclass(frozen=True, slots=True)
class Overlay:
    """Composite an image from storage over the clip."""

    storage_key: str
    position: Position
    scale_ratio: Decimal
    opacity: Decimal
    kind: ClassVar[str] = "overlay"

    def payload(self) -> dict[str, str]:
        return {
            "kind": self.kind,
            "storage_key": self.storage_key,
            "position": self.position.value,
            "scale_ratio": str(self.scale_ratio),
            "opacity": str(self.opacity),
        }


@dataclass(frozen=True, slots=True)
class NormaliseAudio:
    """Bring the clip to the policy's loudness target."""

    target_lufs: Decimal
    kind: ClassVar[str] = "normalise_audio"

    def payload(self) -> dict[str, str]:
        return {"kind": self.kind, "target_lufs": str(self.target_lufs)}


#: Everything a plan may contain. The renderer must handle each one or refuse
#: the plan; a renderer that silently skipped an operation would produce a file
#: that passes QC on duration and is missing the disclosure the brief required.
RenderOp = Trim | Assemble | Reframe | BurnCaptions | DrawText | Overlay | NormaliseAudio


# =============================================================================
# The plan and the reasoning behind it
# =============================================================================


@dataclass(frozen=True, slots=True)
class RenderPlan:
    """Exactly what to produce. Executable by a renderer, checkable by QC."""

    #: Every piece this clip is made of, in the order they play. One entry is
    #: an ordinary trim; several are an edit. It is a field rather than a span
    #: plus an optional extra list because "the first cut is special" would be
    #: a lie about the thing being described - the pieces of an edited clip are
    #: peers, and the file the first one happens to come from is not the file
    #: the clip is "from".
    cuts: tuple[Cut, ...]
    content_type: ContentType
    width: int
    height: int
    fps: int | None
    ops: tuple[RenderOp, ...]
    template_name: str
    template_version: int
    #: The renderer this plan was written for, from the render policy. A plan is
    #: not portable across renderer versions: the operations mean what that
    #: renderer does with them.
    renderer_version: str
    #: Whether the finished clip should carry an audio track. Decided here
    #: because only the planner saw the source: a plan with no audio operation
    #: is not the same thing as a plan for a silent clip, and QC needs to tell
    #: those apart before failing a clip whose audio was correctly left alone.
    expects_audio: bool = True

    def __post_init__(self) -> None:
        if not self.cuts:
            raise ValueError("a plan with no cuts produces nothing")

    @property
    def assembled(self) -> bool:
        """Whether this clip is edited from several pieces rather than trimmed."""
        return len(self.cuts) > 1

    @property
    def sources(self) -> tuple[str, ...]:
        """Every distinct file this clip draws on, first use first.

        Order matters and set() would lose it: the renderer opens one input per
        source and the filter graph refers to them by index.
        """
        seen: list[str] = []
        for cut in self.cuts:
            if cut.source_storage_key not in seen:
                seen.append(cut.source_storage_key)
        return tuple(seen)

    @property
    def source_storage_key(self) -> str:
        """The first file. Meaningful for a trim, a convenience for an edit."""
        return self.cuts[0].source_storage_key

    @property
    def start_s(self) -> Decimal:
        """Where the first cut begins in its own source."""
        return self.cuts[0].start_s

    @property
    def end_s(self) -> Decimal:
        """Where the first cut ends in its own source.

        Deliberately *not* "where the clip ends": for an assembly there is no
        such instant in any one source, and inventing one would put a number in
        the audit trail that describes nothing. Use :attr:`duration_s`.
        """
        return self.cuts[0].end_s

    @property
    def duration_s(self) -> Decimal:
        """The finished clip's length: every cut, added up."""
        return quantize_time(sum((cut.duration_s for cut in self.cuts), Decimal(0)))

    @property
    def aspect_ratio(self) -> str:
        divisor = gcd(self.width, self.height)
        return f"{self.width // divisor}:{self.height // divisor}"

    def has(self, kind: str) -> bool:
        return any(op.kind == kind for op in self.ops)

    def payload(self) -> dict[str, Any]:
        return {
            "cuts": [cut.payload() for cut in self.cuts],
            # Kept beside ``cuts`` and derived from it. Redundant on purpose:
            # every stored plan written before assemblies existed carries these
            # three and no ``cuts``, and a payload that reads the same in both
            # directions is what lets one loader handle both.
            "source_storage_key": self.source_storage_key,
            "content_type": self.content_type.value,
            "start_s": str(self.start_s),
            "end_s": str(self.end_s),
            "duration_s": str(self.duration_s),
            "width": self.width,
            "height": self.height,
            "aspect_ratio": self.aspect_ratio,
            "fps": self.fps,
            "template_name": self.template_name,
            "template_version": self.template_version,
            "renderer_version": self.renderer_version,
            "expects_audio": self.expects_audio,
            "ops": [op.payload() for op in self.ops],
        }

    def describe(self) -> str:
        """One line naming what will be produced, for the audit reason."""
        operations = ", ".join(op.kind for op in self.ops)
        if self.assembled:
            return (
                f"{self.duration_s}s at {self.width}x{self.height} ({self.aspect_ratio}) "
                f"from {len(self.cuts)} cuts across {len(self.sources)} source(s): "
                f"{operations}"
            )
        return (
            f"{self.duration_s}s at {self.width}x{self.height} ({self.aspect_ratio}) "
            f"from {self.start_s}s: {operations}"
        )


def plan_from_payload(payload: dict[str, Any]) -> RenderPlan:
    """Rebuild a plan from what was stored on the clip.

    QC has to check a file against *the plan that was executed*, not against a
    plan re-derived from the same inputs: the policy file may have changed
    between the render and the check, and re-planning would then compare the
    file with a plan nothing ever ran. So the plan is stored, and this reads it
    back.

    Raises:
        ValueError: the payload is not a plan this version understands. Better
            than a partial plan, which would check a clip against fewer
            operations than it was made with.
    """
    try:
        ops = tuple(_op_from_payload(op) for op in payload["ops"])
        # A plan stored before assemblies existed has no ``cuts``. It described
        # one span of one file, which is exactly one cut, so it is read as one
        # rather than rejected: QC has to be able to check a clip rendered last
        # week against the plan that actually made it.
        raw_cuts = payload.get("cuts")
        cuts = (
            tuple(Cut.from_payload(entry) for entry in raw_cuts)
            if raw_cuts
            else (
                Cut(
                    source_storage_key=str(payload["source_storage_key"]),
                    start_s=Decimal(str(payload["start_s"])),
                    end_s=Decimal(str(payload["end_s"])),
                ),
            )
        )
        return RenderPlan(
            cuts=cuts,
            content_type=ContentType(payload["content_type"]),
            width=int(payload["width"]),
            height=int(payload["height"]),
            fps=None if payload.get("fps") is None else int(payload["fps"]),
            ops=ops,
            template_name=str(payload["template_name"]),
            template_version=int(payload["template_version"]),
            renderer_version=str(payload["renderer_version"]),
            expects_audio=bool(payload.get("expects_audio", True)),
        )
    except (KeyError, TypeError, InvalidOperation) as exc:
        raise ValueError(f"not a render plan this version understands: {exc}") from exc


def _op_from_payload(payload: dict[str, Any]) -> RenderOp:
    kind = payload.get("kind")
    if kind == Trim.kind:
        return Trim(start_s=Decimal(payload["start_s"]), end_s=Decimal(payload["end_s"]))
    if kind == Assemble.kind:
        return Assemble(cuts=tuple(Cut.from_payload(cut) for cut in payload["cuts"]))
    if kind == Reframe.kind:
        return Reframe(
            width=int(payload["width"]),
            height=int(payload["height"]),
            fit=FitMode(payload["fit"]),
            background=str(payload["background"]),
            # Absent on every plan written before zoom existed, and 1 is what
            # those plans did. Defaulting rather than failing keeps a clip cut
            # last week readable by the code that renders one today.
            zoom=Decimal(str(payload.get("zoom", "1"))),
        )
    if kind == BurnCaptions.kind:
        return BurnCaptions(
            position=Position(payload["position"]),
            font_size_ratio=Decimal(payload["font_size_ratio"]),
            max_chars_per_line=int(payload["max_chars_per_line"]),
            max_lines=int(payload["max_lines"]),
            box_colour=str(payload["box_colour"]),
            text_colour=str(payload["text_colour"]),
        )
    if kind == DrawText.kind:
        return DrawText(
            text=str(payload["text"]),
            position=Position(payload["position"]),
            font_size_ratio=Decimal(payload["font_size_ratio"]),
            text_colour=str(payload["text_colour"]),
        )
    if kind == Overlay.kind:
        return Overlay(
            storage_key=str(payload["storage_key"]),
            position=Position(payload["position"]),
            scale_ratio=Decimal(payload["scale_ratio"]),
            opacity=Decimal(payload["opacity"]),
        )
    if kind == NormaliseAudio.kind:
        return NormaliseAudio(target_lufs=Decimal(payload["target_lufs"]))
    raise ValueError(f"unknown render operation {kind!r}")


@dataclass(frozen=True, slots=True)
class PlanResult:
    """One planning run: the plan, or the refusal, and always the reasoning.

    Separate from :class:`RenderPlan` on purpose. The plan is what a renderer
    executes and what QC checks a file against; this is how it was arrived at,
    which is what a human reads when the answer was "no clip".
    """

    plan: RenderPlan | None
    factors: tuple[PlanFactor, ...]
    policy_version: str
    planned_at: datetime

    @property
    def refused(self) -> bool:
        return self.plan is None

    def factors_with(self, impact: PlanImpact) -> tuple[PlanFactor, ...]:
        return tuple(factor for factor in self.factors if factor.impact is impact)

    @property
    def refusals(self) -> tuple[PlanFactor, ...]:
        return self.factors_with(PlanImpact.REFUSAL)

    @property
    def adjustments(self) -> tuple[PlanFactor, ...]:
        return self.factors_with(PlanImpact.ADJUSTMENT)

    def payload(self) -> dict[str, Any]:
        return {
            "refused": self.refused,
            "policy_version": self.policy_version,
            "planned_at": self.planned_at.isoformat(),
            "plan": self.plan.payload() if self.plan else None,
            "factors": [factor.payload() for factor in self.factors],
        }

    def explain(self) -> str:
        """The sentence written to the transition's reason."""
        if self.plan is None:
            why = "; ".join(factor.label for factor in self.refusals) or "no plan was produced"
            return f"No clip planned: {why}."
        head = self.plan.describe()
        adjusted = self.adjustments
        if not adjusted:
            return head + "."
        return f"{head}; adjusted: {'; '.join(factor.label for factor in adjusted)}."
