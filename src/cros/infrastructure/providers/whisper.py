"""Local transcription with faster-whisper (SPEC 23, open question 9).

The default implementation of :class:`~cros.core.ports.transcription.TranscriptionClient`.
It runs on this machine, which is why transcription's marginal cost is zero and
why the audio never leaves the host - both of which the economics and the
privacy posture already assume.

Five decisions worth knowing before changing anything here:

**The model identity is configuration, never what happened to load.** A
transcript is cached on ``(asset, model_id)``, so ``model_id`` has to be
answerable before the model is loaded and has to mean the same thing on the next
run. It is therefore built from the requested model and the requested compute
type - the two things that decide what the weights are and how they are
quantised - and deliberately not from the device. ``device="auto"`` may pick a
GPU today and a CPU tomorrow; that changes the speed, not the model, and a cache
key that flipped with it would re-transcribe the same file for nothing.

**Loading is lazy, and being uninstalled is not a failed asset.** The model is
several hundred megabytes and takes seconds to load, so it loads on the first
call and stays loaded. When faster-whisper is absent, or the weights cannot be
loaded, the refusal is a ``ProviderUnavailableError`` - which
:func:`~cros.infrastructure.workers.asset_tasks.transcribe_asset` re-raises
rather than treating as a broken asset. An unplugged GPU says nothing about the
media.

**The bytes come back out of object storage onto local disk.** The port carries
a ``storage_key``, not a path: the pipeline stores media before it transcribes
it, and the worker doing the transcribing is not necessarily the process that
did the download. The temp file is removed in a ``finally``.

**A pinned language is not a detected one.** ``language`` may come from the
request or from configuration, and auto-detect is the fallback rather than the
default posture - on the first real run through this adapter, whisper labelled a
minute of English narration ``fr`` at 0.61. Where the language was pinned the
transcript reports no detection confidence at all: faster-whisper answers 1.0
there, which is true of what it did and false as a statement about the audio.

**A confidence is reported only where the decoder reported one.** Whisper's
``avg_logprob`` is the mean log-probability of the tokens it emitted; ``exp()``
of it is the geometric mean of those token probabilities. That is what this
adapter passes on, and it is a statement about how sure the decoder was of its
own output - not a claim that the words are correct. Where the field is missing
the confidence is ``None``, because the detector treats an absent signal as
absent and would be actively misled by a zero.
"""

from __future__ import annotations

import math
import os
import shutil
import tempfile
import time
from collections.abc import Iterable
from decimal import Decimal
from pathlib import PurePosixPath
from typing import Final, Protocol, cast

from cros.core.domain.enums import CostCategory
from cros.core.errors import ConfigurationError, ProviderError, ProviderUnavailableError
from cros.core.logging import get_logger
from cros.core.ports.storage import StorageProvider
from cros.core.ports.transcription import (
    Transcript,
    TranscriptionRequest,
    TranscriptSegment,
    TranscriptWord,
)
from cros.core.ports.usage import Money, ProviderCall, Usage

logger = get_logger(__name__)

PROVIDER_ID: Final[str] = "faster-whisper"

#: Copied out of storage in chunks: a source video is routinely larger than it
#: is comfortable to hold in memory, and nothing here needs it in memory at all.
_COPY_CHUNK_BYTES: Final[int] = 1024 * 1024

#: What the file on disk is called when the storage key carries no extension.
#: The decoder sniffs the container either way; this only keeps temp files
#: recognisable while a run is in flight.
_DEFAULT_SUFFIX: Final[str] = ".media"


# =============================================================================
# What this adapter needs of faster-whisper
#
# Structural, and narrow on purpose: it is the whole surface the adapter uses,
# so a test can drive it with a stub and the contract suite can run against this
# class without a GPU, a download or the package installed.
# =============================================================================


class WhisperWord(Protocol):
    start: float
    end: float
    word: str


class WhisperSegment(Protocol):
    start: float
    end: float
    text: str


class WhisperInfo(Protocol):
    language: str
    language_probability: float
    duration: float


class WhisperModel(Protocol):
    def transcribe(
        self,
        audio: str,
        *,
        language: str | None,
        beam_size: int,
        vad_filter: bool,
        word_timestamps: bool,
        condition_on_previous_text: bool,
    ) -> tuple[Iterable[WhisperSegment], WhisperInfo]: ...


