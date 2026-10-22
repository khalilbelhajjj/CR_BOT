"""Signed session tokens for the dashboard cookie.

The cookie carries who, which epoch, and until when, signed with HMAC-SHA256.
Nothing secret is in it and nothing in it is trusted unsigned. The epoch is
the user row's ``session_epoch``: bumping it (a password reset, a disabled
account) voids every cookie issued before, without a sessions table.

    <user uuid>.<epoch>.<expires unix>.<signature b64url>
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import uuid
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class SessionClaim:
    user_id: uuid.UUID
    epoch: int
    expires_at: int


def _sign(payload: str, secret: bytes) -> str:
    digest = hmac.new(secret, payload.encode("ascii"), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def issue_session(
    user_id: uuid.UUID, epoch: int, *, secret: bytes, now: int, max_age_seconds: int
) -> str:
    payload = f"{user_id}.{epoch}.{now + max_age_seconds}"
    return f"{payload}.{_sign(payload, secret)}"


def read_session(token: str, *, secret: bytes, now: int) -> SessionClaim | None:
    """The claim in ``token``, or ``None`` if it is forged, malformed or expired."""
    try:
        user, epoch, expires, signature = token.split(".")
        payload = f"{user}.{epoch}.{expires}"
        if not hmac.compare_digest(signature, _sign(payload, secret)):
            return None
        claim = SessionClaim(user_id=uuid.UUID(user), epoch=int(epoch), expires_at=int(expires))
    except (ValueError, UnicodeEncodeError):
        return None
    if claim.expires_at <= now:
        return None
    return claim
