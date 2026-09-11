"""Measuring where the *speaker* is, with a model that says so (SPEC 24).

The second :class:`~cros.core.ports.salience.SalienceScanner`, and it exists
because the first one answers a different question well and this question
badly.

**What went wrong with column energy.** ``FfmpegSalienceScanner`` measures
where the picture is busiest, which is the same place the speaker is *only* on
footage that is one person talking to a camera. On the operator's own material
- a produced interview with screen-shared articles, b-roll and cutaways - it
had a confident opinion on almost every frame and it was the wrong one: the
newspaper headline, the pot plant, the moving arm. That is why
``follow_picture`` ships off. The measurement was not broken; it was a proxy,
and the proxy failed silently, which is the expensive kind.

**What is measured here instead.** Faces, by a model, and then *which of those
faces is speaking*, by the only signal available without a second model: how
much the mouth region moves. A face that is present but still loses to a face
that is talking, and the crop follows the one talking. Where no face is found
at all the sample's ``share`` is zero and :mod:`cros.core.render.framing`
leaves the crop centred - the same decline the column scanner already relies
on, reached honestly rather than by accident.

**Two sample rates, and this is the part that is easy to get wrong.** Lips move
at roughly four to eight times a second. Sampling the picture twice a second -
which is all the *framing* needs, because the crop moves slowly by design -
aliases that signal into noise, and a mouth-motion detector fed two frames a
second reports whichever speaker happened to blink. So the decode runs at
``samples_per_second * _MOTION_OVERSAMPLE`` and detection runs on every
``_MOTION_OVERSAMPLE``-th frame: faces are found twice a second, mouths are
watched ten times a second against the last known box, and only the framing
rate leaves this module.

**Why OpenCV and not raw onnxruntime.** YuNet's ONNX file is 232KB and the
runtime is already a transitive dependency of ``faster-whisper``, so the
tempting answer is to load it directly and skip the wheel. Its raw outputs are
per-stride classification, objectness, box and keypoint tensors that have to be
decoded against generated priors by hand, and a prior grid that is subtly wrong
produces boxes that are plausible, off by a little, and wrong in a way no test
without real footage would catch. ``cv2.FaceDetectorYN`` is that decoding,
already written and already exercised. ``opencv-python-headless`` is about
35MB in an image that already carries FFmpeg, and it buys a detector whose
failure mode is "no face" rather than "a face somewhere else".

**It is optional, and an install without it is not broken.** Like
``faster-whisper``, the imports are deferred and their absence raises
:class:`ProviderUnavailableError` at the one step that needs them - which the
caller in ``clip_tasks`` already treats as "no opinion", so a worker without
the extra renders exactly the clips it rendered before.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Final

from cros.core.domain.enums import CostCategory
from cros.core.errors import ProviderError, ProviderUnavailableError
from cros.core.logging import get_logger
from cros.core.ports.salience import SalienceRequest, SalienceSample, SalienceScan
from cros.core.ports.storage import StorageProvider
from cros.core.ports.usage import Money, ProviderCall, Usage

logger = get_logger(__name__)

SCANNER_ID: Final[str] = "yunet-active-speaker-1"

#: The frame the detector sees. Wide enough that a face occupying a tenth of a
#: 16:9 shot is still 51 pixels across - YuNet's floor is around 10 - and small
#: enough that a minute of footage is a few tens of megabytes of raw frames.
DETECT_WIDTH: Final[int] = 512
DETECT_HEIGHT: Final[int] = 288

#: How many decoded frames there are per emitted sample. See the module
#: docstring: the framing rate is not a speech rate, and this is the gap.
_MOTION_OVERSAMPLE: Final[int] = 5

#: The mouth patch is resampled to this before two frames are compared, so a
#: near face and a far one are measured on the same footing. Small on purpose:
#: what is wanted is "did this open and close", not a lip reading.
_MOUTH_GRID: Final[tuple[int, int]] = (16, 12)

#: Below this a detection is not a face. YuNet's own default is 0.9 and this is
#: deliberately looser: a missed speaker costs a centred crop, a false face
#: costs a crop on a poster - and the false one is filtered again by whether it
#: ever moves its mouth.
_SCORE_THRESHOLD: Final[float] = 0.75
_NMS_THRESHOLD: Final[float] = 0.30
_TOP_K: Final[int] = 12

#: How far, as a fraction of the frame width, a face may move between two
#: detections and still be the same person. At two detections a second a
#: speaker who has crossed more of the frame than this is a different track,
#: which is the correct reading of a cut.
_TRACK_TOLERANCE: Final[float] = 0.12
#: How many consecutive detections a track may be missing before it is closed.
_TRACK_PATIENCE: Final[int] = 3

#: Mouth motion below this is a still face - compression noise, a head turn -
#: rather than speech. Measured as mean absolute difference of the normalised
#: patch, on 0..255.
_SILENCE_FLOOR: Final[float] = 2.0

_TIMEOUT_S: Final[int] = 300
_COPY_CHUNK_BYTES: Final[int] = 1024 * 1024

#: Where the weights are. An env var rather than a download: a render worker
#: that fetches a model on first use is a render worker that fails the first
#: clip after every deploy, and one that fails it differently behind a proxy.
_MODEL_ENV: Final[str] = "CROS_YUNET_MODEL_PATH"


@dataclass
class _Track:
    """One face across time, and how much its mouth has been moving."""

    track_id: int
    #: ``(x, y, w, h)`` in detector pixels, most recent detection.
    box: tuple[float, float, float, float]
    #: ``(cx, cy, half_w, half_h)`` of the mouth patch, in detector pixels.
    mouth: tuple[float, float, float, float]
    score: float
    missing: int = 0
    #: The previous mouth patch, resampled and mean-removed, or ``None`` on the
    #: first frame of the track - which contributes no motion rather than a
    #: motion of "everything", and that distinction is why this is an option.
    previous_patch: list[float] | None = None
    #: Mouth motion since the last emitted sample, one entry per decoded frame.
    motion: list[float] = field(default_factory=list)

    @property
    def centre_x(self) -> float:
        return (self.box[0] + self.box[2] / 2) / DETECT_WIDTH


class YuNetSalienceScanner:
    """Where the speaking face is, sampled across a span."""

    def __init__(
        self,
        *,
        storage: StorageProvider,
        ffmpeg_path: str = "ffmpeg",
        model_path: str | None = None,
    ) -> None:
        self._storage = storage
        self._ffmpeg = ffmpeg_path
        self._model_path = model_path or os.environ.get(_MODEL_ENV, "")
        self._detector: Any | None = None

    @property
    def detector_id(self) -> str:
        return SCANNER_ID

    def preflight(self) -> None:
        """Load the model now, or raise saying why it cannot be used.

        Called at wiring time so a missing weights file, a missing OpenCV or an
        unreadable model is a start-up log line rather than a warning buried in
        a worker log halfway through a render. It is the same work the first
        scan would do, so paying for it here costs nothing twice.
        """
        self._load_detector()

    def scan(self, request: SalienceRequest) -> ProviderCall[SalienceScan]:
        """Sample the span, or raise saying the picture could not be measured.

        Raising rather than returning an empty scan, exactly as the column
        scanner does and for the same reason: "there was nobody in shot" and
        "the model would not load" are different facts and only the first is a
        scan.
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

        numpy = _numpy()
        detector = self._load_detector()
        decode_fps = request.samples_per_second * _MOTION_OVERSAMPLE

        with self._staged(request.storage_key) as source:
            raw = self._decode(request, duration, source=source, fps=decode_fps)

        stride = DETECT_WIDTH * DETECT_HEIGHT * 3
        count = len(raw) // stride
        if count == 0:
            raise ProviderError(
                "FFmpeg returned no frames to measure",
                scanner=SCANNER_ID,
                storage_key=request.storage_key,
            )

        frames = numpy.frombuffer(raw[: count * stride], dtype=numpy.uint8).reshape(
            count, DETECT_HEIGHT, DETECT_WIDTH, 3
        )

        tracks: list[_Track] = []
        next_id = 0
        samples: list[SalienceSample] = []
        step = Decimal("1") / request.samples_per_second

        for index in range(count):
            frame = frames[index]
            # Luma only, and the ITU coefficients rather than a plain mean: a
            # red-lit face and a blue-lit one should not read as motion.
            grey = (
                frame[:, :, 2].astype(numpy.float32) * 0.299
                + frame[:, :, 1].astype(numpy.float32) * 0.587
                + frame[:, :, 0].astype(numpy.float32) * 0.114
            )

            if index % _MOTION_OVERSAMPLE == 0:
                faces = _detect(detector, frame)
                next_id = _match(tracks, faces, next_id)

            for track in tracks:
                patch = _mouth_patch(grey, track.mouth, numpy)
                if patch is not None and track.previous_patch is not None:
                    track.motion.append(_mean_abs_diff(patch, track.previous_patch))
                if patch is not None:
                    track.previous_patch = patch

            if index % _MOTION_OVERSAMPLE == _MOTION_OVERSAMPLE - 1 or index == count - 1:
                samples.append(_sample_of(tracks, at_s=request.start_s + step * len(samples)))
                for track in tracks:
                    track.motion.clear()

        latency_ms = int((time.monotonic() - started) * 1000)
        opinionated = sum(1 for sample in samples if sample.share > 0)
        logger.info(
            "salience.faces_scanned",
            storage_key=request.storage_key,
            samples=len(samples),
            opinionated=opinionated,
            frames=count,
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
                cost=Money.zero(),
                units={"scanned_seconds": Decimal(str(duration))},
                latency_ms=latency_ms,
            ),
        )

    # --- Internals ----------------------------------------------------------

    def _load_detector(self) -> Any:
        """The detector, built once and kept for the life of the process.

        Building it per scan costs about a hundred milliseconds and a re-read
        of the weights on every cut of every clip, which on a six-piece montage
        is most of what the scan spends.
        """
        if self._detector is not None:
            return self._detector
        cv2 = _cv2()
        if not self._model_path or not os.path.exists(self._model_path):
            raise ProviderUnavailableError(
                "The YuNet weights are not on disk; set the path or install them",
                scanner=SCANNER_ID,
                variable=_MODEL_ENV,
                path=self._model_path or "(unset)",
            )
        self._detector = cv2.FaceDetectorYN.create(
            self._model_path,
            "",
            (DETECT_WIDTH, DETECT_HEIGHT),
            _SCORE_THRESHOLD,
            _NMS_THRESHOLD,
            _TOP_K,
        )
        logger.info("salience.detector_loaded", scanner=SCANNER_ID, model=self._model_path)
        return self._detector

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

    def _decode(
        self, request: SalienceRequest, duration: Decimal, *, source: str, fps: Decimal
    ) -> bytes:
        """The span as raw BGR frames, straight off FFmpeg's stdout.

        ``-ss`` before ``-i`` and ``bgr24`` rather than ``rgb24``: the seek
        matches the renderer's, so the frames measured are the frames encoded,
        and the channel order matches what ``cv2`` expects, so nothing is
        swapped in Python on every frame.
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
            f"fps={fps},scale={DETECT_WIDTH}:{DETECT_HEIGHT}",
            "-pix_fmt",
            "bgr24",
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
# Detection, tracking, and who is talking
# =============================================================================


def _detect(detector: Any, frame: Any) -> list[tuple[tuple[float, ...], float]]:
    """Faces in one frame as ``(box + landmarks, score)``.

    ``FaceDetectorYN`` returns an ``N x 15`` array: box ``x, y, w, h``, then
    five landmarks - right eye, left eye, nose, right mouth corner, left mouth
    corner - then the score.
    """
    detector.setInputSize((DETECT_WIDTH, DETECT_HEIGHT))
    _, faces = detector.detect(frame)
    if faces is None:
        return []
    return [(tuple(float(value) for value in row[:14]), float(row[14])) for row in faces]


def _match(
    tracks: list[_Track],
    faces: Sequence[tuple[tuple[float, ...], float]],
    next_id: int,
) -> int:
    """Attach this frame's faces to the tracks they continue.

    Greedy nearest-centre rather than Hungarian assignment, and the tolerance
    is what makes it safe: two candidates close enough to be confused are two
    faces a tenth of a frame apart, at which point either answer puts the crop
    in the same place. Anything further is a new track, which is the correct
    reading of a cut to a different shot.
    """
    unclaimed = list(faces)
    for track in tracks:
        best: int | None = None
        best_distance = _TRACK_TOLERANCE * DETECT_WIDTH
        for index, (values, _score) in enumerate(unclaimed):
            centre = values[0] + values[2] / 2
            distance = abs(centre - (track.box[0] + track.box[2] / 2))
            if distance < best_distance:
                best, best_distance = index, distance
        if best is None:
            track.missing += 1
            continue
        values, score = unclaimed.pop(best)
        track.box = (values[0], values[1], values[2], values[3])
        track.mouth = _mouth_of(values)
        track.score = score
        track.missing = 0

    for values, score in unclaimed:
        tracks.append(
            _Track(
                track_id=next_id,
                box=(values[0], values[1], values[2], values[3]),
                mouth=_mouth_of(values),
                score=score,
            )
        )
        next_id += 1

    # Closed rather than kept: a track that has been missing for more than a
    # second is a person who left, and holding it would let a stale box keep
    # collecting mouth motion from whatever is now in that part of the frame.
    tracks[:] = [track for track in tracks if track.missing <= _TRACK_PATIENCE]
    return next_id


def _mouth_of(values: tuple[float, ...]) -> tuple[float, float, float, float]:
    """The mouth patch from the two mouth corners, as ``(cx, cy, hw, hh)``.

    Sized from the distance between the corners rather than from the face box,
    because the box is what changes when somebody turns their head and the
    corners are what stay attached to the mouth. Wider than the mouth on
    purpose: the jaw below it moves too, and it moves most on exactly the
    syllables that are hardest to see at this resolution.
    """
    right_x, right_y, left_x, left_y = values[10], values[11], values[12], values[13]
    centre_x, centre_y = (right_x + left_x) / 2, (right_y + left_y) / 2
    width = max(abs(left_x - right_x), 4.0)
    return centre_x, centre_y, width * 0.80, width * 0.55


def _mouth_patch(
    grey: Any, mouth: tuple[float, float, float, float], numpy: Any
) -> list[float] | None:
    """The mouth region, resampled to a fixed grid and mean-removed.

    Both halves matter. **The fixed grid** is what lets a face near the camera
    and one across the room be compared at all - without it the near mouth
    scores higher simply for covering more pixels, and the crop follows
    whoever is closest rather than whoever is speaking. **Removing the mean**
    is what stops a light change, an auto-exposure step or a cut in the b-roll
    behind them from reading as a mouth opening.

    ``None`` when the patch falls outside the frame, which is a face at the
    edge mid-exit and not something to guess about.
    """
    centre_x, centre_y, half_w, half_h = mouth
    left, right = int(centre_x - half_w), int(centre_x + half_w)
    top, bottom = int(centre_y - half_h), int(centre_y + half_h)
    if left < 0 or top < 0 or right > DETECT_WIDTH or bottom > DETECT_HEIGHT:
        return None
    if right - left < 2 or bottom - top < 2:
        return None

    columns, rows = _MOUTH_GRID
    xs = numpy.linspace(left, right - 1, columns).astype(numpy.int32)
    ys = numpy.linspace(top, bottom - 1, rows).astype(numpy.int32)
    patch = grey[numpy.ix_(ys, xs)]
    return [float(value) for value in (patch - patch.mean()).ravel()]


def _mean_abs_diff(now: list[float], before: list[float]) -> float:
    return sum(abs(a - b) for a, b in zip(now, before, strict=True)) / len(now)


def _sample_of(tracks: Sequence[_Track], *, at_s: Decimal) -> SalienceSample:
    """One emitted sample: where the talking face is, and how sure that is.

    **The share is the whole safety mechanism**, so it is built from the two
    things that can be wrong rather than from the detector's confidence alone:

    * how much the winner's mouth moved *above the silence floor*, which is
      zero for a room of still faces - a listening panel, a frozen webcam, a
      photograph on the wall - and
    * how far ahead of the runner-up it is, which collapses when two people
      talk over each other. That is the case where any single crop is wrong,
      and a centred one at least contains both.

    Both being multiplied rather than averaged is deliberate: either one being
    zero means there is no answer, and an average would let the other carry it.
    """
    speaking = [
        (track, sum(track.motion) / len(track.motion))
        for track in tracks
        if track.missing == 0 and track.motion
    ]
    if not speaking:
        return SalienceSample(at_s=at_s, centre_x=Decimal("0.5"), share=Decimal("0"))

    speaking.sort(key=lambda pair: pair[1], reverse=True)
    winner, loudest = speaking[0]
    if loudest <= _SILENCE_FLOOR:
        # Faces, but nobody talking. On a single still face the crop is still
        # worth placing, so the position is reported with a low share and the
        # planner's ``min_share`` decides; on several it is left alone.
        share = Decimal("0.20") if len(speaking) == 1 else Decimal("0")
        return SalienceSample(at_s=at_s, centre_x=_fraction(winner.centre_x), share=share)

    runner_up = speaking[1][1] if len(speaking) > 1 else 0.0
    voiced = min(1.0, (loudest - _SILENCE_FLOOR) / (_SILENCE_FLOOR * 3))
    separation = 1.0 if runner_up <= 0 else min(1.0, (loudest - runner_up) / loudest)
    share = Decimal(str(round(voiced * separation * min(1.0, winner.score), 4)))
    return SalienceSample(at_s=at_s, centre_x=_fraction(winner.centre_x), share=share)


def _fraction(value: float) -> Decimal:
    return Decimal(str(round(min(1.0, max(0.0, value)), 4)))


# =============================================================================
# The optional imports
# =============================================================================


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
