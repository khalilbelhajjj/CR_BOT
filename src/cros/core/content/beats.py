"""The strong moments of a spoken source, found before anything is cut.

**The order the operator asked for.** The strong moments are a property of the
*source*, known when the asset is indexed: the bot reads the whole video, finds
every strong moment in it and ranks them, and the index it stores is that
ranking. Cutting comes after, and only chooses - it takes the best of what is
already known (:mod:`cros.core.content.cutting`). The first version of this
module had it the other way round, working the beats out at cut time from an
index of 30-second passages, so the dashboard never showed what the bot thought
the strong moments were until a clip existed.

**What a strong moment is here.** A *beat*: one or two whole sentences, 2-6s,
the part of the video that would make somebody stop scrolling. Found by the
moment detector itself, run with a beat-sized window, so a beat starts and ends
on a sentence the transcriber heard and is ranked on the same signals -
:data:`~cros.core.content.models.SignalCode.HOOK_STRENGTH` heaviest among
them - with every reason recorded. Then, when a model is wired, the best are
rated by it (:mod:`cros.core.content.beat_judge`) and the two scores are
blended half each.

**Why six seconds.** The originality gate's ceiling, not a taste. TikTok struck
the account for unoriginal content on 2026-10-31, and since then a clip that
plays any source straight for more than ``max_straight_run_s`` (6s in
render_policy.yaml 1.4) is never approvable, and two pieces within
``join_gap_s`` of each other in the source fold into one passage. A 14s beat
was the first version, and every montage cut from it would have been refused.
The caller passes the gate's own numbers; the defaults match them.

Measured on the real rows, judge on: FundingPips' strongest moment is "Why did
Funding Pips ban you?" (10/10), AiXFunded's "Security warning! Never paste
your raw API tokens..." (9/10). The passage index ranked neither first.

Pure: a transcript and a policy in, a ranked detection result out.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from typing import Final

from cros.core.content.models import (
    DetectionFactor,
    DetectionImpact,
    DetectionResult,
    Moment,
    SignalCode,
)
from cros.core.content.moments import DetectionContext, detect
from cros.core.domain.rules_spec import ContentConstraints
from cros.core.policies.content_loader import ContentPolicy
from cros.core.ports.transcription import Transcript

#: A beat's window. The ceiling is the originality gate's (see the module
#: docstring); the floor is two seconds because the best hooks are often that
#: short: "Why did Funding Pips ban you?" is 2.1s.
BEAT_MIN_S: Final[int] = 2
BEAT_MAX_S: Final[int] = 6
BEAT_TARGET_S: Final[int] = 5


def detect_beats(
    transcript: Transcript,
    *,
    policy: ContentPolicy,
    now: datetime,
    constraints: ContentConstraints | None = None,
    max_s: int = BEAT_MAX_S,
    gap_s: Decimal = Decimal("0"),
) -> DetectionResult:
    """Every strong moment of the source, best first, no two within ``gap_s``.

    **Whole sentences only.** Six seconds is shorter than many spoken
    sentences, and a run at that ceiling without this rule ended pieces on "win
    rate in" and "keeping it in a current". A beat opens on a sentence and ends
    on one; a sentence too long to fit is not a beat, however strong.

    **The brief's clip length is not a beat's.** A brief asking for 15-60s
    clips is describing the finished clip, which a montage of beats builds; its
    other constraints - the words it requires - still count.
    """
    beat_constraints = (
        constraints.model_copy(update={"min_duration_s": None, "max_duration_s": None})
        if constraints is not None
        else None
    )
    result = detect(
        transcript,
        DetectionContext(
            now=now, policy=_beat_policy(policy, max_s=max_s), constraints=beat_constraints
        ),
    )
    kept: list[Moment] = []
    for moment in result.moments:
        whole = _starts_sentence(moment.excerpt) and policy.ends_sentence(moment.excerpt)
        if whole and not overlaps(moment, kept, gap_s=gap_s):
            kept.append(moment)
    return replace(
        result,
        moments=tuple(kept),
        factors=(
            *result.factors,
            DetectionFactor(
                code="strong_moments",
                label="The index is the source's strong moments",
                impact=DetectionImpact.DISCLOSURE,
                detail=(
                    f"{len(kept)} whole-sentence beat(s) of up to {max_s}s, at least "
                    f"{gap_s}s apart, ranked with the opening's strength weighed in. "
                    "A montage chooses from these."
                ),
            ),
        ),
    )


def with_judgement(
    moments: Sequence[Moment], ratings: dict[int, tuple[int, str]]
) -> tuple[Moment, ...]:
    """The moments re-ranked on the detector's score and the judge's, half each.

    ``ratings`` maps an index into ``moments`` to ``(0-10, why)``. A moment the
    judge did not rate keeps its own score and stays unjudged rather than being
    scored as a zero it was never given.
    """
    rated: list[Moment] = []
    for index, moment in enumerate(moments):
        if index not in ratings:
            rated.append(moment)
            continue
        value, why = ratings[index]
        blended = ((moment.score + Decimal(value) / 10) / 2).quantize(Decimal("0.000001"))
        verdict = f"{value}/10 - {why}" if why else f"{value}/10"
        rated.append(replace(moment, score=blended, judge=verdict))
    rated.sort(key=lambda moment: (-moment.score, moment.start_s, moment.end_s))
    return tuple(rated)


def overlaps(moment: Moment, others: Sequence[Moment], *, gap_s: Decimal = Decimal("0")) -> bool:
    """Whether ``moment`` comes within ``gap_s`` of one already chosen.

    Any overlap, not a ratio: a montage that plays a sentence twice is the
    defect, however short the sentence.
    """
    return any(
        moment.start_s < other.end_s + gap_s and other.start_s < moment.end_s + gap_s
        for other in others
    )


def hook_of(moment: Moment) -> Decimal:
    """The moment's opening strength, or zero where it was not computed."""
    signal = moment.signal(SignalCode.HOOK_STRENGTH)
    return signal.value if signal is not None else Decimal(0)


def _starts_sentence(text: str) -> bool:
    """Titlecase or a digit after any opening quote - the detector's own test."""
    stripped = text.lstrip().lstrip("\"'“‘([")  # noqa: RUF001
    return bool(stripped) and (stripped[0].isupper() or stripped[0].isdigit())


def _beat_policy(policy: ContentPolicy, *, max_s: int) -> ContentPolicy:
    """The same policy with a beat-sized window, no overlap, and room for more.

    Four times the passage cap, because beats are short and the gap rule drops
    some of what the detector returns.
    """
    selection = policy.selection.model_copy(
        update={"max_moments": policy.selection.max_moments * 4, "max_overlap_ratio": Decimal(0)}
    )
    low = min(BEAT_MIN_S, max_s)
    clip = policy.clip.model_copy(
        update={
            "default_min_duration_s": low,
            "default_max_duration_s": max_s,
            "default_target_duration_s": min(max(BEAT_TARGET_S, low), max_s),
            "hard_min_duration_s": min(low, policy.clip.hard_min_duration_s),
        }
    )
    return policy.model_copy(update={"clip": clip, "selection": selection})
