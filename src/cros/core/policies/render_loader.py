"""Loading and validating the render policy document (SPEC 24).

The fourth policy loader, and it follows the three beside it for the same
reason: this file decides what gets encoded and what counts as a correct clip,
and it is edited by hand. A CRF that is not a number, a duration floor above its
ceiling, a caption band that is empty - each one stops the process.

There are no defaults. A renderer that fell back to a built-in bitrate when the
file omitted one would produce clips nobody could explain afterwards, because
the file the run recorded would not contain the settings the run used.

Loading is lazy and cached, and never happens at import time.
"""

from __future__ import annotations

import hashlib
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Final

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, ValidationInfo, field_validator

from cros.core.errors import ConfigurationError
from cros.core.policies.scalars import exact_decimal as _decimal

DEFAULT_RENDER_POLICY_PATH: Final[Path] = Path(__file__).with_name("render_policy.yaml")

#: Fields the loader computes. A file that tries to set them is rejected rather
#: than silently overridden.
_COMPUTED_FIELDS: Final[frozenset[str]] = frozenset({"content_digest", "source_path"})

#: Codecs this renderer is known to produce correctly. A codec outside the list
#: is refused rather than passed to FFmpeg to find out: an unplayable clip is
#: discovered by the platform, after publication.
KNOWN_VIDEO_CODECS: Final[tuple[str, ...]] = ("h264", "hevc")
KNOWN_AUDIO_CODECS: Final[tuple[str, ...]] = ("aac", "opus")


class OutputBounds(BaseModel):
    """What a template may ask for, and how long a clip may run."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    min_width: Annotated[int, Field(gt=0)]
    min_height: Annotated[int, Field(gt=0)]
    max_width: Annotated[int, Field(gt=0)]
    max_height: Annotated[int, Field(gt=0)]
    min_fps: Annotated[int, Field(gt=0)]
    max_fps: Annotated[int, Field(gt=0)]
    hard_min_duration_s: Annotated[int, Field(gt=0)]
    hard_max_duration_s: Annotated[int, Field(gt=0)]
    #: The floor for one piece *inside* an assembled clip, where the two above
    #: govern the finished clip. Separate because they answer different
    #: questions: how long a post may run, and how short a cut may be before
    #: the join is audible.
    min_piece_duration_s: Annotated[int, Field(gt=0)] = 4
    #: The rate an assembled clip is normalised to, because its pieces come
    #: from files shot at different ones and a join needs a single answer.
    assembly_fps: Annotated[int, Field(gt=0)] = 30
    #: How much of the frame the *phone's* interface covers, top and bottom, as
    #: fractions of the height. Burned text inside these bands is in the file
    #: and invisible to the viewer.
    #: How hard the background is blurred behind a ``BLUR`` fill. Large on
    #: purpose: a lightly blurred background reads as a second video the viewer
    #: keeps trying to watch, and a heavy one reads as colour.
    blur_fill_sigma: Annotated[int, Field(gt=0)] = 24
    safe_top_ratio: Decimal = Decimal("0.12")
    safe_bottom_ratio: Decimal = Decimal("0.22")
    crop_disclosure_ratio: Decimal

    @field_validator("crop_disclosure_ratio", "safe_top_ratio", "safe_bottom_ratio", mode="before")
    @classmethod
    def _exact(cls, value: object) -> Decimal:
        return _decimal(value, field="ratio")

    def model_post_init(self, _context: object) -> None:
        if self.min_width > self.max_width or self.min_height > self.max_height:
            raise ValueError(
                f"the frame bounds are inverted: {self.min_width}x{self.min_height} "
                f"is not below {self.max_width}x{self.max_height}"
            )
        if self.min_fps > self.max_fps:
            raise ValueError(f"min_fps ({self.min_fps}) exceeds max_fps ({self.max_fps})")
        if self.hard_min_duration_s > self.hard_max_duration_s:
            raise ValueError(
                f"hard_min_duration_s ({self.hard_min_duration_s}) exceeds "
                f"hard_max_duration_s ({self.hard_max_duration_s})"
            )
        if not (0 < self.crop_disclosure_ratio <= 1):
            raise ValueError(
                f"crop_disclosure_ratio must be in (0, 1], got {self.crop_disclosure_ratio}"
            )


class EncodeSettings(BaseModel):
    """What every clip is made with, so that two clips are comparable."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    video_codec: str
    crf: Annotated[int, Field(ge=0, le=51)]
    preset: str = Field(min_length=1, max_length=16)
    pixel_format: str = Field(min_length=1, max_length=16)
    audio_codec: str
    audio_bitrate_kbps: Annotated[int, Field(ge=32, le=512)]
    audio_sample_rate_hz: Annotated[int, Field(ge=8000, le=192_000)]
    loudness_target_lufs: Decimal

    @field_validator("loudness_target_lufs", mode="before")
    @classmethod
    def _exact(cls, value: object) -> Decimal:
        return _decimal(value, field="loudness_target_lufs")

    @field_validator("video_codec")
    @classmethod
    def _known_video(cls, value: str) -> str:
        if value not in KNOWN_VIDEO_CODECS:
            raise ValueError(
                f"video_codec must be one of {list(KNOWN_VIDEO_CODECS)}, got {value!r}"
            )
        return value

    @field_validator("audio_codec")
    @classmethod
    def _known_audio(cls, value: str) -> str:
        if value not in KNOWN_AUDIO_CODECS:
            raise ValueError(
                f"audio_codec must be one of {list(KNOWN_AUDIO_CODECS)}, got {value!r}"
            )
        return value

    def model_post_init(self, _context: object) -> None:
        # Louder than -6 LUFS is clipping territory and quieter than -30 is
        # inaudible on a phone at arm's length. Neither is a target anyone means.
        if not (Decimal("-30") <= self.loudness_target_lufs <= Decimal("-6")):
            raise ValueError(
                "loudness_target_lufs must be between -30 and -6 LUFS, got "
                f"{self.loudness_target_lufs}"
            )


