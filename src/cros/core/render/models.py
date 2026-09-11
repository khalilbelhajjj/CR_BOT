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
from itertools import pairwise
from math import gcd
from typing import Annotated, Any, ClassVar, Final

from pydantic import BaseModel, ConfigDict, Field, model_validator

from cros.core.content.models import quantize_time
from cros.core.domain.enums import ContentType
from cros.core.render.layout import TileBand

#: Ratios of the output height, so a template renders the same at 1080x1920 and
#: at 720x1280. An absolute pixel size would be a different design at every
#: resolution and would go wrong silently on the smaller one.
RATIO_QUANT: Final[Decimal] = Decimal("0.001")

#: ``#RRGGBB``, and nothing else. Constrained rather than left a free string for
#: a reason that only became visible once a *second* colour started reaching
#: libass: every one of these ends up inside an ASS override block, spliced in
#: by byte-reversed slices of itself, and a template is a hand-edited JSONB
#: document. Six hex digits cannot close that block; ``}{s99`` can, and would
#: be a template restyling a caption it was never given permission to touch.
#: The template is refused at the point it is written instead.
HexColour = Annotated[str, Field(pattern=r"^#[0-9A-Fa-f]{6}$")]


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
    #: **Two people side by side, made into one above the other.**
    #:
    #: The other three all answer "which part of this picture survives", and on
    #: a recording of a video call every answer to that is bad: the frame is a
    #: b-roll strip, two participants, and a sponsor banner, so a 9:16 crop
    #: keeps 29% of the width and lands on a pot plant. ``BLUR`` keeps all of it
    #: and fills a fifth of the screen. Neither is what a human editor does with
    #: an interview, and what they do instead is not a crop at all: they stack
    #: the two speakers, each at full width, and the frame is *full of faces*.
    #:
    #: Needs a :class:`~cros.core.render.layout.TileBand`, which is measured off
    #: the span rather than stated by the template - the same recording cuts to
    #: a full-frame article several times a minute, and stacking the halves of
    #: an article gives two unreadable columns. Without one the planner falls
    #: back to a blurred fill and says so.
    STACK = "STACK"


class Position(StrEnum):
    TOP = "TOP"
    CENTER = "CENTER"
    BOTTOM = "BOTTOM"


class CaptionStyle(StrEnum):
    """How burned captions move, which is the only thing that separates two of
    them that carry identical words.

    Not decoration, and the reason is what a viewer is doing when they meet the
    clip. A short is watched with the sound off, in a feed, by somebody who has
    not decided to watch it: the words are the audio track, and a screenful of
    them arriving at once is a paragraph to read rather than a voice to follow.
    Every short-form editor worth comparing against therefore lights the word
    being spoken, and the reason it works is that it makes the caption *move* at
    the speed of the speech - which is the only cue on a silent frame that
    somebody is still talking.

    Both styles are kept because :attr:`WORD` is not always available. It needs
    word timings, and a transcript decoded before those existed - or by a build
    that ignored the flag - has none. The renderer falls back per cue rather
    than refusing, and says how often it did.
    """

    #: The whole line at once, on screen for as long as it is being said.
    STATIC = "STATIC"
    #: The line, with the word currently being spoken picked out in the
    #: highlight colour. Timed from the transcript's own word boundaries, never
    #: from a duration divided by a word count.
    WORD = "WORD"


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
    box_colour: HexColour = "#000000"
    text_colour: HexColour = "#FFFFFF"
    #: See :class:`CaptionStyle`. Defaults to the moving one: a template written
    #: without thinking about it should get the caption that is watched, and the
    #: still one is what a template asks for on purpose - for footage where the
    #: words are a transcript of record rather than a hook.
    style: CaptionStyle = CaptionStyle.WORD
    #: What the word being spoken is drawn in, for :attr:`CaptionStyle.WORD`.
    #: Ignored by the still style, and left on the spec anyway rather than
    #: pushed into a sub-model: a template that switches style keeps its colour.
    highlight_colour: HexColour = "#FFE24D"


