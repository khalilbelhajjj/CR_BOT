"""Risk value objects (SPEC 7.2, assessment A.6).

Risk is reported as an ordinal level plus the factors that produced it. Never
as a percentage.

The reason is not stylistic. A single operator publishes on the order of tens
of clips a month. Any probability derived from that sample would be noise
wearing a decimal point, and an operator reading "ban risk: 3%" would trust it
in a way "HIGH, because: no rights grant on file" does not invite. The factors
are the actual product here; the level is a way to sort them.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from cros.core.domain.enums import ConfidenceLevel, RiskLevel


@dataclass(frozen=True, slots=True)
class RiskFactor:
    """One reason the risk is what it is."""

    code: str
    label: str
    level: RiskLevel
    detail: str

    def payload(self) -> dict[str, str]:
        return {
            "code": self.code,
            "label": self.label,
            "level": self.level.value,
            "detail": self.detail,
        }


@dataclass(frozen=True, slots=True)
class RiskAssessment:
    """The overall level, its factors, and how much evidence stands behind it."""

    level: RiskLevel
    factors: tuple[RiskFactor, ...]
    confidence: ConfidenceLevel
    #: Number of past observations the confidence is derived from. Always
    #: reported with the confidence: "HIGH confidence" from three data points
    #: and from three hundred are different statements (V7 correction #2).
    observation_count: int

    @property
    def is_blocked(self) -> bool:
        return self.level is RiskLevel.BLOCKED

    def factors_at_or_above(self, level: RiskLevel) -> tuple[RiskFactor, ...]:
        return tuple(f for f in self.factors if f.level.rank >= level.rank)

    def payload(self) -> dict[str, Any]:
        """Shape written to the ``RISK_REVIEWED`` audit event.

        Deliberately free of floats: nothing in a risk payload should be
        mistakable for a measured quantity.
        """
        return {
            "level": self.level.value,
            "confidence": self.confidence.value,
            "observation_count": self.observation_count,
            "factors": [f.payload() for f in self.factors],
        }

    def explain(self) -> str:
        """One line an operator can read at 2am."""
        if not self.factors:
            return f"{self.level.value}: no risk factors identified."
        top = self.factors_at_or_above(self.level) or self.factors
        reasons = "; ".join(f.label for f in top)
        return f"{self.level.value} ({self.confidence.value} confidence): {reasons}."
