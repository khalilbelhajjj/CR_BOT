"""How loud the source was, window by window (SPEC 24).

The audio half of what a punch-in needs. :mod:`cros.core.render.dynamics`
decides *whether* a rise is worth a zoom; this answers what the levels were,
and it is a separate adapter from the two that look at pixels for the reason
every adapter here is separate from its policy: what a file sounds like is a
fact, and what to do about it is a judgement.

**Not on the salience scanner.** It would have fitted there - same FFmpeg, same
bucket, same staging - and it is deliberately not, because the scanner is the
thing that gets swapped. A deployment that runs the face detector and one that
runs column energy must both be able to measure a rise in the audio, and
hanging it off whichever scanner happens to be wired would make the punch-in
depend on a choice about the picture.

**Pure Python, and that is not a compromise.** numpy arrives only with the
optional extras and the render container deliberately installs none of them, so
this counts samples the way :mod:`cros.infrastructure.video.salience_scanner`
counts pixels. The arithmetic is what makes that cheap: the decode is mono at
8kHz, so a sixty-second cut is 480,000 samples - a few hundredths of a second
of adding in CPython, against the seconds FFmpeg spends decoding it.

**8kHz, mono, and neither number is about fidelity.** What is being measured is
the envelope of a voice - whether this phrase is louder than the last one - and
that shape is intact at any sample rate above a few hundred hertz. Downsampling
in the decoder rather than here means FFmpeg does the work in C and the bytes
crossing the pipe are a twentieth of what 48kHz stereo would be.
"""

from __future__ import annotations

import math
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
from cros.core.ports.storage import StorageProvider
from cros.core.ports.usage import Money, ProviderCall, Usage
from cros.core.render.dynamics import LoudnessEnvelope

logger = get_logger(__name__)

PROBE_ID: Final[str] = "ffmpeg-rms-envelope-1"

#: Mono, 8kHz, signed 16-bit little-endian. See the module docstring: this is an
#: envelope, not a recording.
SAMPLE_RATE: Final[int] = 8000
_BYTES_PER_SAMPLE: Final[int] = 2

#: How long one level covers. Short enough to catch the attack of a phrase -
#: which is the event the punch-in is aimed at - and long enough that a single
#: glottal pulse is not a "rise". Five levels a second.
WINDOW_S: Final[Decimal] = Decimal("0.200")

#: What a window of digital silence is reported as. Real silence is negative
#: infinity in dBFS and no arithmetic downstream survives that, so it is floored
#: here rather than in four places that would each have to remember to.
SILENCE_DBFS: Final[Decimal] = Decimal("-90")

#: Full scale for 16-bit samples.
_FULL_SCALE: Final[float] = 32768.0

_TIMEOUT_S: Final[int] = 300
_COPY_CHUNK_BYTES: Final[int] = 1024 * 1024