class FramingBounds(BaseModel):
    """When a crop may move, and how far it has to be pushed first.

    Like :class:`PacingBounds`, not bounds in the refusing sense: they are the
    rules :mod:`cros.core.render.framing` applies to a measurement of the
    picture. They live here because they decide where a crop *is*, which is what
    this file governs, and because a clip should be able to say which version of
    them produced it.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    samples_per_second: Annotated[int, Field(ge=1, le=30)]
    dead_zone_ratio: Decimal
    settle_s: Decimal
    move_s: Decimal
    min_share: Decimal
    min_coverage: Decimal

    @field_validator(
        "dead_zone_ratio", "settle_s", "move_s", "min_share", "min_coverage", mode="before"
    )
    @classmethod
    def _as_decimal(cls, value: object) -> Decimal:
        return _decimal(value, field="a framing rule")


class ZoomBounds(BaseModel):
    """When the frame may push in, how far, and how often.

    Beside :class:`FramingBounds` and not inside it, because they are decided
    by different measurements and refuse for different reasons: framing acts on
    where the picture is and zoom acts on what the audio did. A deployment that
    wants a moving crop and no punch-ins, or the reverse, says so by editing one
    of these and leaving the other alone.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    rise_db: Decimal
    scale: Decimal
    attack_s: Decimal
    min_gap_s: Decimal
    max_punches: Annotated[int, Field(ge=0, le=12)]
    min_cut_s: Decimal

    @field_validator("rise_db", "scale", "attack_s", "min_gap_s", "min_cut_s", mode="before")
    @classmethod
    def _as_decimal(cls, value: object) -> Decimal:
        return _decimal(value, field="a zoom rule")

    def model_post_init(self, _context: object) -> None:
        # A punch below 1 shows *more* than the frame, which is a different
        # operation; above 1.5 a 1080-wide source is being enlarged by half and
        # looks it. Neither is a number anybody means.
        if not (Decimal("1") <= self.scale <= Decimal("1.5")):
            raise ValueError(f"scale must be between 1 and 1.5, got {self.scale}")
        if self.attack_s <= 0:
            raise ValueError(f"a punch has to take some time, got {self.attack_s}")


