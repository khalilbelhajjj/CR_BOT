"""Where in the width of a frame the picture actually is (SPEC 24).

**The defect this exists for is a crop placed in the middle of a frame because
nothing knew where else to put it.** Every crop CROS makes is centred: a 16:9
source cropped to 9:16 keeps the middle 32% of the width, and a blurred fill
drawn at ``fill_zoom`` 1.8 throws away 44% of it - always the same 44%, the left
and right edges, whatever is in them. When the speaker stands off-centre, or the
content of a screen recording sits in a column, the crop removes the thing the
clip is about and QC cannot see it: the frame is exactly the size that was
planned.

**What is measured, stated plainly.** Not a face. This port answers *where the
picture is busy and changing*, per frame, as a fraction of the width - which is
a different question from "where is the person" and is the one that can be
answered from the pixels alone, with no model file, no download and no licence.
For a talking head those two questions have the same answer, because a speaker
is the moving, detailed part of an otherwise still frame. For a screen recording
they also have the same answer, and it is the more useful one: the column where
the text and the cursor are, rather than a face that is not there.

Where they differ - a busy background behind a still speaker - the answer is
wrong, and the honest handling of that is :attr:`SalienceSample.share`. A frame
whose energy is spread evenly has **no opinion**, says so, and the planner leaves
the crop where it has always been.

**A scan is a measurement of a file, never a decision about a clip.** What to do
with it - whether to move the crop, how far, how often, how slowly - is
:mod:`cros.core.render.framing`, which is pure and testable. This port only
reports what it saw.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol, runtime_checkable

from cros.core.ports.usage import ProviderCall


@dataclass(frozen=True, slots=True)
class SalienceSample:
    """One frame, measured.

    ``at_s`` is on the *source's* clock, like every other timestamp that leaves
    a provider. Putting it on the clip's would mean this adapter knowing what a
    clip is.
    """

    at_s: Decimal
    #: Where the busiest crop-width window is centred, as a fraction of the
    #: frame's width. ``0.5`` is the middle, which is also what a centred crop
    #: has always used - so a scan that answers 0.5 changes nothing, correctly.
    centre_x: Decimal
    #: How much of the frame's energy that window holds, **above what an even
    #: spread would put there**. Zero means the picture is uniformly busy and
    #: this sample has no opinion about where to crop; one means all of the
    #: energy is inside the window.
    #:
    #: It exists because the failure mode of any such measurement is confident
    #: nonsense on footage it does not suit, and a number that cannot say "I do
    #: not know" is a number that will eventually move a crop off the speaker.
    share: Decimal

    def __post_init__(self) -> None:
        if not 0 <= self.centre_x <= 1:
            raise ValueError(f"centre_x is a fraction of the width, got {self.centre_x}")
        if not 0 <= self.share <= 1:
            raise ValueError(f"share is a fraction, got {self.share}")


@dataclass(frozen=True, slots=True)
class SalienceScan:
    """Every sample taken across one span, in time order."""

    samples: tuple[SalienceSample, ...]
    #: What did the measuring, recorded for the same reason a transcript records
    #: its model: two scans that disagree must be attributable to something.
    detector_id: str
    #: What the samples were asked of. Carried so that a scan which returned
    #: nothing is distinguishable from a scan that was never asked for.
    start_s: Decimal
    end_s: Decimal

    @property
    def empty(self) -> bool:
        return not self.samples


@dataclass(frozen=True, slots=True)
class SalienceRequest:
    """One span of one file, and how finely to look at it."""

    storage_key: str
    start_s: Decimal
    end_s: Decimal
    #: How many frames a second are measured. The crop moves slowly by design -
    #: see :mod:`cros.core.render.framing` - so this is about *finding* the
    #: subject rather than about following it frame by frame, and a couple a
    #: second is plenty. It is also what keeps the scan cheap enough to run on
    #: every cut of every clip.
    samples_per_second: Decimal
    #: The share of the frame's width a crop will keep. The measurement is
    #: "which window of this width holds the most", so the width has to be
    #: known: the busiest third of a frame is not the busiest half of it.
    window_ratio: Decimal


@runtime_checkable
class SalienceScanner(Protocol):
    @property
    def detector_id(self) -> str: ...

    def scan(self, request: SalienceRequest) -> ProviderCall[SalienceScan]: ...
