"""Loading and validating the content policy document (SPEC 22, SPEC 23).

The third policy loader, and it follows the two beside it for the same reason:
this file is configuration and it is treated with the suspicion configuration
deserves. A weight that is not a number, a duration window whose floor exceeds
its ceiling, a density band that is empty - each one stops the process.

There are no defaults. A detector that fell back to a built-in weight when the
file omitted one would produce moments nobody could explain afterwards, because
the file the run recorded would not contain the numbers the run used.

Loading is lazy and cached. It never happens at import time - the domain does no
I/O when it is merely imported, and an architecture test enforces that.
"""

from __future__ import annotations

import hashlib
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path
from typing import Any, Final

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from cros.core.errors import ConfigurationError

DEFAULT_CONTENT_POLICY_PATH: Final[Path] = Path(__file__).with_name("content_policy.yaml")

#: Fields the loader computes. A file that tries to set them is rejected rather
#: than silently overridden.
_COMPUTED_FIELDS: Final[frozenset[str]] = frozenset({"content_digest", "source_path"})

#: Every signal the detector knows how to compute. A weight naming anything else
#: is a typo that would otherwise be silently ignored - and a signal silently
#: weighted at nothing is the failure this check exists to prevent.
SIGNAL_CODES: Final[tuple[str, ...]] = (
    "duration_fit",
    "boundary_cleanliness",
    "sentence_completeness",
    "speech_density",
    "asr_confidence",
    "keyword_coverage",
)


def _decimal(value: object, *, field: str) -> Decimal:
    """Parse a YAML scalar into an exact ``Decimal``.

    ``float`` is refused outright, exactly as in the economic loader. These are
    not amounts of money, but they are inputs to a score that is claimed to be
    reproducible, and ``0.35`` written unquoted is not exactly thirty-five
    hundredths on any machine.
    """
    if isinstance(value, float):
        raise ValueError(
            f"{field} must be quoted so it parses exactly (got the float {value!r}); "
            f'write "{value}" instead'
        )
    if isinstance(value, bool) or not isinstance(value, str | int | Decimal):
        raise ValueError(f"{field} must be a quoted decimal string or an integer, got {value!r}")
    try:
        return Decimal(value)
    except InvalidOperation as exc:
        raise ValueError(f"{field} is not a valid decimal: {value!r}") from exc


class ClipWindow(BaseModel):
    """How long a clip may be when the brief does not say.

    The hard bounds are not preferences. A brief asking for four-second clips is
    asking for something this detector cannot cut from speech, and a brief
    asking for ten-minute ones is not asking for a clip at all. Either way the
    detector refuses rather than clamping, because a silently clamped window
    produces moments that satisfy no one's requirement.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    default_min_duration_s: int = Field(gt=0)
    default_max_duration_s: int = Field(gt=0)
    default_target_duration_s: int = Field(gt=0)
    hard_min_duration_s: int = Field(gt=0)
    hard_max_duration_s: int = Field(gt=0)

    def model_post_init(self, _context: object) -> None:
        if self.default_min_duration_s > self.default_max_duration_s:
            raise ValueError(
                f"default_min_duration_s ({self.default_min_duration_s}) exceeds "
                f"default_max_duration_s ({self.default_max_duration_s})"
            )
        if self.hard_min_duration_s > self.hard_max_duration_s:
            raise ValueError(
                f"hard_min_duration_s ({self.hard_min_duration_s}) exceeds "
                f"hard_max_duration_s ({self.hard_max_duration_s})"
            )
        if not (
            self.hard_min_duration_s
            <= self.default_min_duration_s
            <= self.default_max_duration_s
            <= self.hard_max_duration_s
        ):
            raise ValueError(
                "the default window must lie inside the hard bounds "
                f"[{self.hard_min_duration_s}, {self.hard_max_duration_s}], got "
                f"[{self.default_min_duration_s}, {self.default_max_duration_s}]"
            )
        if not (
            self.default_min_duration_s
            <= self.default_target_duration_s
            <= self.default_max_duration_s
        ):
            raise ValueError(
                f"default_target_duration_s ({self.default_target_duration_s}) must lie "
                f"inside the default window [{self.default_min_duration_s}, "
                f"{self.default_max_duration_s}]"
            )


class Boundaries(BaseModel):
    """What counts as a clean edge, and where a candidate may begin."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    pause_s: Decimal
    sentence_end_characters: str = Field(min_length=1, max_length=16)
    min_anchors_before_fallback: int = Field(ge=1)

    @field_validator("pause_s", mode="before")
    @classmethod
    def _exact(cls, value: object) -> Decimal:
        return _decimal(value, field="pause_s")

    @field_validator("pause_s")
    @classmethod
    def _positive(cls, value: Decimal) -> Decimal:
        # Zero would make every segment boundary a pause, which is the same as
        # having no boundary rule at all.
        if value <= 0:
            raise ValueError(f"pause_s must be greater than zero, got {value}")
        return value