class TextBounds(BaseModel):
    """How hard to look for words already burned into the picture.

    One knob, and it is the number of frames, because everything else about
    this measurement is a fact about letters rather than a preference: how tall
    a line of type is and how far apart two words sit do not vary by
    deployment, and pretending they did would put six numbers in this file that
    nobody could ever have a reason to change.

    ``frames`` at 0 turns the whole guard off - no decode, no scan, and the
    centred crop every clip had before it existed.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    #: How many frames across a cut are measured and agreed on. Two is the
    #: floor at which "it did not move" means anything at all; past about eight
    #: the intersection starts rejecting captions that legitimately change
    #: halfway through a long cut, which is the wrong answer - half a cut of
    #: text is still text the crop must not bisect.
    frames: Annotated[int, Field(ge=0, le=8)]

    def model_post_init(self, _context: object) -> None:
        if self.frames == 1:
            raise ValueError(
                "one frame cannot show that anything stood still; use 0 to turn the "
                "text guard off, or 2 and up to measure it"
            )


class PacingBounds(BaseModel):
    """How much room a cut keeps around the speech inside it.

    Not bounds in the sense the rest of this file uses the word - nothing is
    refused for being outside them. They are the two durations
    :mod:`cros.core.content.pacing` leaves at the ends of a cut once the silence
    is off it, and they are here rather than in the content policy because they
    decide where a cut *is*, which is what this file governs.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    lead_in_s: Decimal
    tail_out_s: Decimal
    min_trim_s: Decimal
    max_trim_s: Decimal
    min_pause_s: Decimal
    keep_pause_s: Decimal
    min_span_s: Decimal

    @field_validator(
        "lead_in_s",
        "tail_out_s",
        "min_trim_s",
        "max_trim_s",
        "min_pause_s",
        "keep_pause_s",
        "min_span_s",
        mode="before",
    )
    @classmethod
    def _as_decimal(cls, value: object) -> Decimal:
        return _decimal(value, field="a pacing duration")


