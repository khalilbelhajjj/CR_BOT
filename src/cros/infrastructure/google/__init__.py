"""What the Google adapters share: one grant, exchanged for access tokens."""

from cros.infrastructure.google.oauth import EXPIRY_MARGIN, REFRESH_URL, GoogleOAuth

__all__ = ["EXPIRY_MARGIN", "REFRESH_URL", "GoogleOAuth"]
