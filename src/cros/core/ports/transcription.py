"""Transcription port (SPEC 23).

Default implementation target is faster-whisper running locally, which keeps
the marginal cost of transcription at zero and the audio on this machine. The
port stays provider-agnostic so a hosted API can be substituted when the local
GPU is the bottleneck.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

from cros.core.ports.usage import ProviderCall


@dataclass(frozen=True, slots=True)
class TranscriptWord:
    """One word, and the two instants the decoder heard it between.

    A segment is where a *sentence* starts and stops, which is what cutting
    needs. This is where each word inside it starts and stops, which is what
    two other things need and nothing else in the system could ever supply:

    - **A caption that follows the voice.** Burning a whole segment at once
      puts a screenful of text up before most of it has been said. Highlighting
      the word being spoken is the single most recognisable property of a
      short-form caption, and it is not a style - it is these timings.
    - **Knowing where the silence is.** The gap between one word ending and the
      next beginning is dead air, and dead air is measurable here and nowhere
      else: a segment's own bounds say only that speech happened somewhere
      between them.

    Timings are the media's, like a segment's. ``confidence`` is the decoder's
    probability for this word where it reported one, and ``None`` where it did
    not - never a zero, which would read as "certainly wrong".
    """

    start_s: float
    end_s: float
    text: str
    confidence: float | None = None

    def __post_init__(self) -> None:
        if self.start_s < 0:
            raise ValueError("start_s must be >= 0")
        if self.end_s < self.start_s:
            raise ValueError("end_s must be >= start_s")

    @property
    def duration_s(self) -> float:
        return self.end_s - self.start_s


@dataclass(frozen=True, slots=True)
class TranscriptSegment:
    """One timed span of speech.

    Timings are seconds from the start of the media. They drive clip cutting,
    so an off-by-one here becomes a sentence chopped in half on camera.

    ``words`` is **empty rather than absent** when the decoder was not asked for
    word timings, or when a transcript stored before they existed is read back.
    Every consumer therefore has to work without them, and each one says what it
    does instead: captions fall back to the whole segment on screen at once, and
    silence-trimming declines to trim. A default of ``()`` is what makes an old
    row usable rather than a migration.
    """

    start_s: float
    end_s: float
    text: str
    confidence: float | None = None
    words: tuple[TranscriptWord, ...] = ()

    def __post_init__(self) -> None:
        if self.start_s < 0:
            raise ValueError("start_s must be >= 0")
        if self.end_s < self.start_s:
            raise ValueError("end_s must be >= start_s")

    @property
    def duration_s(self) -> float:
        return self.end_s - self.start_s


@dataclass(frozen=True, slots=True)
class Transcript:
    segments: tuple[TranscriptSegment, ...]
    language: str
    model: str
    duration_s: float
    language_confidence: float | None = None
    metadata: dict[str, str] = field(default_factory=dict)

    @property
    def text(self) -> str:
        return " ".join(segment.text.strip() for segment in self.segments).strip()


@dataclass(frozen=True, slots=True)
class TranscriptionRequest:
    """``language=None`` means auto-detect."""

    storage_key: str
    language: str | None = None
    beam_size: int = 5
    vad_filter: bool = True


@runtime_checkable
class TranscriptionClient(Protocol):
    @property
    def model_id(self) -> str: ...

    def transcribe(self, request: TranscriptionRequest) -> ProviderCall[Transcript]: ...