class DensityBand(BaseModel):
    """The words-per-second band a span is scored against."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    min_words_per_second: Decimal
    max_words_per_second: Decimal

    @field_validator("min_words_per_second", "max_words_per_second", mode="before")
    @classmethod
    def _exact(cls, value: object) -> Decimal:
        return _decimal(value, field="a density bound")

    def model_post_init(self, _context: object) -> None:
        if self.min_words_per_second <= 0:
            raise ValueError(
                f"min_words_per_second must be greater than zero, got {self.min_words_per_second}"
            )
        if self.min_words_per_second >= self.max_words_per_second:
            raise ValueError(
                f"min_words_per_second ({self.min_words_per_second}) must be below "
                f"max_words_per_second ({self.max_words_per_second}); an empty band "
                "would score every span at zero"
            )


class Selection(BaseModel):
    """How many moments come out, and which ones are suppressed."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    max_moments: int = Field(gt=0)
    max_overlap_ratio: Decimal
    min_score: Decimal
    max_candidates: int = Field(gt=0)

    @field_validator("max_overlap_ratio", "min_score", mode="before")
    @classmethod
    def _exact(cls, value: object) -> Decimal:
        return _decimal(value, field="a selection ratio")

    def model_post_init(self, _context: object) -> None:
        if not (0 < self.max_overlap_ratio <= 1):
            raise ValueError(
                f"max_overlap_ratio must be in (0, 1], got {self.max_overlap_ratio}; "
                "zero would forbid moments that merely touch"
            )
        if not (0 <= self.min_score < 1):
            raise ValueError(
                f"min_score must be in [0, 1), got {self.min_score}; a floor of 1 "
                "would suppress every moment, which is not a policy but an outage"
            )


class ContentPolicy(BaseModel):
    """A whole detector configuration, pinned to the bytes it was read from."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    policy_version: str = Field(min_length=1, max_length=16)
    #: Written to every ``moments.detector_version``, which is VARCHAR(32).
    detector_version: str = Field(min_length=1, max_length=32)
    clip: ClipWindow
    boundaries: Boundaries
    density: DensityBand
    selection: Selection
    weights: dict[str, Decimal]
    #: SHA-256 of the file. ``policy_version`` is maintained by a human and can
    #: therefore be forgotten; the digest cannot.
    content_digest: str
    source_path: str | None = None

    @field_validator("weights", mode="before")
    @classmethod
    def _exact_weights(cls, value: object) -> object:
        if not isinstance(value, dict):
            return value
        return {name: _decimal(raw, field=f"weights.{name}") for name, raw in value.items()}

    @field_validator("weights")
    @classmethod
    def _known_and_positive(cls, value: dict[str, Decimal]) -> dict[str, Decimal]:
        unknown = sorted(set(value) - set(SIGNAL_CODES))
        if unknown:
            raise ValueError(
                f"weights names signals the detector does not compute: {unknown}; "
                f"known signals are {list(SIGNAL_CODES)}"
            )
        missing = sorted(set(SIGNAL_CODES) - set(value))
        if missing:
            raise ValueError(
                f"weights omits {missing}; every signal must be weighted explicitly, "
                "including at zero, so the file states the whole scoring rule"
            )
        negative = sorted(name for name, weight in value.items() if weight < 0)
        if negative:
            raise ValueError(f"these weights are negative: {negative}")
        if sum(value.values()) <= 0:
            raise ValueError("at least one weight must be greater than zero")
        return value

    # --- Queries ------------------------------------------------------------

    @property
    def version_tag(self) -> str:
        """What gets persisted alongside a detection.

        Combines the human version with a prefix of the digest, so two runs of
        "policy 1.0" that were not in fact the same file are distinguishable
        after the fact.
        """
        return f"{self.policy_version}+{self.content_digest[:12]}"

    def weight(self, signal: str) -> Decimal:
        """The weight of one signal. Unknown names are refused, never zeroed."""
        try:
            return self.weights[signal]
        except KeyError as exc:
            raise ConfigurationError(
                f"No weight for signal {signal!r}", known=sorted(self.weights)
            ) from exc

    def ends_sentence(self, text: str) -> bool:
        """Whether ``text`` finishes on a sentence-ending character."""
        # Closing typographic quotes and brackets follow the full stop in real
        # transcripts, so they are stripped before the last character is read.
        stripped = text.rstrip().rstrip("\"'”’)]")  # noqa: RUF001
        return bool(stripped) and stripped[-1] in self.boundaries.sentence_end_characters


def load_content_policy(path: Path | None = None) -> ContentPolicy:
    """Read, validate and cache the detector configuration.

    Raises:
        ConfigurationError: the file is missing, unreadable, not valid YAML, or
            does not satisfy the schema. In every case the caller is expected to
            fail rather than detect moments with half a rule.
    """
    return _load_content_policy_cached(str(path or DEFAULT_CONTENT_POLICY_PATH))


@lru_cache(maxsize=8)
def _load_content_policy_cached(path_str: str) -> ContentPolicy:
    path = Path(path_str)

    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ConfigurationError(
            f"Cannot read the content policy at {path}",
            path=str(path),
            remediation="Check the file exists and is readable by the worker user.",
        ) from exc

    digest = hashlib.sha256(raw).hexdigest()

    try:
        document: Any = yaml.safe_load(raw.decode("utf-8"))
    except (yaml.YAMLError, UnicodeDecodeError) as exc:
        raise ConfigurationError(
            f"The content policy at {path} is not valid UTF-8 YAML",
            path=str(path),
            detail=str(exc),
        ) from exc

    if not isinstance(document, dict):
        raise ConfigurationError(
            f"The content policy at {path} must be a YAML mapping",
            path=str(path),
            got=type(document).__name__,
        )

    intruders = _COMPUTED_FIELDS & set(document)
    if intruders:
        raise ConfigurationError(
            "The content policy sets fields the loader computes",
            path=str(path),
            fields=sorted(intruders),
        )

    try:
        return ContentPolicy(**document, content_digest=digest, source_path=str(path))
    except ValidationError as exc:
        raise ConfigurationError(
            f"The content policy at {path} does not satisfy the policy schema",
            path=str(path),
            detail=exc.errors(include_url=False),
        ) from exc


def reset_content_policy_cache() -> None:
    """Drop cached policies. Tests and hot reload only."""
    _load_content_policy_cached.cache_clear()
