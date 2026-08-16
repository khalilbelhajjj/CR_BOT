"""Loading and validating the ethical policy document (SPEC 5).

The policy is data on disk, but it is treated with the suspicion owed to
configuration: a malformed file, an uncompilable pattern or a category claiming
to *approve* something stops the process. A denylist that fails open is worse
than no denylist, because it looks like protection.

Loading is lazy and cached. It never happens at import time - the domain does
no I/O when it is merely imported, and an architecture test enforces that.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from functools import lru_cache
from pathlib import Path
from typing import Any, Final

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from cros.core.domain.enums import Verdict
from cros.core.errors import ConfigurationError

DEFAULT_POLICY_PATH: Final[Path] = Path(__file__).with_name("ethical_policy.yaml")

#: Fields the loader computes. A file that tries to set them is rejected rather
#: than silently overridden - a policy that lies about its own digest would
#: defeat the point of having one.
_COMPUTED_FIELDS: Final[frozenset[str]] = frozenset({"content_digest", "source_path"})


@lru_cache(maxsize=1024)
def _compiled(pattern: str) -> re.Pattern[str]:
    """Compile once per distinct pattern, for every campaign we ever screen."""
    return re.compile(pattern, re.IGNORECASE)


class PolicyCategory(BaseModel):
    """One prohibited or reviewable subject area."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(min_length=1, max_length=64)
    label: str = Field(min_length=1)
    verdict: Verdict
    rationale: str = Field(min_length=1)
    patterns: tuple[str, ...] = Field(min_length=1)

    @field_validator("verdict")
    @classmethod
    def _refuse_approve(cls, value: Verdict) -> Verdict:
        """A denylist entry may refuse or defer. It may never permit.

        Allowing ``APPROVE`` here would let an edit to a YAML file whitelist a
        subject past the model layer, which is the one direction the gate is
        built to make impossible (SPEC 5.3).
        """
        if value is Verdict.APPROVE:
            raise ValueError(
                "a policy category cannot carry verdict APPROVE; use REJECT or REVIEW_REQUIRED"
            )
        return value

    @field_validator("patterns")
    @classmethod
    def _must_compile(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for pattern in value:
            try:
                _compiled(pattern)
            except re.error as exc:
                raise ValueError(f"invalid regular expression {pattern!r}: {exc}") from exc
        return value

    def match(self, text: str) -> str | None:
        """Return the first pattern that fires, or ``None``.

        The pattern itself is returned rather than a boolean so the recorded
        verdict can name what triggered it. "Rejected under
        ``financial_promises``" is an assertion; "rejected by
        ``\\bguaranteed\\s+returns?\\b``" is evidence.
        """
        for pattern in self.patterns:
            if _compiled(pattern).search(text):
                return pattern
        return None


class EthicalPolicy(BaseModel):
    """A whole policy document, pinned to the bytes it was read from."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    policy_version: str = Field(min_length=1, max_length=16)
    categories: tuple[PolicyCategory, ...] = Field(min_length=1)
    #: SHA-256 of the file. ``policy_version`` is maintained by a human and can
    #: therefore be forgotten; the digest cannot.
    content_digest: str
    source_path: str | None = None

    @field_validator("categories")
    @classmethod
    def _unique_ids(cls, value: tuple[PolicyCategory, ...]) -> tuple[PolicyCategory, ...]:
        counts = Counter(category.id for category in value)
        duplicates = sorted(cid for cid, n in counts.items() if n > 1)
        if duplicates:
            raise ValueError(f"duplicate category ids: {duplicates}")
        return value

    @property
    def version_tag(self) -> str:
        """What gets persisted alongside a decision.

        Combines the human version with a prefix of the digest, so two runs of
        "policy 1.0" that were not in fact the same file are distinguishable
        after the fact. Short enough for ``ethical_reviews.policy_version``.
        """
        return f"{self.policy_version}+{self.content_digest[:12]}"

    def category(self, category_id: str) -> PolicyCategory | None:
        return next((c for c in self.categories if c.id == category_id), None)


def load_policy(path: Path | None = None) -> EthicalPolicy:
    """Read, validate and cache a policy document.

    Raises:
        ConfigurationError: the file is missing, unreadable, not valid YAML, or
            does not satisfy the schema. In every case the caller is expected to
            fail rather than proceed without a denylist.
    """
    return _load_policy_cached(str(path or DEFAULT_POLICY_PATH))


@lru_cache(maxsize=8)
def _load_policy_cached(path_str: str) -> EthicalPolicy:
    path = Path(path_str)

    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ConfigurationError(
            f"Cannot read the ethical policy at {path}",
            path=str(path),
            remediation="Check the file exists and is readable by the worker user.",
        ) from exc

    digest = hashlib.sha256(raw).hexdigest()

    try:
        document: Any = yaml.safe_load(raw.decode("utf-8"))
    except (yaml.YAMLError, UnicodeDecodeError) as exc:
        raise ConfigurationError(
            f"The ethical policy at {path} is not valid UTF-8 YAML",
            path=str(path),
            detail=str(exc),
        ) from exc

    if not isinstance(document, dict):
        raise ConfigurationError(
            f"The ethical policy at {path} must be a YAML mapping",
            path=str(path),
            got=type(document).__name__,
        )

    intruders = _COMPUTED_FIELDS & set(document)
    if intruders:
        raise ConfigurationError(
            "The policy file sets fields the loader computes",
            path=str(path),
            fields=sorted(intruders),
        )

    try:
        return EthicalPolicy(**document, content_digest=digest, source_path=str(path))
    except ValidationError as exc:
        raise ConfigurationError(
            f"The ethical policy at {path} does not satisfy the policy schema",
            path=str(path),
            detail=exc.errors(include_url=False),
        ) from exc


def reset_policy_cache() -> None:
    """Drop cached policies and compiled patterns. Tests and hot reload only."""
    _load_policy_cached.cache_clear()
    _compiled.cache_clear()
