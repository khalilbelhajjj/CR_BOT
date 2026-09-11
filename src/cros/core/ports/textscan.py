"""Where in the width of a frame there are words already burned in (SPEC 24).

**The defect this exists for shipped, and the operator read it on the frame: a
title that said ``MAXIMUM OVERALL LOSS`` was published as ``AXIMUM OVERALL
LOS``.** Nothing in the pipeline was wrong. The span was right, the crop was
the size it was planned to be, QC passed every check it has. The template fills
a wide source into a tall frame at ``fill_zoom`` 1.35, which keeps 74% of the
width and always the same 74%, and the first and last words of a full-width
graphic live in the other 26%.

:mod:`cros.core.render.textguard` is the rule that answers it. This port is the
measurement the rule needs, and the two are apart for the reason every pair
here is apart: where the words are is a fact about a file, and what the crop
should therefore do is a judgement that has to be arguable and identical on
every run.

**What is measured, stated plainly.** Not what the words say. There is no OCR
here, no language, no model and no download - only *where the picture holds
still, stroke-like, character-sized detail arranged in a row*, as fractions of
the width. That is enough for the only question being asked, which is whether a
crop edge would land in the middle of one.

**Static is the whole of what separates this from salience.** A speaker is
detail that moves constantly; a lower third, a burned-in subtitle and a
headline on a slide are detail that does not move at all. Measuring across
several frames and keeping only what every one of them agrees on is what makes
a face not-text, and it is also why a scrolling ticker is correctly not a run:
the crop is free to cut through something that was going to move out of shot
anyway.

**Its absence is not a failure.** A deployment with no scanner wired plans the
crops it always planned. That is the same contract
:mod:`cros.core.ports.salience` and :mod:`cros.core.ports.loudness` keep, and it
is what lets the whole of SPEC 24 be optional in an install without OpenCV.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol, runtime_checkable

from cros.core.ports.usage import ProviderCall
from cros.core.render.textguard import TextRun


@dataclass(frozen=True, slots=True)
class TextScan:
    """Every run of static text found across one span.

    Runs are in left-to-right order and never overlap: two words close enough
    to share an edge are one run, because a crop edge between them is a crop
    edge inside a line of text either way.
    """

    runs: tuple[TextRun, ...]
    #: What did the measuring, recorded for the same reason a transcript records
    #: its model: two scans that disagree must be attributable to something.
    detector_id: str
    #: What was asked of the file. Carried so that a scan which found no text is
    #: distinguishable from a scan that was never asked for.
    start_s: Decimal
    end_s: Decimal

    @property
    def empty(self) -> bool:
        return not self.runs


@dataclass(frozen=True, slots=True)
class TextScanRequest:
    """One span of one file, and how many frames of it to agree on."""

    storage_key: str
    start_s: Decimal
    end_s: Decimal
    #: How many frames across the span are measured and intersected. Two would
    #: call a blink static; a hundred would call nothing static, because a
    #: caption that changes halfway through a cut is two captions. A handful is
    #: the shape of this measurement, and the policy says how many.
    frames: int

    def __post_init__(self) -> None:
        if self.frames < 2:
            raise ValueError("staying still cannot be measured in fewer than two frames")


@runtime_checkable
class TextScanner(Protocol):
    @property
    def detector_id(self) -> str: ...

    def scan(self, request: TextScanRequest) -> ProviderCall[TextScan]: ...