class CaptionBounds(BaseModel):
    """What a template's caption block must stay inside.

    The first four are bounds in the ordinary sense: outside them the plan is
    refused. The last two are a *ceiling on one style*, and they behave
    differently on purpose - see :attr:`word_max_chars_per_line`.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    min_font_size_ratio: Decimal
    max_font_size_ratio: Decimal
    max_chars_per_line: Annotated[int, Field(ge=8, le=120)]
    max_lines: Annotated[int, Field(ge=1, le=6)]

    #: **A template asking for more is narrowed to this, not refused.** The two
    #: numbers above bound what a caption may be at all; these two bound what a
    #: *page* may be when the caption is the moving kind, and a template's own
    #: figure was written for the still kind - 42 characters over two lines is a
    #: sensible subtitle and a wall of text with one word lit somewhere in it.
    #: Refusing would stop every clip from every template written before the
    #: moving style existed, which is not a bound doing its job.
    word_max_chars_per_line: Annotated[int, Field(ge=8, le=120)]
    word_max_lines: Annotated[int, Field(ge=1, le=6)]

    @field_validator("min_font_size_ratio", "max_font_size_ratio", mode="before")
    @classmethod
    def _exact(cls, value: object) -> Decimal:
        return _decimal(value, field="a caption font ratio")

    def model_post_init(self, _context: object) -> None:
        if not (0 < self.min_font_size_ratio < self.max_font_size_ratio <= 1):
            raise ValueError(
                "caption font ratios must satisfy 0 < min < max <= 1, got "
                f"{self.min_font_size_ratio} and {self.max_font_size_ratio}"
            )


class HookCardBounds(BaseModel):
    """How long the opening card stays up, and what a template may ask of it.

    The one bound nobody writes here is the longest hook that can be set:
    :attr:`max_characters` derives it from the rate and the window, because a
    stated maximum and a stated reading speed are two numbers that have to
    agree, and the day they stop agreeing is the day a card is refused for
    being too long while the file says it is not.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    min_seconds: Decimal
    max_seconds: Decimal
    #: How fast the card is assumed to be read. Below a subtitle standard's
    #: figure on purpose - the viewer is watching the picture underneath.
    characters_per_second: Annotated[int, Field(ge=1, le=60)]
    min_font_size_ratio: Decimal
    max_font_size_ratio: Decimal

    @field_validator("min_seconds", "max_seconds", mode="before")
    @classmethod
    def _exact_seconds(cls, value: object) -> Decimal:
        return _decimal(value, field="a hook card duration")

    @field_validator("min_font_size_ratio", "max_font_size_ratio", mode="before")
    @classmethod
    def _exact_ratio(cls, value: object) -> Decimal:
        return _decimal(value, field="a hook card font ratio")

    def model_post_init(self, _context: object) -> None:
        if not (0 < self.min_seconds <= self.max_seconds):
            raise ValueError(
                "hook card seconds must satisfy 0 < min <= max, got "
                f"{self.min_seconds} and {self.max_seconds}"
            )
        if not (0 < self.min_font_size_ratio < self.max_font_size_ratio <= 1):
            raise ValueError(
                "hook card font ratios must satisfy 0 < min < max <= 1, got "
                f"{self.min_font_size_ratio} and {self.max_font_size_ratio}"
            )

    @property
    def max_characters(self) -> int:
        """The longest hook that can be read in the window, computed not stated.

        A card is given the time its words take to read, so the longest text is
        whatever fills the widest window at the stated rate. One character is
        the floor: a policy whose arithmetic came out at zero would refuse every
        hook ever written, and silently.
        """
        return max(1, int(self.max_seconds * self.characters_per_second))

    def seconds_for(self, text: str) -> Decimal:
        """How long ``text`` stays on screen, clamped to the window."""
        needed = Decimal(len(text)) / Decimal(self.characters_per_second)
        return min(max(needed, self.min_seconds), self.max_seconds)


class QCThresholds(BaseModel):
    """What "the renderer produced what was planned" means, measured."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    duration_tolerance_s: Decimal
    min_output_bytes: Annotated[int, Field(gt=0)]
    max_output_bytes: Annotated[int, Field(gt=0)]
    require_audio: bool

    @field_validator("duration_tolerance_s", mode="before")
    @classmethod
    def _exact(cls, value: object) -> Decimal:
        return _decimal(value, field="duration_tolerance_s")

    def model_post_init(self, _context: object) -> None:
        if self.duration_tolerance_s < 0:
            raise ValueError(
                f"duration_tolerance_s must not be negative, got {self.duration_tolerance_s}"
            )
        if self.min_output_bytes >= self.max_output_bytes:
            raise ValueError(
                f"min_output_bytes ({self.min_output_bytes}) must be below "
                f"max_output_bytes ({self.max_output_bytes})"
            )


class OriginalityBounds(BaseModel):
    """How far a clip may be the source played straight before it is a repost.

    TikTok publishes no number for "unoriginal content", only examples of what
    is not enough: a re-upload, a trim, borders, text laid over someone else's
    video. These bounds are the measurable side of those examples, and the
    operator sets them - they are thresholds, not a quality score.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    #: The longest stretch of one source that may play uninterrupted.
    max_straight_run_s: Decimal
    #: The largest share of the clip that one such stretch may be.
    max_straight_share: Decimal
    #: How many separate passages of the source an edit is made of, at least.
    min_passages: Annotated[int, Field(ge=1)]
    #: Two cuts closer than this in the source are one passage, not two: a
    #: join that skips a quarter of a second is a trim, not an edit.
    join_gap_s: Decimal

    @field_validator("max_straight_run_s", "max_straight_share", "join_gap_s", mode="before")
    @classmethod
    def _exact(cls, value: object, info: ValidationInfo) -> Decimal:
        return _decimal(value, field=str(info.field_name))

    def model_post_init(self, _context: object) -> None:
        if self.max_straight_run_s <= 0:
            raise ValueError(f"max_straight_run_s must be positive, got {self.max_straight_run_s}")
        if not 0 < self.max_straight_share <= 1:
            raise ValueError(f"max_straight_share must be in (0, 1], got {self.max_straight_share}")
        if self.join_gap_s < 0:
            raise ValueError(f"join_gap_s must not be negative, got {self.join_gap_s}")


