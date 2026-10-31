"""Is this clip an edit, or the source played straight? (TikTok "unoriginal content").

**Why this module exists.** On 2026-10-31 TikTok struck the account for
unoriginal content. The struck clips were each one continuous passage of the
official trailer, letterboxed over a blurred copy of itself, with a line of text
and the logo. Measured frame by frame, 89-90% of each clip was the trailer
playing straight from a single point. TikTok's own list of what is *not* enough
to make a video original reads like a description of them: a trim, borders,
text laid over someone else's footage.

**What it reads: the plan, not the pixels.** Every cut in a
:class:`~cros.core.render.models.RenderPlan` names the file and the exact
seconds it takes, so how much of the clip is one stretch of source is a fact,
not an estimate. Cuts that follow each other in the source - the next one
starts where the last one stopped, give or take ``join_gap_s`` - are folded
into one *passage*, because cutting a trailer at its own scene changes and
playing the pieces in order is still the trailer.

**What it does not claim.** Clearing these bounds does not mean TikTok will
judge the clip original; nobody outside TikTok can compute that. It means the
clip is not the one shape TikTok has already struck us for. Failing them is
fatal on purpose: :func:`~cros.infrastructure.workers.clip_tasks.approve_clip`
refuses a clip this module failed, and a clip nobody can approve is never
published.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from cros.core.content.models import quantize_time
from cros.core.policies.render_loader import OriginalityBounds
from cros.core.render.models import Cut


@dataclass(frozen=True, slots=True)
class Passage:
    """One uninterrupted stretch of one source, as it plays in the clip."""

    source_storage_key: str
    start_s: Decimal
    end_s: Decimal

    @property
    def duration_s(self) -> Decimal:
        return quantize_time(self.end_s - self.start_s)


@dataclass(frozen=True, slots=True)
class OriginalityReport:
    passages: tuple[Passage, ...]
    total_s: Decimal
    longest_s: Decimal
    longest_share: Decimal
    #: Every bound the clip is outside, as a sentence. Empty is a pass.
    failures: tuple[str, ...]

    @property
    def passed(self) -> bool:
        return not self.failures

    def payload(self) -> dict[str, Any]:
        """Shape written under ``clips.qc_report["originality"]``."""
        return {
            "passed": self.passed,
            "passages": len(self.passages),
            "total_s": str(self.total_s),
            "longest_s": str(self.longest_s),
            "longest_share": str(self.longest_share),
            "failures": list(self.failures),
        }


def passages_of(cuts: tuple[Cut, ...], *, join_gap_s: Decimal) -> tuple[Passage, ...]:
    """Fold cuts that continue each other in the source into one passage."""
    folded: list[Passage] = []
    for cut in cuts:
        last = folded[-1] if folded else None
        if (
            last is not None
            and last.source_storage_key == cut.source_storage_key
            and Decimal(0) <= cut.start_s - last.end_s <= join_gap_s
        ):
            folded[-1] = Passage(last.source_storage_key, last.start_s, cut.end_s)
        else:
            folded.append(Passage(cut.source_storage_key, cut.start_s, cut.end_s))
    return tuple(folded)


def assess(cuts: tuple[Cut, ...], bounds: OriginalityBounds) -> OriginalityReport:
    """Measure a clip's cuts against the originality bounds."""
    passages = passages_of(cuts, join_gap_s=bounds.join_gap_s)
    total = quantize_time(sum((p.duration_s for p in passages), Decimal(0)))
    longest = max((p.duration_s for p in passages), default=Decimal(0))
    share = (longest / total).quantize(Decimal("0.01")) if total > 0 else Decimal(1)

    failures: list[str] = []
    if len(passages) < bounds.min_passages:
        failures.append(
            f"{len(passages)} passage(s) of the source, at least {bounds.min_passages} "
            "are needed: fewer is a trim of the original, not an edit"
        )
    if longest > bounds.max_straight_run_s:
        failures.append(
            f"one passage plays the source straight for {longest}s, "
            f"above the {bounds.max_straight_run_s}s ceiling"
        )
    if share > bounds.max_straight_share:
        failures.append(
            f"one passage is {share:.0%} of the clip, "
            f"above the {bounds.max_straight_share:.0%} ceiling"
        )
    return OriginalityReport(
        passages=passages,
        total_s=total,
        longest_s=longest,
        longest_share=share,
        failures=tuple(failures),
    )
