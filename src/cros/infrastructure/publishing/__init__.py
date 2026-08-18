"""Publishers (SPEC 26, SPEC 6.1).

One adapter so far, and it is the one that needs no platform API: assisted mode,
where CROS prepares everything and a human performs the final action.
"""

from cros.infrastructure.publishing.assisted import ASSISTED_PLATFORMS, AssistedPublisher

__all__ = ["ASSISTED_PLATFORMS", "AssistedPublisher"]