class WhisperTranscriber:
    """faster-whisper behind the transcription port.

    ``model`` is for tests and for a caller that has already loaded one; leaving
    it unset is the normal path and loads on first use.
    """

    def __init__(
        self,
        *,
        storage: StorageProvider | None = None,
        model_size: str = "medium",
        device: str = "auto",
        compute_type: str = "int8",
        language: str | None = None,
        model: WhisperModel | None = None,
    ) -> None:
        self._storage = storage
        self._model_size = model_size
        self._device = device
        self._compute_type = compute_type
        self._language = language
        self._model = model

    @property
    def model_id(self) -> str:
        """``faster-whisper/medium@int8`` - the weights and their quantisation.

        The cache key for every transcript this adapter produces. Changing the
        model or the compute type is therefore a different model as far as the
        pipeline is concerned, and the next run transcribes again instead of
        returning a transcript some other model wrote.
        """
        return f"{PROVIDER_ID}/{self._model_size}@{self._compute_type}"

    @property
    def provider_id(self) -> str:
        return PROVIDER_ID

    def transcribe(self, request: TranscriptionRequest) -> ProviderCall[Transcript]:
        model = self._load()
        started = time.monotonic()
        # The request first, then the configured default, then auto-detect. The
        # default exists because auto-detect is a guess and a wrong one is
        # expensive: whisper labelled a minute of English narration ``fr`` at
        # 0.61 on the first real run through this adapter. The words survived;
        # the label did not, and it is the label that a downstream language
        # filter would believe.
        language = request.language or self._language
        path = self._stage(request.storage_key)
        try:
            # Asked before the decoder is, because the decoder's answer is
            # useless. faster-whisper hands the file to PyAV, which asks for
            # stream ``audio=0`` and raises ``IndexError: tuple index out of
            # range`` when there is not one - so a perfectly ordinary silent
            # video is reported as an internal decoder fault, and the asset is
            # terminally FAILED carrying that sentence. Found on a real file:
            # 24MB of h264 with no AAC track beside it (2026-08-27).
            if not _has_audio(path):
                raise ProviderError(
                    "The media has no audio track, so there is nothing to transcribe",
                    provider=PROVIDER_ID,
                    model=self.model_id,
                    storage_key=request.storage_key,
                )
            try:
                raw_segments, info = model.transcribe(
                    path,
                    language=language,
                    beam_size=request.beam_size,
                    vad_filter=request.vad_filter,
                    # Asked for always, and the cost is why that is a decision
                    # rather than a default. Word timings make faster-whisper
                    # run its alignment pass, which is roughly a fifth again on
                    # top of the decode - paid once per asset, cached forever,
                    # and the thing two features downstream are built on. The
                    # alternative is a flag whose "off" setting silently
                    # produces clips with static captions and untrimmed pauses,
                    # which is a worse failure than being slower.
                    word_timestamps=True,
                    # Off, and also a decision. Conditioned on its own previous
                    # output, whisper carried one passage's lowercase,
                    # unpunctuated style through the rest of a 30-minute stream
                    # (6 sentence ends in 23,837 chars), and a beat has to
                    # start and end on a sentence, so the source indexed no
                    # moment at all. The same audio decoded window by window
                    # came out punctuated: 63 sentence ends in three minutes.
                    condition_on_previous_text=False,
                )
                # faster-whisper decodes lazily: the generator is where the
                # work actually happens, so it is consumed inside the guard
                # rather than outside it.
                segments = tuple(
                    _segment(raw, position) for position, raw in enumerate(raw_segments)
                )
            except ProviderError:
                raise
            except Exception as exc:
                raise ProviderError(
                    "Transcription failed",
                    provider=PROVIDER_ID,
                    model=self.model_id,
                    storage_key=request.storage_key,
                    error=str(exc),
                ) from exc
        finally:
            _discard(path)

        latency_ms = int((time.monotonic() - started) * 1000)
        # The decoder's own duration, which is the container's - not the end of
        # the last thing anyone said. It is the one number here that the
        # transcript alone could not supply, and ``record_duration`` writes it.
        duration_s = float(info.duration)
        transcript = Transcript(
            segments=segments,
            language=str(info.language),
            model=self.model_id,
            duration_s=duration_s,
            # ``None`` when the language was pinned. Whisper answers 1.0 there,
            # which is true of what it did and false as a statement about the
            # audio: nothing detected anything, it was told. A detection
            # confidence that is really an echo of the caller's own input is the
            # kind of number that later gets averaged into something.
            language_confidence=(
                None
                if language is not None
                else _confidence(getattr(info, "language_probability", None))
            ),
            metadata={
                "provider": PROVIDER_ID,
                "model_size": self._model_size,
                "device": self._device,
                "compute_type": self._compute_type,
                "beam_size": str(request.beam_size),
                "vad_filter": str(request.vad_filter).lower(),
                "word_timestamps": "true",
                "language_requested": language or "auto",
            },
        )

        logger.info(
            "whisper.transcribed",
            storage_key=request.storage_key,
            model=self.model_id,
            language=transcript.language,
            segments=len(segments),
            # Counted, because zero here is the one failure this adapter cannot
            # raise on: a build of faster-whisper that ignores the flag returns
            # a perfectly good transcript with no word timings in it, and the
            # captions two layers down quietly go back to being static.
            words=sum(len(segment.words) for segment in segments),
            duration_s=duration_s,
            latency_ms=latency_ms,
        )
        return ProviderCall(
            result=transcript,
            usage=Usage(
                provider=PROVIDER_ID,
                category=CostCategory.TRANSCRIPTION,
                # Zero, and meant literally: this ran on hardware already paid
                # for. The seconds are recorded anyway, because they are the
                # unit a hosted API bills in and what M7 would reconcile such an
                # invoice against.
                cost=Money.zero(),
                units={"audio_seconds": Decimal(str(round(duration_s, 3)))},
                model=self.model_id,
                latency_ms=latency_ms,
            ),
        )

    # --- Internals ----------------------------------------------------------

    def _load(self) -> WhisperModel:
        """The loaded model, loading it on first use.

        Every failure here is ``ProviderUnavailableError``: the package is
        missing, the weights will not download, the GPU refuses the compute
        type. None of them is a statement about the media, so none of them may
        fail the asset.
        """
        if self._model is not None:
            return self._model

        try:
            from faster_whisper import WhisperModel as _FasterWhisperModel
        except ImportError as exc:
            raise ProviderUnavailableError(
                "faster-whisper is not installed, so nothing can be transcribed",
                provider=PROVIDER_ID,
                remediation="pip install 'cros[transcription]'",
            ) from exc

        started = time.monotonic()
        try:
            loaded = _FasterWhisperModel(
                self._model_size,
                device=self._device,
                compute_type=self._compute_type,
            )
        except Exception as exc:
            raise ProviderUnavailableError(
                "Cannot load the transcription model",
                provider=PROVIDER_ID,
                model=self.model_id,
                device=self._device,
                error=str(exc),
                remediation=(
                    "check the model name, the compute type the device supports "
                    "(int8 runs anywhere; int8_float16 needs CUDA), and that the "
                    "weights can be downloaded"
                ),
            ) from exc

        logger.info(
            "whisper.model_loaded",
            model=self.model_id,
            device=self._device,
            load_ms=int((time.monotonic() - started) * 1000),
        )
        # faster-whisper ships no annotations, so what comes back is ``Any``.
        # The cast is where that stops: the adapter is checked against the
        # narrow protocol above, which is the whole surface it uses.
        model = cast(WhisperModel, loaded)
        self._model = model
        return model

    def _stage(self, storage_key: str) -> str:
        """Copy the stored media to a local file and return its path."""
        if self._storage is None:
            raise ConfigurationError(
                "WhisperTranscriber has no storage provider, so it cannot read the media",
                provider=PROVIDER_ID,
                storage_key=storage_key,
                remediation="construct it as WhisperTranscriber(storage=S3Storage())",
            )

        suffix = PurePosixPath(storage_key).suffix or _DEFAULT_SUFFIX
        # SIM115: the file must outlive this statement - the decoder opens it by
        # path after it is closed and written. It is closed by the ``with``
        # below and removed by the caller's ``finally``.
        handle = tempfile.NamedTemporaryFile(  # noqa: SIM115
            prefix="cros-media-", suffix=suffix, delete=False
        )
        path = handle.name
        try:
            with handle:
                shutil.copyfileobj(self._storage.get(storage_key), handle, _COPY_CHUNK_BYTES)
        except BaseException:
            _discard(path)
            raise
        return path