class OverlaySpec(BaseModel):
    """Fixed text burned into every clip from this template.

    A required disclosure or a handle. Distinct from captions: this text is the
    same for every clip, so it is the template's, not the transcript's.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    text: Annotated[str, Field(min_length=1, max_length=120)]
    position: Position = Position.TOP
    font_size_ratio: Decimal = Decimal("0.035")
    text_colour: HexColour = "#FFFFFF"


class HookCardSpec(BaseModel):
    """The card burned over the opening seconds. Off unless a template asks.

    Distinct from both of the text specs above, and not a special case of
    either. An :class:`OverlaySpec` is the same words on every clip from this
    template and stays up for all of it; a :class:`CaptionSpec` is the
    transcript, following the speech. This is one sentence, different on every
    clip, on screen only while the viewer is deciding whether to keep watching -
    and it is the only burned text on the frame that is *about* the clip rather
    than in it.

    **The words are not here.** A template cannot carry them: a fixed hook is
    the same promise on every clip, which is the one thing a hook may not be.
    They arrive with the clip, from whoever chose the cuts, and this spec says
    only how they are set.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    #: Away from both edges by default. The bands the platforms cover are top
    #: and bottom, the overlay usually holds one of them and the captions the
    #: other, and a hook has to be read before either.
    position: Position = Position.CENTER
    #: As a fraction of output height, and larger than a caption's: this is the
    #: line that has to be legible in a feed at a glance.
    font_size_ratio: Decimal = Decimal("0.075")
    box_colour: HexColour = "#000000"
    text_colour: HexColour = "#FFFFFF"

    #: **There is deliberately no line cap here, and a caption has one.** A
    #: caption that overruns its lines is continued on the next screenful,
    #: sharing the cue's time - which is right for speech, because the words
    #: keep coming either way. A hook delivered in two halves is not a hook: the
    #: viewer decides during the first half and never sees the second. So the
    #: card is one screen by construction, the renderer lets libass wrap it to
    #: the frame, and the only thing bounding its length is how much of it can
    #: be read in the seconds it is up."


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
    background: HexColour = "#000000"
    #: How much larger than the frame the picture is drawn before being cropped
    #: back to it, for ``BLUR`` only. See :attr:`Reframe.zoom`. ``1`` shows the
    #: whole source and leaves two thirds of a vertical frame to the blur.
    fill_zoom: Decimal = Decimal("1")
    captions: CaptionSpec = CaptionSpec()
    overlays: tuple[OverlaySpec, ...] = ()
    #: ``None`` is a template that burns no opening card. Present is a template
    #: that burns one *when the clip brings the words for it* - see
    #: :class:`HookCardSpec`, which deliberately does not carry them.
    hook_card: HookCardSpec | None = None
    watermark: WatermarkSpec | None = None
    #: Bring the clip to the policy's loudness target. Platforms normalise on
    #: ingest anyway; doing it here means the file that was reviewed is the file
    #: whose levels were checked.
    normalise_audio: bool = True
    #: A ceiling this template imposes on top of the brief's. ``None`` means the
    #: brief and the policy decide alone.
    max_duration_s: Annotated[int, Field(gt=0)] | None = None
    #: **Whether the crop is placed where the picture is, instead of always in
    #: the middle.**
    #:
    #: **Off by default, and it shipped on.** The argument for on was that the
    #: measurement declines when it has no clear opinion, so the worst case was
    #: the centred crop CROS always produced. Rendering a real clip showed the
    #: hole in that: on the operator's own footage - a produced interview, with
    #: screen-shared articles, b-roll and cutaways - the measurement had a clear
    #: opinion on almost every frame and it was the wrong one. It found the
    #: newspaper headline, the pot plant, the moving arm. The crop landed on a
    #: blank wall while the centred crop of the same instant held a face.
    #:
    #: The measurement was not broken; it answered the question it is asked -
    #: where the picture is busiest - and that question is only a proxy for
    #: "where the speaker is" on footage that is one person talking. So the
    #: failure is silent by construction: the clip renders, QC passes, and the
    #: subject is out of frame. A feature that quietly degrades some footage has
    #: to be asked for.
    #:
    #: Turn it on for a plain talking head, where it is a real improvement, and
    #: leave it off for anything cut, shared or composited. See
    #: :mod:`cros.infrastructure.video.salience_scanner` for what is actually
    #: being measured, and the port it would take to measure faces instead.
    #:
    #: It costs one extra decode pass per cut, at two frames a second and 64
    #: pixels wide.
    follow_picture: bool = False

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
    def _a_stack_halves_cleanly(self) -> TemplateSpec:
        """A stacked frame is two tiles, so its height has to halve into even
        numbers - 4:2:0 cannot encode an odd dimension, and the failure would be
        a filter error in a subprocess rather than a refusal here."""
        if self.fit is FitMode.STACK and self.height % 4:
            raise ValueError(
                f"a stacked template's height must divide by 4 so each tile is even, "
                f"got {self.height}"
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
        # **A stack may state one, and it is not a loophole.** A stacked
        # template falls back to a blurred fill on every cut that turns out not
        # to be a two-shot - one recording cuts between a video call and a
        # full-frame graphic - so the zoom is the setting that fallback uses. A
        # template forced to choose between stacking and a sane fallback would
        # have to be two templates for one recording.
        if self.fit is FitMode.STACK:
            if not (1 <= self.fill_zoom <= 4):
                raise ValueError(f"fill_zoom must be between 1 and 4, got {self.fill_zoom}")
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
    def _the_card_has_the_band_to_itself(self) -> TemplateSpec:
        """Nothing else burned by this template may share the card's position.

        Two pieces of burned text aligned to the same edge are drawn on top of
        each other: libass and ``drawtext`` each place their own without
        knowing about the other, and the frame that comes out has a hook
        underneath a discount code, or a caption underneath a hook. It is the
        defect this codebase has now met twice - text present in the file and
        unreadable to the viewer - and unlike the other two it is decidable
        here, from the template alone, before anything is rendered.

        Refused rather than moved. Where the card goes instead is an editorial
        choice about this template, and the planner making it silently is how a
        template ends up meaning something other than what it reads like.
        """
        if self.hook_card is None:
            return self
        clashes: list[str] = []
        # A stacked template's captions are drawn on the seam whatever this spec
        # says, because the bottom of a stacked frame is a face - see the
        # planner. So the position they will *end up* at is what the card has to
        # avoid, not the one written here.
        caption_position = Position.CENTER if self.fit is FitMode.STACK else self.captions.position
        if self.captions.enabled and caption_position is self.hook_card.position:
            clashes.append(
                "the captions"
                if self.fit is not FitMode.STACK
                else "the captions, which a stacked template draws on the seam"
            )
        if any(overlay.position is self.hook_card.position for overlay in self.overlays):
            clashes.append("a text overlay")
        if clashes:
            raise ValueError(
                f"the hook card is at {self.hook_card.position.value} and so is "
                f"{' and '.join(clashes)}; burned text does not stack, it overlaps"
            )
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
        if self.hook_card is not None:
            changes.append("an opening hook card")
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
class FramePoint:
    """Where a crop is centred at one instant, on the **cut's** clock.

    A keyframe rather than a hold, because two points with the same
    ``centre_x`` express a hold exactly, and one representation is easier to
    reason about than two. Everything between two points is linear.

    In the plan rather than beside it, unlike caption cues. The distinction the
    plan draws is between a decision and a copy of stored data: cues are the
    transcript again and would turn every audit event into a duplicate of it,
    where this is four numbers saying that the crop moved and where to. "Why is
    the speaker off-centre in this clip" is a question somebody will ask, and
    the plan is where it has to be answerable.
    """

    at_s: Decimal
    centre_x: Decimal

    def __post_init__(self) -> None:
        if self.at_s < 0:
            raise ValueError(f"a frame point is on the cut's clock, got {self.at_s}")
        if not 0 <= self.centre_x <= 1:
            raise ValueError(f"centre_x is a fraction of the width, got {self.centre_x}")

    def payload(self) -> dict[str, str]:
        return {"at_s": str(self.at_s), "centre_x": str(self.centre_x)}

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> FramePoint:
        return cls(at_s=Decimal(str(payload["at_s"])), centre_x=Decimal(str(payload["centre_x"])))


@dataclass(frozen=True, slots=True)
class ZoomPoint:
    """How tight the frame is at one instant, on the **cut's** clock.

    The same shape as :class:`FramePoint` and for the same reasons: a keyframe
    rather than a span, because two points at one scale express a hold exactly;
    everything between two points is linear; and it lives in the plan because
    "why does this clip push in at seven seconds" is a question somebody will
    ask months later.

    Beside the crop path rather than folded into it, because they answer
    different questions - *where* the frame is and *how much of it* there is -
    and a clip routinely does one without the other. Which policy decides each
    is different too: see :mod:`cros.core.render.framing` and
    :mod:`cros.core.render.dynamics`.
    """

    at_s: Decimal
    #: 1 is the frame as it would otherwise be. Never below: a punch-in shows
    #: less, and showing *more* is a different operation with a different name.
    scale: Decimal

    def __post_init__(self) -> None:
        if self.at_s < 0:
            raise ValueError(f"a zoom point is on the cut's clock, got {self.at_s}")
        if self.scale < 1:
            raise ValueError(f"a zoom scale never shows less than the frame, got {self.scale}")

    def payload(self) -> dict[str, str]:
        return {"at_s": str(self.at_s), "scale": str(self.scale)}

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> ZoomPoint:
        return cls(at_s=Decimal(str(payload["at_s"])), scale=Decimal(str(payload["scale"])))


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
    #: Where the crop is centred, over this cut's own timeline. Empty is the
    #: answer everywhere the picture did not say otherwise, and it means the
    #: centred crop every clip has always had.
    #:
    #: **On the cut and not on the reframe**, which is the only place it can be:
    #: an edit's pieces come from different files with the subject in different
    #: places, and one path across all of them would be a path for none of them.
    crop_path: tuple[FramePoint, ...] = ()
    #: How tight the frame is over this cut's own timeline. Empty is a frame
    #: that never pushes in, which is what every clip did before this existed
    #: and what most cuts still get - see :mod:`cros.core.render.dynamics`,
    #: which declines unless the audio rises on a phrase boundary.
    zoom_path: tuple[ZoomPoint, ...] = ()
    #: The two tiles in *this* cut, when it is a two-shot. Per cut and not per
    #: plan for the reason the crop path is: one recording cuts between a video
    #: call and a full-frame graphic several times a minute, and a band measured
    #: on the first piece is a band into the wrong part of the fourth.
    tiles: TileBand | None = None

    def __post_init__(self) -> None:
        if not self.source_storage_key:
            raise ValueError("a cut must name the file it comes from")
        if self.start_s < 0:
            raise ValueError(f"start_s must be >= 0, got {self.start_s}")
        if self.end_s <= self.start_s:
            raise ValueError(f"end_s ({self.end_s}) must be after start_s ({self.start_s})")
        for earlier, later in pairwise(self.crop_path):
            if later.at_s < earlier.at_s:
                raise ValueError(f"a crop path runs forwards; {later.at_s} follows {earlier.at_s}")
        for before, after in pairwise(self.zoom_path):
            if after.at_s < before.at_s:
                raise ValueError(f"a zoom path runs forwards; {after.at_s} follows {before.at_s}")

    @property
    def duration_s(self) -> Decimal:
        return quantize_time(self.end_s - self.start_s)

    def payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "source_storage_key": self.source_storage_key,
            "start_s": str(self.start_s),
            "end_s": str(self.end_s),
        }
        # Written only when there is one, so an old plan and a plan whose crop
        # did not move read back identically - which they should, because they
        # describe the same crop.
        if self.crop_path:
            payload["crop_path"] = [point.payload() for point in self.crop_path]
        if self.zoom_path:
            payload["zoom_path"] = [point.payload() for point in self.zoom_path]
        if self.tiles:
            payload["tiles"] = self.tiles.payload()
        return payload

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> Cut:
        raw = payload.get("crop_path") or ()
        # Absent on every plan written before the zoom path existed, and an
        # empty path is exactly what those plans meant: a frame that holds.
        zooms = payload.get("zoom_path") or ()
        return cls(
            source_storage_key=str(payload["source_storage_key"]),
            start_s=Decimal(str(payload["start_s"])),
            end_s=Decimal(str(payload["end_s"])),
            crop_path=tuple(FramePoint.from_payload(point) for point in raw),
            zoom_path=tuple(ZoomPoint.from_payload(point) for point in zooms),
            tiles=TileBand.from_payload(payload["tiles"]) if payload.get("tiles") else None,
        )


