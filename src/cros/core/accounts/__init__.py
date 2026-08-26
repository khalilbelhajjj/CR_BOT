"""What a publishing account is allowed and able to do (SPEC 29, SPEC 49).

Health says whether a channel is *fit* to be used. Capability says whether an
action is *possible* on it. They are different questions and were being
answered by the same one until this package existed: a HEALTHY account on a
platform with no upload API is fit and cannot be published to automatically.
"""

from cros.core.accounts.capabilities import (
    AccountCapabilities,
    Capability,
    CapabilityState,
    capabilities_of,
)

__all__ = [
    "AccountCapabilities",
    "Capability",
    "CapabilityState",
    "capabilities_of",
]
