"""YouTube's word for an audience, read into CROS's (SPEC 27).

Shared by the two adapters that both have to ask the same question and must not
answer it differently: the publisher reads what YouTube *did* with an upload,
and the metrics collector reads what YouTube says about it days later. A second
copy of this mapping is a copy that gets one value added to it and not the
other.

It lives beside the OAuth grant rather than in either adapter because both
adapters already depend on this package, and neither should depend on the
other - measuring a post and publishing one are separate concerns that happen
to share a vocabulary.
"""

from __future__ import annotations

from typing import Final

from cros.core.domain.enums import PostVisibility
from cros.core.logging import get_logger

logger = get_logger(__name__)

#: The three values YouTube documents. Anything else is new.
_KNOWN: Final[dict[str, PostVisibility]] = {
    "public": PostVisibility.PUBLIC,
    "unlisted": PostVisibility.UNLISTED,
    "private": PostVisibility.PRIVATE,
}


def read_privacy_status(value: object) -> PostVisibility | None:
    """What YouTube said the audience is, or ``None`` for anything unrecognised.

    A word not in the mapping is recorded as unknown rather than guessed at.
    The temptation is to read "anything that is not ``public`` is private" and
    exclude the post from the history, which is the mirror image of the bug
    this vocabulary exists to fix: inventing a fact about reach in the
    pessimistic direction is still inventing one. Callers keep the raw payload,
    so a value nobody anticipated is findable rather than lost.
    """
    if value is None:
        return None
    known = _KNOWN.get(str(value).strip().lower())
    if known is None:
        logger.warning(
            "youtube.unknown_privacy_status",
            privacy_status=str(value),
            consequence="recorded as unknown; the post is neither excluded nor trusted",
        )
    return known


__all__ = ["read_privacy_status"]