@dataclass(frozen=True, slots=True)
class AssemblyPiece:
    """One editorial cut, which reaches the renderer as one span or several.

    **Why a piece is not simply a span.** The editor chooses a passage - a
    claim, a demonstration, a number - and that passage is one piece of the
    clip whatever happens to it afterwards. What happens afterwards is that the
    silences inside it are taken out (:func:`cros.core.content.pacing.cut_pauses`),
    which leaves the same passage as two or three spans with a beat between
    them rather than a second and a half of nothing.

    Collapsing that back into "several pieces" would be wrong in a way that
    costs clips. The policy's floor for a piece exists so a cut does not land
    inside a spoken word - and it is checked against the piece, because a
    continuation resumed after a removed pause lands in *silence* by
    construction. A 1.2s continuation of a 7s piece is not a 1.2s piece, and
    refusing it would be the floor firing on precisely the case it was written
    to allow.

    So the floor is applied to :attr:`duration_s`, the whole passage, and the
    spans are what gets rendered.
    """

    source: SourceMedia
    #: In playing order, and all from :attr:`source`. One span is the ordinary
    #: case: a piece with no pause in it worth removing.
    spans: tuple[Span, ...]
    #: One crop path per span, or none at all. Parallel to :attr:`spans` rather
    #: than carried inside them, because a :class:`Span` is a time range used by
    #: the detector, the brief and the moment store, and putting a rendering
    #: decision inside one would put it in all of them. The alignment is an
    #: invariant rather than a convention: a mismatch is refused below, at
    #: construction, where it is a typo instead of a clip cropped to the wrong
    #: part of the wrong piece.
    crop_paths: tuple[tuple[FramePoint, ...], ...] = ()
    #: One zoom path per span, or none. Same alignment invariant as
    #: :attr:`crop_paths` and the same reason: a span is a cut, and a punch-in
    #: planned against the audio of one span is a punch into the middle of a
    #: sentence in another.
    zoom_paths: tuple[tuple[ZoomPoint, ...], ...] = ()
    #: One tile band per span, or none. Same alignment invariant as
    #: :attr:`crop_paths`, and the same reason: a span is a cut.
    tile_bands: tuple[TileBand | None, ...] = ()

    def __post_init__(self) -> None:
        if not self.spans:
            raise ValueError("an assembly piece with no spans is not a piece")
        if self.tile_bands and len(self.tile_bands) != len(self.spans):
            raise ValueError(f"{len(self.tile_bands)} tile band(s) for {len(self.spans)} span(s)")
        if self.zoom_paths and len(self.zoom_paths) != len(self.spans):
            raise ValueError(
                f"{len(self.zoom_paths)} zoom path(s) for {len(self.spans)} span(s); "
                "each span is a cut and each cut has its own timeline"
            )
        if self.crop_paths and len(self.crop_paths) != len(self.spans):
            raise ValueError(
                f"{len(self.crop_paths)} crop path(s) for {len(self.spans)} span(s); "
                "each span is a cut and each cut has its own timeline"
            )

    def path_for(self, index: int) -> tuple[FramePoint, ...]:
        """The path for one span, and nothing when the crop does not move."""
        return self.crop_paths[index] if self.crop_paths else ()

    def zoom_for(self, index: int) -> tuple[ZoomPoint, ...]:
        """The zoom for one span, and nothing when the frame does not move."""
        return self.zoom_paths[index] if self.zoom_paths else ()

    def tiles_for(self, index: int) -> TileBand | None:
        """The tile band for one span, and ``None`` when it is not a two-shot."""
        return self.tile_bands[index] if self.tile_bands else None

    @property
    def duration_s(self) -> Decimal:
        return quantize_time(sum((span.duration_s for span in self.spans), Decimal(0)))

    @property
    def split(self) -> bool:
        """Whether a pause was taken out of the middle of this piece."""
        return len(self.spans) > 1

    @classmethod
    def whole(
        cls, source: SourceMedia, span: Span, crop_path: tuple[FramePoint, ...] = ()
    ) -> AssemblyPiece:
        """A piece nothing was removed from - the shape every caller had before
        pauses could be cut, and still the common one."""
        return cls(source=source, spans=(span,), crop_paths=(crop_path,) if crop_path else ())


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
class CueWord:
    """One word of a cue, on the same clock the cue is on.

    A copy of the transcript's word rather than the word itself, and the copy is
    what makes it worth having: transcript times are ``float`` seconds against
    the *source*, and everything in this layer is ``Decimal`` against the
    *clip*. Converting once at the boundary is what stops a caption file, a plan
    payload and an audit event from being three different roundings of the same
    instant.
    """

    start_s: Decimal
    end_s: Decimal
    text: str

    def __post_init__(self) -> None:
        if self.end_s < self.start_s:
            raise ValueError(f"end_s ({self.end_s}) must not be before start_s ({self.start_s})")
        if not self.text.strip():
            raise ValueError("a cue word with no text is not a word")


