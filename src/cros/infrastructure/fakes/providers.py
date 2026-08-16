"""Fakes for the AI-provider ports: LLM, transcription, voice, avatar, parser."""

from __future__ import annotations

import json
from collections.abc import Callable
from decimal import Decimal

from cros.core.domain.enums import CostCategory
from cros.core.domain.rules_spec import RulesSpec
from cros.core.errors import ProviderError, ProviderUnavailableError
from cros.core.ports.brief_parser import ParseResult
from cros.core.ports.campaign_source import RawCampaign
from cros.core.ports.llm import LLMRequest, LLMResponse
from cros.core.ports.media_generation import (
    AvatarRequest,
    GeneratedAudio,
    GeneratedVideo,
    VoiceRequest,
)
from cros.core.ports.transcription import (
    Transcript,
    TranscriptionRequest,
    TranscriptSegment,
)
from cros.core.ports.usage import Money, ProviderCall, Usage
from cros.core.services.idempotency import content_hash


class FakeLLMClient:
    """Scripted LLM.

    Responses are queued in advance. Anything not scripted raises rather than
    returning a plausible-looking default - a fake that improvises would let a
    gate under test appear to work while the real one would refuse.
    """

    def __init__(
        self,
        *,
        model_id: str = "fake-llm-v1",
        cost_per_call: str = "0.0015",
        fail_with: Exception | None = None,
    ) -> None:
        self._model_id = model_id
        self._cost = Money.of(cost_per_call)
        self._queue: list[LLMResponse] = []
        self._fail_with = fail_with
        self.calls: list[LLMRequest] = []

    @property
    def model_id(self) -> str:
        return self._model_id

    def queue_response(
        self,
        text: str,
        *,
        finish_reason: str = "stop",
        parsed: dict[str, object] | None = None,
    ) -> FakeLLMClient:
        self._queue.append(
            LLMResponse(text=text, model=self._model_id, finish_reason=finish_reason, parsed=parsed)
        )
        return self

    def queue_json(self, payload: dict[str, object]) -> FakeLLMClient:
        return self.queue_response(json.dumps(payload), parsed=payload)

    def complete(self, request: LLMRequest) -> ProviderCall[LLMResponse]:
        self.calls.append(request)
        if self._fail_with is not None:
            raise self._fail_with
        if not self._queue:
            raise ProviderError(
                "FakeLLMClient has no queued response",
                purpose=request.purpose,
                hint="queue_response()/queue_json() before calling complete()",
            )
        response = self._queue.pop(0)
        usage = Usage(
            provider="fake-llm",
            category=CostCategory.LLM,
            cost=self._cost,
            units={"input_tokens": 100, "output_tokens": 50},
            provider_request_id=f"fake-req-{len(self.calls)}",
            model=self._model_id,
            latency_ms=12,
        )
        return ProviderCall(result=response, usage=usage)


class FakeTranscriptionClient:
    """Returns a fixed transcript, or one built by a supplied factory."""

    def __init__(
        self,
        *,
        model_id: str = "fake-whisper-medium",
        segments: tuple[TranscriptSegment, ...] | None = None,
        language: str = "en",
        fail_with: Exception | None = None,
    ) -> None:
        self._model_id = model_id
        self._segments = segments or (
            TranscriptSegment(0.0, 2.5, "This is a fake transcript.", 0.94),
            TranscriptSegment(2.5, 6.0, "It exists so the pipeline can be tested.", 0.91),
        )
        self._language = language
        self._fail_with = fail_with
        self.calls: list[TranscriptionRequest] = []

    @property
    def model_id(self) -> str:
        return self._model_id

    def transcribe(self, request: TranscriptionRequest) -> ProviderCall[Transcript]:
        self.calls.append(request)
        if self._fail_with is not None:
            raise self._fail_with
        duration = max(segment.end_s for segment in self._segments)
        transcript = Transcript(
            segments=self._segments,
            language=request.language or self._language,
            model=self._model_id,
            duration_s=duration,
            language_confidence=0.99,
        )
        # Local transcription has no marginal provider cost; compute cost is
        # attributed separately by the worker.
        return ProviderCall(
            result=transcript,
            usage=Usage(
                provider="fake-whisper",
                category=CostCategory.TRANSCRIPTION,
                cost=Money.zero(),
                units={"audio_seconds": Decimal(str(duration))},
            ),
        )


