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
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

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


class CaptionBounds(BaseModel):
    """What a template's caption block must stay inside."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    min_font_size_ratio: Decimal
    max_font_size_ratio: Decimal
    max_chars_per_line: Annotated[int, Field(ge=8, le=120)]
    max_lines: Annotated[int, Field(ge=1, le=6)]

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


class RenderPolicy(BaseModel):
    """A whole renderer configuration, pinned to the bytes it was read from."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    policy_version: str = Field(min_length=1, max_length=16)
    #: Written to every clip and every plan. VARCHAR(32) at the database.
    renderer_version: str = Field(min_length=1, max_length=32)
    output: OutputBounds
    encode: EncodeSettings
    captions: CaptionBounds
    qc: QCThresholds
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