# =============================================================================
# Mapping
# =============================================================================


def _has_audio(path: str) -> bool:
    """Whether the staged file carries an audio stream at all.

    Through PyAV rather than ffprobe: PyAV is what faster-whisper decodes with,
    so this asks the same library the same question and cannot disagree with
    it - and it adds no requirement, because an install without the
    ``transcription`` extra never reaches this line.

    A container that cannot be opened at all is *not* answered here. That is a
    different failure with a different sentence, and letting the decoder raise
    it keeps this function to the one question it can answer honestly.
    """
    try:
        import av

        with av.open(path) as container:
            return bool(container.streams.audio)
    except Exception:
        # Not "no audio" - *unknown*. A container PyAV cannot open, or a PyAV
        # that is not installed, are both different failures with different
        # sentences. Say yes and let the decoder produce the real one, rather
        # than mislabelling an unreadable file as a silent one.
        return True


def _segment(raw: WhisperSegment, position: int) -> TranscriptSegment:
    """One decoder segment as a domain segment.

    The text is stripped: whisper emits a leading space on nearly every segment
    because that is how its tokeniser writes word boundaries, and it is not
    content.
    """
    start = float(raw.start)
    end = float(raw.end)
    if end < start or start < 0:
        raise ProviderError(
            "Transcription produced a segment with impossible timings",
            provider=PROVIDER_ID,
            position=position,
            start_s=start,
            end_s=end,
        )
    return TranscriptSegment(
        start_s=start,
        end_s=end,
        text=str(raw.text).strip(),
        confidence=_from_logprob(getattr(raw, "avg_logprob", None)),
        words=_words(getattr(raw, "words", None), start=start, end=end),
    )


