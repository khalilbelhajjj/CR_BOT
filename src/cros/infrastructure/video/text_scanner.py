"""Finding the words already burned into the picture (SPEC 24).

The measurement behind :mod:`cros.core.render.textguard`, and the thing whose
absence made that module a rule with nothing to apply it to.

**No OCR, and that is a decision rather than a shortcut.** Reading the words
would mean a second model, a download, a language and a licence, and the
question being asked does not need any of it: the guard wants to know whether a
crop edge would land in the middle of a line, which is answered by *where* the
line is. So this measures the one thing that separates burned-in text from
everything else in a frame and can be had from the pixels alone - still,
stroke-like, similarly-sized detail arranged in a row.

**Three filters, and each one exists because of what it rejects.**

- **Still.** Every sampled frame is thresholded and the masks are intersected,
  so only what did not move survives. This is what makes a speaker not-text: a
  face is dense high-frequency detail, and it is in a different place in every
  frame. It is also what correctly rejects a scrolling ticker, which the crop
  may cut through because it was leaving anyway.
- **Line-shaped.** What survives is closed horizontally, so the letters of a
  word join into one shape, and only shapes the height of a line of type are
  kept. A door frame and a table edge are taller than that; compression noise
  is smaller.
- **Wider than tall.** A word is. This is what rejects the vertical detail of
  a static shot - a bookshelf, a window mullion, a lamp stand - which survives
  the first filter perfectly, because it is exactly as still as a caption.

**What it will still get wrong, said plainly.** A row of static, evenly-spaced,
line-height horizontal detail is a caption as far as this is concerned, whether
or not it is one, and no measurement without a language model can say
otherwise. The cost is bounded by what the guard does with it: a slide nobody
can see, or - only when nothing else fits - a zoom cap that is disclosed on the
plan as a factor with the loss it prevented. A false *negative* costs exactly
what CROS shipped before this existed, which is why every threshold here is set
to find nothing when it is unsure.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from decimal import Decimal
from typing import Any, Final

from cros.core.domain.enums import CostCategory
from cros.core.errors import ProviderError, ProviderUnavailableError
from cros.core.logging import get_logger
from cros.core.ports.storage import StorageProvider
from cros.core.ports.textscan import TextScan, TextScanRequest
from cros.core.ports.usage import Money, ProviderCall, Usage
from cros.core.render.textguard import TextRun

logger = get_logger(__name__)

SCANNER_ID: Final[str] = "morph-static-text-1"

#: The frame the measurement sees. Fixed rather than following the source's
#: aspect, exactly as the face detector's is: the runs that come out are
#: fractions of the width, and a fraction of the width is unchanged by a
#: vertical squash. Everything below that could be fooled by that squash is
#: expressed against the scan frame's own height rather than against an
#: absolute number of pixels.
SCAN_WIDTH: Final[int] = 640
SCAN_HEIGHT: Final[int] = 360

#: Below this, the gradient image is texture rather than strokes. Otsu alone
#: would happily split the noise of a flat grey frame into "ink" and "paper"
#: and report a wall as a sentence, because Otsu always finds a threshold.
_GRADIENT_FLOOR: Final[int] = 40

#: How far apart, in scan pixels, two strokes are joined into one shape. Wide
#: enough to close the gap between two letters and the counter inside an O -
#: which is a separate component and, left alone, splits every word it is in -
#: and narrow enough not to bridge the space between two words. Horizontal
#: only: closing vertically would weld a caption to the shot above it.
_CLOSE_PX: Final[int] = 9

#: A line of type is at least this tall and at most this tall, as fractions of
#: the scan frame's height. The floor is where a burned caption stops being
#: legible on a phone anyway; the ceiling is where a shape stops being a line
#: of words and starts being a door frame.
_MIN_LINE_HEIGHT: Final[float] = 0.012
_MAX_LINE_HEIGHT: Final[float] = 0.25

#: And at least this wide, as a fraction of the width, before it is a shape at
#: all rather than a speck of surviving noise.
_MIN_SHAPE_WIDTH: Final[float] = 0.004

#: Wider than tall, by this much. The filter that rejects the vertical detail
#: of a locked-off shot, which is as still as any caption and is not one.
_MIN_ASPECT: Final[float] = 1.0

#: How much two shapes' vertical extents must overlap to be on one line, as a
#: fraction of the shorter one. Generous, because a word with a descender and
#: one without sit at different tops on the same baseline.
_BAND_OVERLAP: Final[float] = 0.35

#: How far apart, as a fraction of the width, two shapes on one line may be and
#: still be the same run. Wider than a word space and narrower than the gap
#: between a lower third and a logo on the far side of the frame.
_MAX_WORD_GAP: Final[float] = 0.06

#: Narrower than this and a run is not worth guarding. Two things at once: a
#: crop edge through a one-word corner label is not the defect anybody reported,
#: and every run that survives costs the guard a position it may not use. It is
#: also what clears up after a scrolling ticker, where intersecting the frames
#: leaves a fragment wherever two positions of the same stroke happened to
#: coincide - the ticker itself is gone, and what is left is 4% of a width.
_MIN_RUN_WIDTH: Final[Decimal] = Decimal("0.05")

_TIMEOUT_S: Final[int] = 120
_COPY_CHUNK_BYTES: Final[int] = 1024 * 1024


class MorphologyTextScanner:
    """Where a span holds still, character-sized detail in a row."""

    def __init__(self, *, storage: StorageProvider, ffmpeg_path: str = "ffmpeg") -> None:
        self._storage = storage
        self._ffmpeg = ffmpeg_path

    @property
    def detector_id(self) -> str:
        return SCANNER_ID

    def preflight(self) -> None:
        """Import OpenCV now, or raise saying why this cannot be used.

        At wiring time for the same reason the face detector's is: a missing
        extra should be a line in the start-up log, not a warning buried in a
        worker halfway through somebody's render.
        """
        _cv2()
        _numpy()

    def scan(self, request: TextScanRequest) -> ProviderCall[TextScan]:
        """Measure the span, or raise saying the picture could not be read.

        Raising rather than returning an empty scan, as both scanners beside it
        do: "there was no text in shot" and "FFmpeg would not decode this" are
        different facts, and only the first one is a measurement.
        """
        started = time.monotonic()
        duration = request.end_s - request.start_s
        if duration <= 0:
            raise ProviderError(
                "A text scan needs a span with time in it",
                scanner=SCANNER_ID,
                start_s=str(request.start_s),
                end_s=str(request.end_s),
            )

        numpy = _numpy()
        with self._staged(request.storage_key) as source:
            raw = self._decode(request, duration, source=source)

        stride = SCAN_WIDTH * SCAN_HEIGHT
        count = len(raw) // stride
        if count < 2:
            raise ProviderError(
                "FFmpeg returned too few frames to tell what was standing still",
                scanner=SCANNER_ID,
                storage_key=request.storage_key,
                frames=count,
            )
        frames = numpy.frombuffer(raw[: count * stride], dtype=numpy.uint8).reshape(
            count, SCAN_HEIGHT, SCAN_WIDTH
        )

        runs = find_runs(frames)
        latency_ms = int((time.monotonic() - started) * 1000)
        logger.info(
            "textscan.measured",
            storage_key=request.storage_key,
            frames=count,
            runs=len(runs),
            widest=str(max((run.right - run.left for run in runs), default=Decimal(0))),
            span_s=str(duration),
            latency_ms=latency_ms,
        )
        return ProviderCall(
            result=TextScan(
                runs=runs,
                detector_id=SCANNER_ID,
                start_s=request.start_s,
                end_s=request.end_s,
            ),
            usage=Usage(
                provider=SCANNER_ID,
                category=CostCategory.COMPUTE,
                cost=Money.zero(),
                units={"scanned_seconds": Decimal(str(duration))},
                latency_ms=latency_ms,
            ),
        )

    # --- Internals ----------------------------------------------------------

    @contextmanager
    def _staged(self, storage_key: str) -> Iterator[str]:
        descriptor, path = tempfile.mkstemp(suffix=".media")
        os.close(descriptor)
        try:
            with open(path, "wb") as handle:
                shutil.copyfileobj(self._storage.get(storage_key), handle, _COPY_CHUNK_BYTES)
            yield path
        except OSError as exc:
            raise ProviderError(
                "Cannot stage media to look for text in it",
                scanner=SCANNER_ID,
                storage_key=storage_key,
                error=str(exc),
            ) from exc
        finally:
            try:
                os.unlink(path)
            except OSError:  # pragma: no cover - defensive
                logger.warning("textscan.temp_file_not_removed", path=path)

    def _decode(self, request: TextScanRequest, duration: Decimal, *, source: str) -> bytes:
        """The span as a handful of grey frames, evenly spread across it.

        Grey rather than BGR: nothing here is a colour question, and a third of
        the bytes is a third of the copy. The rate is derived from the span so
        that the frames are spread over the whole of it - sampling the first
        second would call a caption static because it had not changed *yet*.
        """
        fps = Decimal(request.frames) / duration
        argv = [
            self._ffmpeg,
            "-v",
            "error",
            "-ss",
            str(request.start_s),
            "-t",
            str(duration),
            "-i",
            source,
            "-vf",
            f"fps={fps},scale={SCAN_WIDTH}:{SCAN_HEIGHT}",
            "-pix_fmt",
            "gray",
            "-f",
            "rawvideo",
            "-",
        ]
        try:
            completed = subprocess.run(  # noqa: S603 - argv is a list, never a shell string
                argv,
                capture_output=True,
                timeout=_TIMEOUT_S,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise ProviderError(
                "FFmpeg did not finish decoding the span in time",
                scanner=SCANNER_ID,
                timeout_s=_TIMEOUT_S,
            ) from exc
        except OSError as exc:
            raise ProviderUnavailableError(
                "Could not start FFmpeg to look for text",
                scanner=SCANNER_ID,
                error=str(exc),
            ) from exc
        if completed.returncode != 0:
            raise ProviderError(
                "FFmpeg could not decode the span",
                scanner=SCANNER_ID,
                storage_key=request.storage_key,
                stderr=completed.stderr.decode("utf-8", "replace")[-400:],
            )
        return completed.stdout


# =============================================================================
# The measurement itself
# =============================================================================


def find_runs(frames: Any) -> tuple[TextRun, ...]:
    """The runs of still text in a stack of grey frames, left to right.

    Separate from the class and taking an array rather than a request, because
    this is the part with judgement in it and it has to be testable against
    frames somebody drew on purpose - which is the only way to know that a face
    is rejected and a lower third is not.
    """
    cv2, numpy = _cv2(), _numpy()
    if len(frames) < 2:
        return ()

    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3))
    still: Any | None = None
    for frame in frames:
        gradient = cv2.morphologyEx(frame, cv2.MORPH_GRADIENT, kernel)
        # Otsu *and* a floor. Otsu always answers, including on a frame with
        # nothing in it, so the floor is what makes "no strokes here" sayable.
        level, mask = cv2.threshold(gradient, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        if level < _GRADIENT_FLOOR:
            return ()
        still = mask if still is None else cv2.bitwise_and(still, mask)

    if still is None or not bool(numpy.any(still)):
        return ()

    # Closed *before* the shapes are found, not after. A letter is several
    # strokes and an O is a stroke with a hole in it; finding components first
    # measures the parts of letters, which is why the external contours below
    # are taken of the closed mask rather than of the raw one.
    joined = cv2.morphologyEx(
        still,
        cv2.MORPH_CLOSE,
        cv2.getStructuringElement(cv2.MORPH_RECT, (_CLOSE_PX, 1)),
    )
    height, width = joined.shape[:2]
    contours, _hierarchy = cv2.findContours(joined, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

    words: list[_Shape] = []
    for contour in contours:
        left, top, shape_width, shape_height = (int(value) for value in cv2.boundingRect(contour))
        if not _MIN_LINE_HEIGHT * height <= shape_height <= _MAX_LINE_HEIGHT * height:
            continue
        if shape_width < _MIN_SHAPE_WIDTH * width:
            continue
        if shape_width < _MIN_ASPECT * shape_height:
            continue
        words.append(_Shape(left=left, top=top, width=shape_width, height=shape_height))
    return _runs_of(words, width=width)


class _Shape:
    """One closed piece of still stroke - a word, usually - in scan pixels."""

    __slots__ = ("height", "left", "top", "width")

    def __init__(self, *, left: int, top: int, width: int, height: int) -> None:
        self.left, self.top, self.width, self.height = left, top, width, height

    @property
    def right(self) -> int:
        return self.left + self.width

    @property
    def bottom(self) -> int:
        return self.top + self.height


def _runs_of(words: Sequence[_Shape], *, width: int) -> tuple[TextRun, ...]:
    """Group shapes into lines, lines into runs, and drop what is too small.

    A line is shapes that overlap vertically; a run is a stretch of one line
    with no wide gap in it. Merged across lines at the end, because two stacked
    lines of a caption are one thing the crop must not cut through and a
    position clear of one but not the other is not clear.
    """
    runs: list[tuple[int, int]] = []
    for line in _lines(words):
        for group in _groups(line, gap=_MAX_WORD_GAP * width):
            runs.append((min(shape.left for shape in group), max(shape.right for shape in group)))

    merged: list[tuple[int, int]] = []
    for left, right in sorted(runs):
        if merged and left <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], right))
        else:
            merged.append((left, right))

    out: list[TextRun] = []
    for left, right in merged:
        run = TextRun(left=_fraction(left, width), right=_fraction(right, width))
        if run.right - run.left >= _MIN_RUN_WIDTH:
            out.append(run)
    return tuple(out)


def _lines(words: Sequence[_Shape]) -> list[list[_Shape]]:
    """Shapes gathered onto shared baselines, top of the frame first."""
    lines: list[list[_Shape]] = []
    for shape in sorted(words, key=lambda item: (item.top, item.left)):
        for line in lines:
            if any(_overlaps(shape, other) for other in line):
                line.append(shape)
                break
        else:
            lines.append([shape])
    return lines


def _overlaps(one: _Shape, other: _Shape) -> bool:
    shared = min(one.bottom, other.bottom) - max(one.top, other.top)
    shortest = min(one.height, other.height)
    return shortest > 0 and shared / shortest >= _BAND_OVERLAP


def _groups(line: Sequence[_Shape], *, gap: float) -> list[list[_Shape]]:
    """One line split wherever the words stop being near each other."""
    groups: list[list[_Shape]] = []
    for shape in sorted(line, key=lambda item: item.left):
        if groups and shape.left - groups[-1][-1].right <= gap:
            groups[-1].append(shape)
        else:
            groups.append([shape])
    return groups


def _fraction(pixels: int, width: int) -> Decimal:
    """A pixel column as a fraction of the width, clamped into the frame."""
    value = Decimal(pixels) / Decimal(width)
    return min(Decimal("1"), max(Decimal("0"), value)).quantize(Decimal("0.0001"))


def _cv2() -> Any:
    try:
        import cv2
    except ImportError as exc:  # pragma: no cover - exercised by the extra being absent
        raise ProviderUnavailableError(
            "opencv-python-headless is not installed; install the 'vision' extra",
            scanner=SCANNER_ID,
        ) from exc
    return cv2


def _numpy() -> Any:
    try:
        import numpy
    except ImportError as exc:  # pragma: no cover
        raise ProviderUnavailableError(
            "numpy is not installed; install the 'vision' extra",
            scanner=SCANNER_ID,
        ) from exc
    return numpy
