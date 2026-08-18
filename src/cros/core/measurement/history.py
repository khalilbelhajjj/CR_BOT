"""What a view history is allowed to say (SPEC 27, SPEC 34, M7).

The scoring engine has carried an expected-value path since M2 that has never
run, because it refuses to compute one without observations and there were
none. This is the other end of that refusal: the small, pure summary that turns
a pile of recorded observations into the two numbers ``ScoreContext`` asks for.

Three decisions are worth stating, because each of them is a way the number
could quietly become a fabrication:

* **The median, not the mean.** One post that went unexpectedly wide would drag
  a mean far above anything the next post can expect, and expected value
  multiplied by an outlier is how a system talks itself into work.
* **One number per post, not per observation.** A post checked daily for a
  fortnight is one data point about what a post gets, not fourteen. Counting
  observations would let diligence look like evidence.
* **A post with no view count is not a zero.** It is a post nobody has measured,
  and it is excluded from both the count and the median.
"""

from __future__ import annotations

import statistics
from collections.abc import Sequence
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ViewHistory:
    """The measured record of comparable posts, ready for ``ScoreContext``.

    ``count`` is a number of *posts*. ``median_views`` is ``None`` exactly when
    the count is zero, so the two can never disagree about whether there is
    evidence.
    """

    count: int
    median_views: int | None = None

    def __post_init__(self) -> None:
        if self.count < 0:
            raise ValueError(f"count must be >= 0, got {self.count}")
        if (self.count == 0) != (self.median_views is None):
            raise ValueError(
                "a view history has a median exactly when it has observations; "
                f"got count={self.count}, median_views={self.median_views}"
            )

    @property
    def is_measured(self) -> bool:
        return self.count > 0


#: An empty history. Named, because "no evidence" is an answer this system
#: gives often and deliberately, and it should read like one at the call site.
NO_HISTORY: ViewHistory = ViewHistory(count=0, median_views=None)


def summarise(view_counts: Sequence[int]) -> ViewHistory:
    """One view count per post in, one history out.

    The median of an even-sized sample is rounded *down* rather than to the
    nearest: between two equally supported answers, the lower one is the one
    that cannot overstate what a post earns.
    """
    known = [count for count in view_counts if count is not None]
    if not known:
        return NO_HISTORY
    if any(count < 0 for count in known):
        raise ValueError("view counts must be >= 0")

    return ViewHistory(count=len(known), median_views=int(statistics.median_low(known)))


__all__ = ["NO_HISTORY", "ViewHistory", "summarise"]