def _words(
    raw_words: Iterable[WhisperWord] | None, *, start: float, end: float
) -> tuple[TranscriptWord, ...]:
    """The segment's words, or none at all - never a fabricated distribution.

    Three things are guarded, and each one has to be, because the alignment pass
    is a separate model from the decoder and is wrong in its own ways:

    **An absent list is absent.** ``getattr`` rather than ``raw.words``: a build
    that ignores ``word_timestamps``, and every stub in the test suite written
    before this existed, has no attribute at all. The answer is an empty tuple,
    which every consumer already handles.

    **A word outside its segment is clamped into it, not dropped.** The aligner
    occasionally puts the first word a few milliseconds before the segment it
    belongs to. Dropping it loses a word from the caption; trusting it puts a
    highlight on screen before the line it is part of.

    **A word with impossible timings is dropped, and drops nothing else.** One
    bad word out of four hundred is not a reason to refuse a transcript - which
    is the difference between this and :func:`_segment`, where an impossible
    span is the cut itself and there is nothing to salvage.
    """
    if raw_words is None:
        return ()
    words: list[TranscriptWord] = []
    for raw in raw_words:
        text = str(getattr(raw, "word", "")).strip()
        if not text:
            continue
        try:
            word_start = max(start, min(end, float(raw.start)))
            word_end = max(word_start, min(end, float(raw.end)))
        except (TypeError, ValueError):
            continue
        words.append(
            TranscriptWord(
                start_s=word_start,
                end_s=word_end,
                text=text,
                confidence=_confidence(getattr(raw, "probability", None)),
            )
        )
    return tuple(words)


def _from_logprob(avg_logprob: float | None) -> float | None:
    """``exp(avg_logprob)``, or ``None`` where the decoder reported nothing.

    The geometric mean of the token probabilities behind this segment. It is a
    confidence in the decoding, not in the transcription being right, and the
    moment detector weighs it as exactly that.
    """
    if avg_logprob is None:
        return None
    value = float(avg_logprob)
    if math.isnan(value) or math.isinf(value):
        return None
    return min(1.0, math.exp(value))


def _confidence(value: float | None) -> float | None:
    if value is None:
        return None
    number = float(value)
    if math.isnan(number) or math.isinf(number):
        return None
    return min(1.0, max(0.0, number))


def _discard(path: str) -> None:
    """Remove a staged file, and never let the removal be the error reported."""
    try:
        os.unlink(path)
    except OSError as exc:  # pragma: no cover - defensive
        logger.warning("whisper.temp_file_not_removed", path=path, error=str(exc))