@dataclass(frozen=True, slots=True)
class CaptionCue:
    """One line of burned-in caption, and when it is on screen.

    Cues travel with the render *request* rather than inside the plan. The plan
    says captions are burned in and with what geometry - a decision, and one
    worth keeping in an audit event. The words come from the stored transcript
    and would turn every event into a copy of it.

    ``words`` is the same speech broken finer, and it is **empty rather than
    derived** when the transcript carried no word timings. Nothing here splits
    the text on spaces and shares the cue's duration between the pieces: that
    produces a highlight that drifts a word behind by the middle of a sentence,
    which looks like a bug in a way an unmoving caption does not. No timings
    means the still style, and the renderer says so.
    """

    start_s: Decimal
    end_s: Decimal
    text: str
    words: tuple[CueWord, ...] = ()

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
    #: Where the two tiles are, for :attr:`FitMode.STACK`. ``None`` everywhere
    #: else, and ``None`` for a STACK whose span turned out not to be a
    #: two-shot - which the planner turns into a blurred fill rather than a
    #: refusal, because the clip is fine and only its composition is ordinary.
    tiles: TileBand | None = None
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

    def payload(self) -> dict[str, Any]:
        """``dict[str, Any]`` and not ``dict[str, str]``, because the tile band
        is a document rather than a value. It is the second operation to need
        that - see :meth:`Cut.payload` - and the reason is the same: a shape a
        reader has to check is a shape the writer cannot flatten."""
        payload: dict[str, Any] = {
            "kind": self.kind,
            "width": str(self.width),
            "height": str(self.height),
            "fit": self.fit.value,
            "background": self.background,
            "zoom": str(self.zoom),
        }
        if self.tiles is not None:
            payload["tiles"] = self.tiles.payload()
        return payload


