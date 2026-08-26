"""Finding several shorts in one pile of footage (SPEC 24).

**Volume is the strategy, so the bottleneck is angles.** A clipper is not paid
for one careful clip; most posts do a few hundred views, one does forty
thousand, and the forty thousand is what pays. That means ten posts beat one,
and it means something has to decide what the ten are *about* - because the
edit call is deterministic, so ten runs without ten different subjects return
the same edit ten times.

Until now that decision was a human typing ``--angle`` ten times. This module
asks the model for the angles instead: read everything the campaign has, and
name the distinct shorts that are actually in it.

**Distinct is the whole requirement, and it is the hard one.** A model asked
for ten ideas will happily return ten rewordings of the strongest one. So it is
asked for the *material* behind each angle - which source, roughly where - and
angles that lean on the same passage are rejected here rather than quietly
producing near-duplicate clips that a platform will treat as spam and an
advertiser will treat as one submission.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Final

from cros.core.content.editor import SourceTranscript
from cros.core.errors import ProviderError

#: More than this from one pile and the tail is padding: the model starts
#: splitting an angle in two rather than finding another one.
MAX_ANGLES: Final[int] = 12


@dataclass(frozen=True, slots=True)
class Angle:
    """One short that could be made, and what it would be made of."""

    #: The instruction handed back to the editor, verbatim.
    subject: str
    #: Why this is a short somebody would watch, in the model's words.
    rationale: str
    #: The sources it leans on. Used to keep two angles from being one angle.
    source_numbers: tuple[int, ...]

    def __post_init__(self) -> None:
        if not self.subject.strip():
            raise ValueError("an angle with no subject is not an angle")


def parse_angles(
    payload: dict[str, Any],
    *,
    sources: tuple[SourceTranscript, ...],
    wanted: int,
) -> tuple[Angle, ...]:
    """Read the model's proposals, dropping the ones that repeat each other.

    Overlap is measured on *material*, not on wording: two angles that both
    live in source 3 are one angle described twice, however differently they
    are phrased. The first survives, because the model puts its strongest
    first.

    Fewer than asked for is a normal outcome and not an error. Footage that
    contains four shorts contains four, and returning six would mean two of
    them are the same post twice - which is what a platform calls spam and
    what the brief in front of this one calls "posting the same video across
    multiple accounts".
    """
    raw = payload.get("angles")
    if not isinstance(raw, list) or not raw:
        raise ProviderError(
            "The model proposed no angles",
            remediation="there has to be at least one short in the footage",
        )

    known = {source.number for source in sources}
    kept: list[Angle] = []
    used: set[int] = set()

    for position, entry in enumerate(raw, start=1):
        if not isinstance(entry, dict):
            raise ProviderError(f"Angle {position} is not an object")
        subject = str(entry.get("subject") or "").strip()
        if not subject:
            continue

        numbers = tuple(
            number
            for number in (_ints(entry.get("sources")))
            # Silently dropped rather than refused: an angle is a *suggestion*
            # and the editor validates every segment it is later handed. A bad
            # source number here costs nothing, where refusing the batch over
            # one would cost the other nine.
            if number in known
        )
        if not numbers:
            continue
        if used.issuperset(numbers):
            continue

        kept.append(
            Angle(
                subject=subject,
                rationale=str(entry.get("rationale") or "").strip(),
                source_numbers=numbers,
            )
        )
        used.update(numbers)
        if len(kept) >= min(wanted, MAX_ANGLES):
            break

    if not kept:
        raise ProviderError(
            "Every proposed angle repeated another one",
            remediation="this footage supports fewer shorts than were asked for",
        )
    return tuple(kept)


def _ints(value: object) -> list[int]:
    if not isinstance(value, list):
        return []
    out: list[int] = []
    for entry in value:
        try:
            out.append(int(entry))
        except (TypeError, ValueError):
            continue
    return out