class FakeVoiceClient:
    def __init__(self, *, cost_per_1k_chars: str = "0.30") -> None:
        self._rate = Decimal(cost_per_1k_chars)
        self.calls: list[VoiceRequest] = []

    @property
    def provider_id(self) -> str:
        return "fake-voice"

    def synthesize(self, request: VoiceRequest) -> ProviderCall[GeneratedAudio]:
        self.calls.append(request)
        chars = request.character_count
        cost = Money(self._rate * Decimal(chars) / Decimal(1000))
        # ~15 characters per second of speech is a workable stand-in for tests.
        duration = chars / 15.0
        audio = GeneratedAudio(
            storage_key=f"fake/voice/{len(self.calls)}.{request.output_format}",
            duration_s=duration,
            format=request.output_format,
            voice_id=request.voice_id,
        )
        return ProviderCall(
            result=audio,
            usage=Usage(
                provider="fake-voice",
                category=CostCategory.VOICE,
                cost=cost,
                units={"characters": chars},
                provider_request_id=f"fake-voice-{len(self.calls)}",
            ),
        )


class FakeAvatarClient:
    def __init__(self, *, cost_per_minute: str = "0.50") -> None:
        self._rate = Decimal(cost_per_minute)
        self.calls: list[AvatarRequest] = []

    @property
    def provider_id(self) -> str:
        return "fake-avatar"

    def render(self, request: AvatarRequest) -> ProviderCall[GeneratedVideo]:
        self.calls.append(request)
        duration = 30.0
        cost = Money(self._rate * Decimal(str(duration)) / Decimal(60))
        video = GeneratedVideo(
            storage_key=f"fake/avatar/{len(self.calls)}.mp4",
            duration_s=duration,
            width=request.width,
            height=request.height,
            format="mp4",
        )
        return ProviderCall(
            result=video,
            usage=Usage(
                provider="fake-avatar",
                category=CostCategory.AVATAR,
                cost=cost,
                units={"video_seconds": Decimal(str(duration))},
                provider_request_id=f"fake-avatar-{len(self.calls)}",
            ),
        )


class FakeBriefParser:
    """Returns a scripted ``RulesSpec``.

    ``fail_validation=True`` simulates the important failure: the model
    answered, but the answer does not validate. The correct handling is
    REVIEW_REQUIRED, never a permissive default spec.
    """

    def __init__(
        self,
        *,
        parser_version: str = "fake-parser-v1",
        spec_factory: Callable[[RawCampaign], RulesSpec] | None = None,
        fail_validation: bool = False,
        unavailable: bool = False,
    ) -> None:
        self._parser_version = parser_version
        self._spec_factory = spec_factory
        self._fail_validation = fail_validation
        self._unavailable = unavailable
        self.calls: list[RawCampaign] = []

    @property
    def parser_version(self) -> str:
        return self._parser_version

    def parse(self, campaign: RawCampaign) -> ProviderCall[ParseResult]:
        self.calls.append(campaign)
        if self._unavailable:
            raise ProviderUnavailableError("Fake parser is unavailable", source=campaign.source)
        if self._fail_validation:
            raise ProviderError(
                "Model response did not validate against RulesSpec",
                external_id=campaign.external_id,
            )

        spec = self._spec_factory(campaign) if self._spec_factory else RulesSpec()
        result = ParseResult(
            rules=spec,
            parser_version=self._parser_version,
            model_id="fake-llm-v1",
            content_hash=content_hash(campaign.raw_brief),
        )
        return ProviderCall(
            result=result,
            usage=Usage(
                provider="fake-parser",
                category=CostCategory.LLM,
                cost=Money.of("0.0021"),
                units={"input_tokens": 1500, "output_tokens": 400},
                provider_request_id=f"fake-parse-{len(self.calls)}",
            ),
        )