@dataclass(frozen=True, slots=True)
class BurnCaptions:
    """Burn the transcript's words over the clip.

    ``style`` is in the plan and not only in the template because the plan is
    what a clip is audited against months later. "This clip's captions moved
    with the speech" is the kind of claim a template can no longer answer - it
    has been edited since - and the kind that a comparison between two clips'
    performance turns on.
    """

    position: Position
    font_size_ratio: Decimal
    max_chars_per_line: int
    max_lines: int
    box_colour: str
    text_colour: str
    style: CaptionStyle = CaptionStyle.STATIC
    highlight_colour: str = "#FFE24D"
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
            "style": self.style.value,
            "highlight_colour": self.highlight_colour,
        }


@dataclass(frozen=True, slots=True)
class BurnHookCard:
    """Burn one line over the opening of the clip, and take it away again.

    The only operation in a plan that carries words chosen for *this* clip. A
    :class:`BurnCaptions` names geometry and the words arrive beside the
    request; a :class:`DrawText` carries words that belong to the template. This
    carries the sentence somebody wrote about this edit, which exists nowhere
    else in the plan - so the plan is where it is recorded, and an audit event
    then says what the clip promised the viewer in its first seconds.

    ``end_s`` is on the finished clip's clock and always starts at zero. That is
    true of both shapes of clip for the same reason: a trim's frames reach the
    filters with their timestamps already rebased to zero by the input seek, and
    an assembly's are zero-based because the concat produced them.
    """

    text: str
    end_s: Decimal
    position: Position
    font_size_ratio: Decimal
    box_colour: str
    text_colour: str
    kind: ClassVar[str] = "burn_hook_card"

    def __post_init__(self) -> None:
        if not self.text.strip():
            raise ValueError("a hook card with no words is not a hook card")
        if self.end_s <= 0:
            raise ValueError(f"a hook card must be on screen for a positive time, got {self.end_s}")

    def payload(self) -> dict[str, str]:
        return {
            "kind": self.kind,
            "text": self.text,
            "end_s": str(self.end_s),
            "position": self.position.value,
            "font_size_ratio": str(self.font_size_ratio),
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
RenderOp = (
    Trim | Assemble | Reframe | BurnCaptions | BurnHookCard | DrawText | Overlay | NormaliseAudio
)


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
            tiles=TileBand.from_payload(payload["tiles"]) if payload.get("tiles") else None,
        )
    if kind == BurnCaptions.kind:
        return BurnCaptions(
            position=Position(payload["position"]),
            font_size_ratio=Decimal(payload["font_size_ratio"]),
            max_chars_per_line=int(payload["max_chars_per_line"]),
            max_lines=int(payload["max_lines"]),
            box_colour=str(payload["box_colour"]),
            text_colour=str(payload["text_colour"]),
            # Absent on every plan written before the moving caption existed,
            # and those plans burned a still one. The default here is therefore
            # STATIC while the *template's* default is WORD, and the two are not
            # in conflict: one says what an old clip did, the other says what a
            # new template asks for.
            style=CaptionStyle(payload.get("style", CaptionStyle.STATIC.value)),
            highlight_colour=str(payload.get("highlight_colour", "#FFE24D")),
        )
    if kind == BurnHookCard.kind:
        return BurnHookCard(
            text=str(payload["text"]),
            end_s=Decimal(str(payload["end_s"])),
            position=Position(payload["position"]),
            font_size_ratio=Decimal(payload["font_size_ratio"]),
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
