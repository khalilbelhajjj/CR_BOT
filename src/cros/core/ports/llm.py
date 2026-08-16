"""LLM port (SPEC 23).

The domain describes what it needs from a language model; it never names a
vendor. Concrete adapters (OpenAI, Anthropic, local) live in
``cros.infrastructure.providers`` and are wired in at composition time.

Two contract rules matter more than the rest:

* **Determinism by default.** ``temperature`` defaults to 0. A gate that
  classifies the same brief differently on two runs is not a gate.
* **Failure is not approval.** A timeout, a refusal or an unparseable response
  must surface as an exception. It must never be coerced into a permissive
  default (SPEC 49).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from cros.core.ports.usage import ProviderCall


@dataclass(frozen=True, slots=True)
class LLMMessage:
    role: str  # "system" | "user" | "assistant"
    content: str


@dataclass(frozen=True, slots=True)
class LLMRequest:
    """One completion request.

    ``json_schema`` requests a structured response. Gates always use it: free
    prose from a model is not a verdict, it is an opinion that still has to be
    parsed by a regex nobody trusts.
    """

    messages: tuple[LLMMessage, ...]
    max_output_tokens: int = 1024
    temperature: float = 0.0
    json_schema: dict[str, Any] | None = None
    stop: tuple[str, ...] = ()
    purpose: str = "unspecified"
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.messages:
            raise ValueError("LLMRequest requires at least one message")
        if self.max_output_tokens <= 0:
            raise ValueError("max_output_tokens must be positive")
        if not 0.0 <= self.temperature <= 2.0:
            raise ValueError("temperature must be in [0, 2]")


@dataclass(frozen=True, slots=True)
class LLMResponse:
    text: str
    model: str
    finish_reason: str
    parsed: dict[str, Any] | None = None

    @property
    def was_truncated(self) -> bool:
        """A truncated response is an incomplete decision and must be refused."""
        return self.finish_reason in ("length", "max_tokens")


@runtime_checkable
class LLMClient(Protocol):
    """Provider-agnostic completion interface."""

    @property
    def model_id(self) -> str:
        """Identifier persisted alongside every decision this model influenced.

        Recorded in ``ethical_reviews.llm_model`` so that a policy change can
        trigger a targeted re-review of everything an older model decided.
        """
        ...

    def complete(self, request: LLMRequest) -> ProviderCall[LLMResponse]:
        """Run one completion.

        Raises:
            ProviderUnavailableError: transport failure, timeout, rate limit.
            ProviderError: the provider answered but the answer is unusable.
        """
        ...