class FfmpegLoudnessProbe:
    """The RMS of every window of a span, measured with FFmpeg and counted here."""

    def __init__(self, *, storage: StorageProvider, ffmpeg_path: str = "ffmpeg") -> None:
        self._storage = storage
        self._ffmpeg = ffmpeg_path

    @property
    def probe_id(self) -> str:
        return PROBE_ID

    def envelope(
        self, storage_key: str, *, start_s: Decimal, end_s: Decimal
    ) -> ProviderCall[LoudnessEnvelope]:
        """Measure the span, or raise saying the audio could not be read.

        Raising rather than returning an empty envelope, exactly as the
        salience scanners do: "this cut is silent" and "the decoder would not
        run" are different facts and only the first one is a measurement. The
        caller treats both as "no punch", but only one of them is worth a line
        in the log.

        The returned envelope is on the **source's** clock, like everything
        that leaves a provider here - ``plan_zoom`` does the rebasing onto the
        cut, because it is the thing that knows what a cut is.
        """
        started = time.monotonic()
        duration = end_s - start_s
        if duration <= 0:
            raise ProviderError(
                "A loudness envelope needs a span with time in it",
                probe=PROBE_ID,
                start_s=str(start_s),
                end_s=str(end_s),
            )

        with self._staged(storage_key) as source:
            raw = self._decode(source, start_s=start_s, duration=duration)

        levels = _rms_windows(raw)
        latency_ms = int((time.monotonic() - started) * 1000)
        logger.info(
            "loudness.measured",
            storage_key=storage_key,
            windows=len(levels),
            span_s=str(duration),
            latency_ms=latency_ms,
        )
        return ProviderCall(
            result=LoudnessEnvelope(levels=levels, start_s=start_s, window_s=WINDOW_S),
            usage=Usage(
                provider=PROBE_ID,
                category=CostCategory.COMPUTE,
                # Local compute on hardware already paid for, like the render
                # itself. The seconds are recorded because they are what a
                # hosted audio API would bill.
                cost=Money.zero(),
                units={"measured_seconds": Decimal(str(duration))},
                latency_ms=latency_ms,
            ),
        )

    # --- Internals ----------------------------------------------------------

    @contextmanager
    def _staged(self, storage_key: str) -> Iterator[str]:
        """The object on local disk for the length of one measurement, then gone.

        Staged rather than shared with the renderer's copy, for the reason the
        salience scanner stages its own: a measurement that can fail, time out
        or be skipped must not be able to reach the code that produces the
        clip.
        """
        descriptor, path = tempfile.mkstemp(suffix=".media")
        os.close(descriptor)
        try:
            with open(path, "wb") as handle:
                shutil.copyfileobj(self._storage.get(storage_key), handle, _COPY_CHUNK_BYTES)
            yield path
        except OSError as exc:
            raise ProviderError(
                "Cannot stage media to measure the audio",
                probe=PROBE_ID,
                storage_key=storage_key,
                error=str(exc),
            ) from exc
        finally:
            try:
                os.unlink(path)
            except OSError:  # pragma: no cover - defensive
                logger.warning("loudness.temp_file_not_removed", path=path)

    def _decode(self, source: str, *, start_s: Decimal, duration: Decimal) -> bytes:
        """The span as raw mono samples, straight off FFmpeg's stdout.

        ``-ss`` before ``-i``, matching the renderer and the scanner: the same
        seek, so the audio measured is the audio that will be encoded. A file
        with no audio track is not an error here - ``-an``-shaped footage is a
        real thing to cut - so the empty result is left to the caller, which
        reads it as an envelope with no windows and plans no punch.
        """
        argv = [
            self._ffmpeg,
            "-v",
            "error",
            "-ss",
            str(start_s),
            "-t",
            str(duration),
            "-i",
            source,
            "-vn",
            "-ac",
            "1",
            "-ar",
            str(SAMPLE_RATE),
            "-f",
            "s16le",
            "-acodec",
            "pcm_s16le",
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
                "FFmpeg did not finish measuring the audio in time",
                probe=PROBE_ID,
                timeout_s=_TIMEOUT_S,
            ) from exc
        except OSError as exc:
            raise ProviderUnavailableError(
                "Could not start FFmpeg to measure the audio",
                probe=PROBE_ID,
                error=str(exc),
            ) from exc

        if completed.returncode != 0:
            raise ProviderError(
                "FFmpeg could not decode the span's audio",
                probe=PROBE_ID,
                stderr=completed.stderr.decode("utf-8", "replace")[-400:],
            )
        return completed.stdout


# =============================================================================
# The arithmetic
# =============================================================================


def _rms_windows(raw: bytes) -> tuple[Decimal, ...]:
    """One RMS level per window, in dBFS, in time order.

    **RMS and not peak.** A peak is one sample and one sample is a click, a
    plosive or a chair; a punch-in placed on a chair is worse than no punch-in.
    RMS over a fifth of a second is the energy of a syllable, which is the thing
    a listener actually hears as "louder".

    The last, partial window is dropped rather than measured. A window holding
    thirty milliseconds is not comparable with one holding two hundred, and the
    whole measurement is a comparison.
    """
    per_window = int(SAMPLE_RATE * WINDOW_S) * _BYTES_PER_SAMPLE
    if per_window <= 0 or len(raw) < per_window:
        return ()

    levels: list[Decimal] = []
    for offset in range(0, len(raw) - per_window + 1, per_window):
        total = 0
        for index in range(0, per_window, _BYTES_PER_SAMPLE):
            # Signed 16-bit little-endian, unpacked by hand. ``struct`` or
            # ``array`` would be faster and both would allocate a second copy of
            # every window; at 1,600 samples a window the difference is noise
            # against the decode that produced them.
            sample = raw[offset + index] | (raw[offset + index + 1] << 8)
            if sample >= 0x8000:
                sample -= 0x10000
            total += sample * sample
        levels.append(_dbfs(math.sqrt(total / (per_window // _BYTES_PER_SAMPLE))))
    return tuple(levels)


def _dbfs(rms: float) -> Decimal:
    """One RMS magnitude as dBFS, floored at :data:`SILENCE_DBFS`.

    Quantised to a tenth of a decibel: the thresholds downstream are whole
    decibels, and an unquantised value would carry twenty-eight significant
    figures into every log line and audit record that quotes it.
    """
    if rms <= 0:
        return SILENCE_DBFS
    value = Decimal(str(20 * math.log10(rms / _FULL_SCALE))).quantize(Decimal("0.1"))
    return max(SILENCE_DBFS, value)
