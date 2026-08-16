"""Voice and avatar ports for TYPE E (AI UGC) production (SPEC 22, SPEC 23).

Both are pure cost centres: they are the most expensive calls CROS makes per
clip, which is why they return ``Usage`` with real units (characters, seconds)
rather than a flat price. Budget enforcement at M4 depends on those units.

Neither port is implemented against a real provider in M0 - only fakes exist,
because choosing a provider requires answers CROS does not have yet (SPEC 46).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

from cros.core.ports.usage import ProviderCall


@dataclass(frozen=True, slots=True)
class VoiceRequest:
    text: str
    voice_id: str
    language: str | None = None
    speed: float = 1.0
    output_format: str = "mp3"

    def __post_init__(self) -> None:
        if not self.text.strip():
            raise ValueError("VoiceRequest.text must not be empty")
        if not 0.5 <= self.speed <= 2.0:
            raise ValueError("speed must be in [0.5, 2.0]")

    @property
    def character_count(self) -> int:
        """Billing unit for every voice provider I am aware of."""
        return len(self.text)


@dataclass(frozen=True, slots=True)
class GeneratedAudio:
    storage_key: str
    duration_s: float
    format: str
    voice_id: str
    metadata: dict[str, str] = field(default_factory=dict)


@runtime_checkable
class VoiceClient(Protocol):
    @property
    def provider_id(self) -> str: ...

    def synthesize(self, request: VoiceRequest) -> ProviderCall[GeneratedAudio]: ...


@dataclass(frozen=True, slots=True)
class AvatarRequest:
    audio_storage_key: str
    avatar_id: str
    width: int = 1080
    height: int = 1920
    background: str | None = None

    def __post_init__(self) -> None:
        if self.width <= 0 or self.height <= 0:
            raise ValueError("Avatar dimensions must be positive")


@dataclass(frozen=True, slots=True)
class GeneratedVideo:
    storage_key: str
    duration_s: float
    width: int
    height: int
    format: str
    metadata: dict[str, str] = field(default_factory=dict)


@runtime_checkable
class AvatarClient(Protocol):
    @property
    def provider_id(self) -> str: ...

    def render(self, request: AvatarRequest) -> ProviderCall[GeneratedVideo]: ...
