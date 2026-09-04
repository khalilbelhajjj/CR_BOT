"""Reading the composition of a frame that already has one (SPEC 24).

**Cropping is the wrong verb for footage that was already edited.** A recording
of a video call is not a camera shot - it is a composed frame: a b-roll strip
along the top, two participants side by side in the middle, a sponsor banner
across the bottom. A 9:16 crop out of that keeps 29% of the width and lands
wherever it lands, which on the operator's own footage was a pot plant, a blank
wall and a newspaper headline. There is no good place to put that crop, because
the question is wrong.

The right question is what the frame is *made of*, and for the format that
matters - two people talking - the answer composes a vertical clip that fills
it: **stack the two of them.** Each participant becomes half of a 9:16 frame at
full width, which is 100% of the screen holding two faces instead of 29% of it
holding part of one.

**Detected, never configured.** A template that stated the band and the seam
would describe one recording, and the same campaign's next file has the banner
somewhere else. What is measured instead is motion: a video tile moves, and a
banner, a b-roll strip and a screenshotted article do not. Three numbers come
out of that, and each one rejects a case the others let through - see
:func:`detect_tiles`, where the thresholds are written beside the measurements
that chose them.

**It declines, and declining is most of the work.** The same recording cuts to a
full-frame news article several times a minute, and stacking the two halves of
an article produces two unreadable columns. A span that is not a two-shot gets
``None`` here and is reframed the way it always was.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

#: The band of *moving* rows has to be a middle-sized part of the frame.
#:
#: Measured on the operator's footage: a two-shot gives 0.39 and 0.50 of the
#: height. The two failures give 1.00 - falling-money b-roll animating the whole
#: frame - and 0.11, a small inset video on an otherwise still article. Both are
#: outside, and neither is a case a seam test would have caught.
MIN_BAND: Decimal = Decimal("0.30")
MAX_BAND: Decimal = Decimal("0.75")

#: Two tiles meet near the middle. 0.53 on both real two-shots; the article with
#: an inset put its quietest column at 0.31.
MIN_SEAM: Decimal = Decimal("0.42")
MAX_SEAM: Decimal = Decimal("0.58")

#: How much quieter the seam is than the busiest column. Two tiles have a real
#: gap between them: 0.96 and 0.99 measured. A single picture with no seam in it
#: gave 0.60.
MIN_GUTTER: Decimal = Decimal("0.85")

#: How evenly the motion falls either side of the seam. Two people in
#: conversation take turns, so a short window can be lopsided - 0.55 and 0.59
#: measured, and 0.43 on a passage where one of them was doing all the talking.
#: The bar is therefore low, and it is here for the case where "both halves
#: move" is false outright: an article with a video in one corner scored 0.30.
MIN_BALANCE: Decimal = Decimal("0.25")


@dataclass(frozen=True, slots=True)
class TileBand:
    """Where two side-by-side tiles live inside a source frame.

    Fractions of the source, never pixels, for the reason every other geometry
    in this layer is a ratio: the same recording arrives at 1920x982 today and
    1280x654 when somebody re-exports it, and a band in pixels would silently
    become a band across the wrong part of the picture.
    """

    top: Decimal
    bottom: Decimal
    #: Where the two tiles meet, as a fraction of the width.
    seam: Decimal

    def __post_init__(self) -> None:
        if not 0 <= self.top < self.bottom <= 1:
            raise ValueError(f"a band runs down the frame, got {self.top}..{self.bottom}")
        if not 0 < self.seam < 1:
            raise ValueError(f"a seam is inside the frame, got {self.seam}")

    @property
    def height(self) -> Decimal:
        return self.bottom - self.top

    def payload(self) -> dict[str, str]:
        return {"top": str(self.top), "bottom": str(self.bottom), "seam": str(self.seam)}

    @classmethod
    def from_payload(cls, payload: dict[str, str]) -> TileBand:
        return cls(
            top=Decimal(str(payload["top"])),
            bottom=Decimal(str(payload["bottom"])),
            seam=Decimal(str(payload["seam"])),
        )


@dataclass(frozen=True, slots=True)
class MotionProfile:
    """How much each row and each column of a span moved.

    The measurement, separated from the judgement, for the reason everything in
    this layer is: what the pixels did is a fact about a file and what to make
    of it is a rule that has to be arguable and testable without one.
    """

    rows: tuple[int, ...]
    #: Motion per column, per row - so a column can be totalled inside a band
    #: rather than across the whole frame, which is what makes the seam visible
    #: at all. A banner spanning the full width would otherwise fill the gap.
    cells: tuple[tuple[int, ...], ...]

    @property
    def width(self) -> int:
        return len(self.cells[0]) if self.cells else 0

    @property
    def height(self) -> int:
        return len(self.rows)


def detect_tiles(profile: MotionProfile) -> TileBand | None:
    """Two tiles side by side, or ``None`` - which is the common answer.

    ``None`` for a single camera, for a screen share, for a full-frame article,
    for a still, and for anything this has not seen. The caller reframes those
    the way it always did, so being unsure costs nothing and being wrong costs a
    clip nobody can watch.
    """
    if profile.height == 0 or profile.width == 0:
        return None

    peak = max(profile.rows) or 0
    if peak == 0:
        return None
    # The moving band, as one run from the first moving row to the last. Not the
    # longest run: a video tile has still moments inside it - a speaker holding
    # position for half a second - and a band broken at every one of those is a
    # band nobody can crop to.
    live = [y for y, value in enumerate(profile.rows) if value > peak * 0.35]
    if not live:
        return None
    top, bottom = min(live), max(live) + 1

    band = Decimal(bottom - top) / Decimal(profile.height)
    if not MIN_BAND <= band <= MAX_BAND:
        return None

    columns = [
        sum(profile.cells[y][x] for y in range(top, bottom)) for x in range(profile.width)
    ]
    total = sum(columns)
    busiest = max(columns)
    if total == 0 or busiest == 0:
        return None

    # The seam is the quietest column of the middle third. Searching the whole
    # width would find the edge of the frame, which is quiet on every video ever
    # shot and is not a seam.
    low, high = profile.width // 3, 2 * profile.width // 3
    seam = min(range(low, high), key=lambda x: columns[x])

    gutter = 1 - Decimal(columns[seam]) / Decimal(busiest)
    if gutter < MIN_GUTTER:
        return None

    left = Decimal(sum(columns[:seam])) / Decimal(total)
    if 1 - abs(left - Decimal("0.5")) * 2 < MIN_BALANCE:
        return None

    seam_x = Decimal(seam) / Decimal(profile.width)
    if not MIN_SEAM <= seam_x <= MAX_SEAM:
        return None

    return TileBand(
        top=Decimal(top) / Decimal(profile.height),
        bottom=Decimal(bottom) / Decimal(profile.height),
        seam=seam_x,
    )
