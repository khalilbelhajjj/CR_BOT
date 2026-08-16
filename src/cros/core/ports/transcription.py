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
class TranscriptSegment:
    """One timed span of speech.

    Timings are seconds from the start of the media. They drive clip cutting,
    so an off-by-one here becomes a sentence chopped in half on camera.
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
