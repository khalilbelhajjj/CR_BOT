"""Deciding whether a brief's platform name means one of ours.

A brief is prose, and a model reads it into a string. Briefs say "YouTube
Shorts", "TikTok", "IG Reels", "Shorts"; CROS's own vocabulary is the value in
``accounts.platform``, which is ``youtube``, ``tiktok`` or ``instagram``. Until
this module existed the two were compared with ``in``, so a real brief that
said *"YouTube Shorts"* produced two wrong answers at once, both severe and
neither visibly a bug:

* the risk gate raised ``platform_not_permitted`` **HIGH** - "youtube is not in
  the permitted set (YouTube Shorts)" - and parked the campaign;
* the eligibility gate ruled every YouTube channel ineligible, which is
  terminal.

Found on the first real brief that reached either gate.

**Unknown names are not guessed at.** Anything this module does not recognise is
normalised for case and spacing and otherwise left alone, so a brief naming
"Snapchat Spotlight" still compares unequal to every channel the operator has,
still raises the factor, and still says the right thing. The mapping is a list
of surface forms somebody wrote down - never a similarity score, because a
platform that is *nearly* the right one is the wrong one, and the cost of
guessing wrong is posting to a channel a brief does not pay for.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Final

#: The platform vocabulary CROS itself uses - the values that appear in
#: ``accounts.platform`` and in the publisher registry.
YOUTUBE: Final[str] = "youtube"
TIKTOK: Final[str] = "tiktok"
INSTAGRAM: Final[str] = "instagram"

#: Surface forms seen in briefs, mapped to that vocabulary. Written out rather
#: than derived: "shorts" means YouTube and "reels" means Instagram because of
#: how the products are named, which is not a rule any amount of string
#: manipulation recovers.
_SURFACE_FORMS: Final[dict[str, str]] = {
    "youtube": YOUTUBE,
    "youtube shorts": YOUTUBE,
    "yt": YOUTUBE,
    "yt shorts": YOUTUBE,
    "shorts": YOUTUBE,
    "youtube short": YOUTUBE,
    "tiktok": TIKTOK,
    "tik tok": TIKTOK,
    "tiktok shorts": TIKTOK,
    "instagram": INSTAGRAM,
    "instagram reels": INSTAGRAM,
    "ig": INSTAGRAM,
    "ig reels": INSTAGRAM,
    "reels": INSTAGRAM,
    "instagram reel": INSTAGRAM,
}

_SPACING = re.compile(r"[\s_/-]+")


def canonical_platform(name: str) -> str:
    """The CROS platform ``name`` refers to, or ``name`` tidied and unchanged.

    Returning the tidied original rather than an "unknown" sentinel is what
    keeps the unrecognised case honest: two briefs that both say "Snapchat"
    still agree with each other, and neither agrees with a YouTube channel.
    """
    tidy = _SPACING.sub(" ", name.strip().lower()).strip()
    return _SURFACE_FORMS.get(tidy, tidy)


def permits_platform(allowed: Sequence[str], platform: str) -> bool:
    """Whether a brief permitting ``allowed`` permits posting on ``platform``.

    An empty ``allowed`` is **not** answered here. The brief said nothing about
    platforms, and what that means differs by caller - the risk gate treats it
    as "no constraint to check" and the eligibility gate as "nothing to fail
    against" - so each says so at its own call site rather than inheriting a
    default from this one.
    """
    wanted = canonical_platform(platform)
    return any(canonical_platform(candidate) == wanted for candidate in allowed)


__all__ = ["INSTAGRAM", "TIKTOK", "YOUTUBE", "canonical_platform", "permits_platform"]
