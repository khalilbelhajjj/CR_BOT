"""Measuring where a frame's picture is, with the binary already required.

The default :class:`~cros.core.ports.salience.SalienceScanner`, and the reason
it is thirty lines of arithmetic rather than a dependency is worth stating
before the code.

**No model, no wheel, no download.** The obvious way to place a crop is to find
the face, and every way of doing that needs weights: OpenCV 5 no longer ships
the Haar cascades, its successor wants an ONNX file fetched at runtime, and the
alternatives are a 44MB wheel plus a model whose licence somebody has to read.
All of that would have to be in the render container, which today contains
FFmpeg and nothing else that looks at pixels.

**What is measured instead.** FFmpeg decodes the span to 64-pixel-wide
greyscale frames - two a second, a few kilobytes each - and this adds up, per
column of the frame:

* **motion**, the absolute difference from the previous frame, and
* **detail**, the absolute difference between neighbouring columns.

Both weighted, summed, and then the question that actually matters is asked
directly: *which window of the crop's own width holds the most of that?* Not the
centroid of the energy - a centroid between two speakers points at the gap
between them, which is the one place the crop must not go.

**Why this is not a worse face detector.** It is a different measurement, and on
the two kinds of footage CROS cuts it answers the same question a face detector
would. A speaker is the moving, detailed part of an otherwise still frame. A
screen recording has no face at all, and the column where the text and the
cursor are is exactly where its crop belongs. Where the two diverge - a busy
background behind a still speaker - the sample's ``share`` collapses and the
planner leaves the crop centred, which is the answer this codebase has been
giving all along.

**Numpy is not available here.** It arrives only with the transcription extra,
which the container deliberately does not install. At 64x36 a frame is 2,304
bytes and a six-second cut is twelve of them; pure Python reads that in
microseconds, and needing nothing is worth more than being fast.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from decimal import Decimal
from typing import Final

from cros.core.domain.enums import CostCategory
from cros.core.errors import ProviderError, ProviderUnavailableError
from cros.core.logging import get_logger
from cros.core.ports.salience import (
    SalienceRequest,
    SalienceSample,
    SalienceScan,
)
from cros.core.ports.storage import StorageProvider
from cros.core.ports.usage import Money, ProviderCall, Usage
from cros.core.render.layout import MotionProfile

logger = get_logger(__name__)

SCANNER_ID: Final[str] = "ffmpeg-column-energy-1"

#: How wide the decoded frames are. Small on purpose and not a compromise: the
#: answer is a fraction of the width, wanted to about a percent, and 64 columns
#: is twice the precision the dead zone in
#: :mod:`cros.core.render.framing` will ever act on. Decoding larger frames
#: would cost more and measure the same thing.
SCAN_WIDTH: Final[int] = 64
#: 16:9 at that width. The exact ratio does not matter - every measurement is
#: per column, summed down the height - but a fixed height keeps the frame size
#: constant so the raw stream can be split without parsing it.
SCAN_HEIGHT: Final[int] = 36
_FRAME_BYTES: Final[int] = SCAN_WIDTH * SCAN_HEIGHT

#: How much a moving column counts against a merely detailed one. Motion is the
#: stronger signal for a speaker and the weaker one for a screen recording,
#: where the picture is mostly still and the text is the subject - so both are
#: counted and motion is given the larger share rather than the only one.
_MOTION_WEIGHT: Final[int] = 3
_DETAIL_WEIGHT: Final[int] = 1

#: Longer than a render has any business taking to look at a few seconds. A scan
#: that hangs must not hold a clip: the caller treats a failure as "no opinion".
_TIMEOUT_S: Final[int] = 120

#: Copied out of storage in chunks, like every other media staging here.
_COPY_CHUNK_BYTES: Final[int] = 1024 * 1024


class FfmpegSalienceScanner:
    """Column energy over a span, measured with FFmpeg and counted here."""

    def __init__(
        self,
        *,
        storage: StorageProvider,
        ffmpeg_path: str = "ffmpeg",
    ) -> None:
        self._storage = storage
        self._ffmpeg = ffmpeg_path

    @property
    def detector_id(self) -> str:
        return SCANNER_ID

    def scan(self, request: SalienceRequest) -> ProviderCall[SalienceScan]:
        """Sample the span, or raise saying the picture could not be measured.

        Raising rather than returning an empty scan on failure, and the caller
        catching it, is deliberate: "there was nothing to see" and "the decoder
        would not run" are different facts, and only the first one should look
        like a scan.
        """
        started = time.monotonic()
        duration = request.end_s - request.start_s
        if duration <= 0:
            raise ProviderError(
                "A salience scan needs a span with time in it",
                scanner=SCANNER_ID,
                start_s=str(request.start_s),
                end_s=str(request.end_s),
            )

        with self._staged(request.storage_key) as source:
            raw = self._decode(request, duration, source=source)
        frames = [
            raw[offset : offset + _FRAME_BYTES]
            for offset in range(0, len(raw) - _FRAME_BYTES + 1, _FRAME_BYTES)
        ]
        window = max(1, min(SCAN_WIDTH, int(Decimal(SCAN_WIDTH) * request.window_ratio)))
        step = Decimal("1") / request.samples_per_second

        samples: list[SalienceSample] = []
        for index, frame in enumerate(frames):
            # The first frame has nothing to differ from, so it contributes
            # detail only. Skipping it entirely would lose a sample from the
            # opening of every cut, which is the part that decides the framing.
            previous = frames[index - 1] if index else None
            energy = _column_energy(frame, previous)
            centre, share = _best_window(energy, window)
            samples.append(
                SalienceSample(
                    at_s=request.start_s + step * index,
                    centre_x=centre,
                    share=share,
                )
            )

        latency_ms = int((time.monotonic() - started) * 1000)
        logger.info(
            "salience.scanned",
            storage_key=request.storage_key,
            samples=len(samples),
            # The count that says whether this scan will change anything. Zero
            # opinionated samples is a perfectly good scan of footage this
            # measurement does not suit, and it is not a warning.
            span_s=str(duration),
            latency_ms=latency_ms,
        )
        return ProviderCall(
            result=SalienceScan(
                samples=tuple(samples),
                detector_id=SCANNER_ID,
                start_s=request.start_s,
                end_s=request.end_s,
            ),
            usage=Usage(
                provider=SCANNER_ID,
                category=CostCategory.COMPUTE,
                # Local compute on hardware already paid for, like the render
                # itself. The seconds are recorded because they are what a
                # hosted vision API would bill.
                cost=Money.zero(),
                units={"scanned_seconds": Decimal(str(duration))},
                latency_ms=latency_ms,
            ),
        )

    def profile(self, request: SalienceRequest) -> ProviderCall[MotionProfile]:
        """How much every row and every column of the span moved.

        The second question this adapter answers about a picture, and it shares
        everything but the arithmetic with the first: the same decode, the same
        frames, the same "no dependency and no model". Where :meth:`scan` asks
        *where* the picture is, this asks *what it is made of* - which is the
        question that had to be asked instead, because on a recording of a video
        call every answer to the first one is a bad place to put a crop.

        Motion only, and no detail term. Detail is what made ``scan`` confident
        about a newspaper headline; a banner and a screenshotted article are
        full of detail and perfectly still, and stillness is exactly what
        distinguishes them from a video tile.
        """
        started = time.monotonic()
        duration = request.end_s - request.start_s
        if duration <= 0:
            raise ProviderError(
                "A motion profile needs a span with time in it",
                scanner=SCANNER_ID,
                start_s=str(request.start_s),
                end_s=str(request.end_s),
            )
        with self._staged(request.storage_key) as source:
            raw = self._decode(request, duration, source=source)
        frames = [
            raw[offset : offset + _FRAME_BYTES]
            for offset in range(0, len(raw) - _FRAME_BYTES + 1, _FRAME_BYTES)
        ]
        if len(frames) < 2:
            # One frame has nothing to have moved against, and a profile from a
            # single frame would be a detail profile wearing the wrong name.
            return ProviderCall(
                result=MotionProfile(rows=(), cells=()),
                usage=self._usage(duration, started),
            )

        rows = [0] * SCAN_HEIGHT
        cells = [[0] * SCAN_WIDTH for _ in range(SCAN_HEIGHT)]
        for index in range(1, len(frames)):
            now, before = frames[index], frames[index - 1]
            for y in range(SCAN_HEIGHT):
                base = y * SCAN_WIDTH
                row = rows[y]
                cell = cells[y]
                for x in range(SCAN_WIDTH):
                    moved = abs(now[base + x] - before[base + x])
                    row += moved
                    cell[x] += moved
                rows[y] = row

        logger.info(
            "salience.profiled",
            storage_key=request.storage_key,
            frames=len(frames),
            span_s=str(duration),
        )
        return ProviderCall(
            result=MotionProfile(
                rows=tuple(rows), cells=tuple(tuple(row) for row in cells)
            ),
            usage=self._usage(duration, started),
        )

    def _usage(self, duration: Decimal, started: float) -> Usage:
        return Usage(
            provider=SCANNER_ID,
            category=CostCategory.COMPUTE,
            cost=Money.zero(),
            units={"scanned_seconds": Decimal(str(duration))},
            latency_ms=int((time.monotonic() - started) * 1000),
        )

    # --- Internals ----------------------------------------------------------

    @contextmanager
    def _staged(self, storage_key: str) -> Iterator[str]:
        """The object on local disk for the length of one scan, then gone.

        Staged here rather than shared with the renderer's own copy, and the
        cost of that is one extra download per cut. It buys the property that a
        scan can fail, time out or be skipped entirely without any of it
        reaching the code that produces the clip - which is what lets the caller
        treat every failure as "no opinion" rather than as a broken render.
        """
        descriptor, path = tempfile.mkstemp(suffix=".media")
        os.close(descriptor)
        try:
            with open(path, "wb") as handle:
                shutil.copyfileobj(self._storage.get(storage_key), handle, _COPY_CHUNK_BYTES)
            yield path
        except OSError as exc:
            raise ProviderError(
                "Cannot stage media to measure the picture",
                scanner=SCANNER_ID,
                storage_key=storage_key,
                error=str(exc),
            ) from exc
        finally:
            try:
                os.unlink(path)
            except OSError:  # pragma: no cover - defensive
                logger.warning("salience.temp_file_not_removed", path=path)

    def _decode(self, request: SalienceRequest, duration: Decimal, *, source: str) -> bytes:
        """The span as raw greyscale frames, straight off FFmpeg's stdout.

        ``-ss`` before ``-i``, matching the renderer: the same seek, so the
        frames measured are the frames that will be encoded.
        """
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
            f"fps={request.samples_per_second},scale={SCAN_WIDTH}:{SCAN_HEIGHT}",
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
                "FFmpeg did not finish measuring the picture in time",
                scanner=SCANNER_ID,
                timeout_s=_TIMEOUT_S,
            ) from exc
        except OSError as exc:
            raise ProviderUnavailableError(
                "Could not start FFmpeg to measure the picture",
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
# The arithmetic
# =============================================================================


def _column_energy(frame: bytes, previous: bytes | None) -> list[int]:
    """How much each column of the frame is doing.

    Motion against the previous frame plus detail against the column beside it,
    summed down the height. Integers throughout: these are 8-bit samples being
    added, and a float would buy nothing but a rounding question.
    """
    energy = [0] * SCAN_WIDTH
    for row_start in range(0, _FRAME_BYTES, SCAN_WIDTH):
        row = frame[row_start : row_start + SCAN_WIDTH]
        if previous is not None:
            older = previous[row_start : row_start + SCAN_WIDTH]
            for column in range(SCAN_WIDTH):
                energy[column] += _MOTION_WEIGHT * abs(row[column] - older[column])
        for column in range(1, SCAN_WIDTH):
            energy[column] += _DETAIL_WEIGHT * abs(row[column] - row[column - 1])
    return energy


def _best_window(energy: list[int], window: int) -> tuple[Decimal, Decimal]:
    """The busiest window of ``window`` columns: its centre, and its share.

    **A sliding window and not a centroid**, which is the one thing to get right
    here. The centroid of two speakers at opposite edges is the gap between
    them, and a crop placed there contains neither. The busiest window of the
    crop's own width contains whichever of them is doing more, which is the
    answer to the question actually being asked.

    **The centre is the energy inside that window, not the window itself**, and
    that correction is not cosmetic. A subject narrower than the crop leaves the
    window's position under-determined - every placement that contains the
    subject holds the same energy - and taking the first of those puts the
    subject hard against the right edge of the frame. Measured on a synthetic
    shot of a patch at 80% of the width: the window answered 0.734 where the
    subject was at 0.800, which as a crop is a speaker pinned to the edge.
    Reporting the median column of the energy *within* the winning window
    answers where the subject is, and the window's job reduces to the one it is
    good at: deciding which of two busy regions the crop belongs to.

    ``share`` is stated *above an even spread*: a window covering a third of the
    frame holds a third of the energy when nothing stands out, so the excess -
    rescaled onto 0..1 - is what says the picture has an opinion. A flat frame
    scores zero rather than 0.33, and the planner reads zero as "leave the crop
    alone".
    """
    total = sum(energy)
    if total <= 0:
        return Decimal("0.5"), Decimal("0")

    running = sum(energy[:window])
    best, best_at = running, 0
    for start in range(1, SCAN_WIDTH - window + 1):
        running += energy[start + window - 1] - energy[start - 1]
        if running > best:
            best, best_at = running, start

    centre = _energy_median(energy, best_at, window)
    held = Decimal(best) / Decimal(total)
    even = Decimal(window) / Decimal(SCAN_WIDTH)
    # (held - even) / (1 - even), floored at zero: a window holding less than
    # its even share is not evidence of anything.
    excess = (held - even) / (1 - even) if even < 1 else Decimal("0")
    return centre, max(Decimal("0"), min(Decimal("1"), excess))


def _energy_median(energy: list[int], start: int, window: int) -> Decimal:
    """The column that half the window's energy lies before, as a fraction.

    A median rather than a centroid, for the reason medians are used throughout
    this feature: a centroid is pulled by a bright edge at the far side of the
    window, and a median is not. Falls back to the window's own centre when the
    window is empty, which only happens on a frame with no energy anywhere - and
    that frame's ``share`` is zero, so nothing acts on the answer.
    """
    inside = energy[start : start + window]
    half = sum(inside) / 2
    if half <= 0:
        return Decimal(start * 2 + window) / Decimal(2 * SCAN_WIDTH)
    running = 0
    for offset, value in enumerate(inside):
        running += value
        if running >= half:
            # The middle of that column, not its edge: a column is a pixel wide
            # at this resolution and half of it either way is the honest answer.
            return Decimal(2 * (start + offset) + 1) / Decimal(2 * SCAN_WIDTH)
    return Decimal(start * 2 + window) / Decimal(2 * SCAN_WIDTH)  # pragma: no cover