class RenderPolicy(BaseModel):
    """A whole renderer configuration, pinned to the bytes it was read from."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    policy_version: str = Field(min_length=1, max_length=16)
    #: Written to every clip and every plan. VARCHAR(32) at the database.
    renderer_version: str = Field(min_length=1, max_length=32)
    output: OutputBounds
    encode: EncodeSettings
    framing: FramingBounds
    zoom: ZoomBounds
    text: TextBounds
    pacing: PacingBounds
    captions: CaptionBounds
    hook_card: HookCardBounds
    qc: QCThresholds
    originality: OriginalityBounds
    #: SHA-256 of the file. ``policy_version`` is maintained by a human and can
    #: therefore be forgotten; the digest cannot.
    content_digest: str
    source_path: str | None = None

    @property
    def version_tag(self) -> str:
        """What gets persisted alongside a render.

        The human version plus a digest prefix, so two renders claiming "policy
        1.0" that were not in fact the same file are distinguishable afterwards.
        """
        return f"{self.policy_version}+{self.content_digest[:12]}"


def load_render_policy(path: Path | None = None) -> RenderPolicy:
    """Read, validate and cache the renderer configuration.

    Raises:
        ConfigurationError: the file is missing, unreadable, not valid YAML, or
            does not satisfy the schema. In every case the caller is expected to
            fail rather than encode something with half a rule.
    """
    return _load_render_policy_cached(str(path or DEFAULT_RENDER_POLICY_PATH))


@lru_cache(maxsize=8)
def _load_render_policy_cached(path_str: str) -> RenderPolicy:
    path = Path(path_str)

    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ConfigurationError(
            f"Cannot read the render policy at {path}",
            path=str(path),
            remediation="Check the file exists and is readable by the worker user.",
        ) from exc

    digest = hashlib.sha256(raw).hexdigest()

    try:
        document: Any = yaml.safe_load(raw.decode("utf-8"))
    except (yaml.YAMLError, UnicodeDecodeError) as exc:
        raise ConfigurationError(
            f"The render policy at {path} is not valid UTF-8 YAML",
            path=str(path),
            detail=str(exc),
        ) from exc

    if not isinstance(document, dict):
        raise ConfigurationError(
            f"The render policy at {path} must be a YAML mapping",
            path=str(path),
            got=type(document).__name__,
        )

    intruders = _COMPUTED_FIELDS & set(document)
    if intruders:
        raise ConfigurationError(
            "The render policy sets fields the loader computes",
            path=str(path),
            fields=sorted(intruders),
        )

    try:
        return RenderPolicy(**document, content_digest=digest, source_path=str(path))
    except ValidationError as exc:
        raise ConfigurationError(
            f"The render policy at {path} does not satisfy the policy schema",
            path=str(path),
            detail=exc.errors(include_url=False),
        ) from exc


def reset_render_policy_cache() -> None:
    """Drop cached policies. Tests and hot reload only."""
    _load_render_policy_cached.cache_clear()
