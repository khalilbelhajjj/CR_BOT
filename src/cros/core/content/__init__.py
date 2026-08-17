"""Content intelligence: what part of an asset is worth cutting (SPEC 23).

Pure domain, like ``cros.core.economics`` beside it. The economic engine answers
"is this campaign worth working on?"; this answers "which twenty seconds of this
video?". Both refuse to invent the number they do not have.
"""

from cros.core.content.models import (
    DetectionFactor,
    DetectionImpact,
    DetectionResult,
    Moment,
    SignalCode,
    SignalScore,
)
from cros.core.content.moments import DetectionContext, detect

__all__ = [
    "DetectionContext",
    "DetectionFactor",
    "DetectionImpact",
    "DetectionResult",
    "Moment",
    "SignalCode",
    "SignalScore",
    "detect",
]
