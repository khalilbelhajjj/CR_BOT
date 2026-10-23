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

#: Prefix that tells a clearance which gate a released finding came from.
#: ``crypto_assets`` is an ethical policy category; ``risk:unparsed_clauses``
#: is a risk factor. Bare ids keep meaning what they meant before risk factors
#: were releasable at all.
RISK_PREFIX: str = "risk:"

#: The scope a risk acknowledgement is filed under in ``gate_clearances``. The
#: risk engine is code, not a policy file with a digest, so it has no version
#: of its own; a constant keeps an unrelated edit to the ethical YAML from
#: revoking a risk acknowledgement. Read by the pipeline and by the board card.
RISK_CLEARANCE_SCOPE: str = "risk"

#: The risk factors a human may acknowledge, and it is a very short list.
#:
#: ``unparsed_clauses`` is on it because its premise is *literally* that nobody
#: has read something: "an unread clause is an unmet obligation". Once an
#: operator has read the clauses the parser listed and said in writing that they
#: change nothing, the premise is gone for that brief. Without this, no real
#: brief could ever be scored - every one of them has clauses a schema cannot
#: hold, so every one of them raised HIGH for ever, and the campaign could only
#: loop or be discarded.
#:
#: Nothing else is on it, and the reasons are worth stating because they are the
#: rule for whatever is proposed next. ``platform_not_permitted`` and
#: ``quarantined_accounts`` are facts about the account inventory, and a
#: sentence does not change what channels exist. ``missing_rights_grant`` is a
#: legal conclusion about the brief's own words. An acknowledgement can only
#: retire a factor whose whole content is "this was not looked at".
ACKNOWLEDGEABLE_FACTORS: frozenset[str] = frozenset({"unparsed_clauses"})


def acknowledgeable(code: str) -> bool:
    """Whether a human reading something can retire this factor."""
    return code in ACKNOWLEDGEABLE_FACTORS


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
    #: Factors a human read and released for this brief. They are still in
    #: ``factors`` - dropped from the level, never from the record - so an
    #: accepted risk stays distinguishable from one that never fired.
    acknowledged: tuple[str, ...] = ()
    confidence: ConfidenceLevel = ConfidenceLevel.NO_DATA
    #: Number of past observations the confidence is derived from. Always
    #: reported with the confidence: "HIGH confidence" from three data points
    #: and from three hundred are different statements (V7 correction #2).
    observation_count: int = 0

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
            "acknowledged": list(self.acknowledged),
        }

    def explain(self) -> str:
        """One line an operator can read at 2am."""
        if not self.factors:
            return f"{self.level.value}: no risk factors identified."
        counting = tuple(f for f in self.factors if f.code not in self.acknowledged)
        top = tuple(f for f in counting if f.level.rank >= self.level.rank) or counting
        reasons = "; ".join(f.label for f in top) if top else "every factor was accepted"
        line = f"{self.level.value} ({self.confidence.value} confidence): {reasons}."
        if self.acknowledged:
            line += f" Accepted by the operator: {', '.join(self.acknowledged)}."
        return line
