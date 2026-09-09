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


#: What a provider will accept as an image. A closed set, because an unknown
#: type sent to the API fails at the provider with a message the operator never
#: sees, and "your screenshot did nothing" is the worst possible answer to
#: somebody who just sent one.
IMAGE_MEDIA_TYPES: tuple[str, ...] = ("image/jpeg", "image/png", "image/gif", "image/webp")


@dataclass(frozen=True, slots=True)
class LLMImage:
    """One image handed to the model, as bytes.

    Bytes rather than a URL: the images CROS sends are screenshots the operator
    took, which exist in a Telegram message and nowhere a provider could fetch
    them from. A port that took a URL would force every caller to publish the
    operator's screenshots somewhere first.
    """

    data: bytes
    media_type: str = "image/jpeg"

    def __post_init__(self) -> None:
        if not self.data:
            raise ValueError("an LLMImage with no bytes is not an image")
        if self.media_type not in IMAGE_MEDIA_TYPES:
            raise ValueError(
                f"{self.media_type!r} is not an image type any provider accepts; "
                f"expected one of {', '.join(IMAGE_MEDIA_TYPES)}"
            )


#: The document type a provider will read directly. One entry, because one is
#: what is actually supported - and a list of hopeful types would fail at the
#: provider rather than here, where the operator can be told.
DOCUMENT_MEDIA_TYPES: tuple[str, ...] = ("application/pdf",)


@dataclass(frozen=True, slots=True)
class LLMDocument:
    """One PDF handed to the model, as bytes.

    Beside :class:`LLMImage` rather than folded into it, because a PDF is not
    an image to any provider: it is a different content block, it carries its
    own pages, and calling it an image would make the adapter guess which the
    caller meant.

    It exists because campaign instructions arrive as PDFs. Refusing them and
    telling the operator to convert the file is technically a workaround and
    practically a reason the campaign never gets entered.
    """

    data: bytes
    media_type: str = "application/pdf"
    #: What the file was called where it came from, for the record and for the
    #: message the operator reads. Never used to decide anything.
    name: str = ""

    def __post_init__(self) -> None:
        if not self.data:
            raise ValueError("an LLMDocument with no bytes is not a document")
        if self.media_type not in DOCUMENT_MEDIA_TYPES:
            raise ValueError(
                f"{self.media_type!r} is not a document type any provider reads; "
                f"expected one of {', '.join(DOCUMENT_MEDIA_TYPES)}"
            )


@dataclass(frozen=True, slots=True)
class LLMRequest:
    """One completion request.

    ``json_schema`` requests a structured response. Gates always use it: free
    prose from a model is not a verdict, it is an opinion that still has to be
    parsed by a regex nobody trusts.

    ``images`` and ``documents`` are attached to the first non-system turn.
    Kept beside the messages rather than inside them so that
    ``LLMMessage.content`` stays a string: every gate, every parse and every
    fake in the test suite reads that field, and widening it to a union to
    serve one caller would be a change to all of them.
    """

    messages: tuple[LLMMessage, ...]
    max_output_tokens: int = 1024
    temperature: float = 0.0
    json_schema: dict[str, Any] | None = None
    stop: tuple[str, ...] = ()
    purpose: str = "unspecified"
    metadata: dict[str, Any] = field(default_factory=dict)
    images: tuple[LLMImage, ...] = ()
    documents: tuple[LLMDocument, ...] = ()

    @property
    def attachments(self) -> int:
        """How many files ride on this request, of either kind."""
        return len(self.images) + len(self.documents)

    def __post_init__(self) -> None:
        if not self.messages:
            raise ValueError("LLMRequest requires at least one message")
        if self.max_output_tokens <= 0:
            raise ValueError("max_output_tokens must be positive")
        if not 0.0 <= self.temperature <= 2.0:
            raise ValueError("temperature must be in [0, 2]")
        if self.attachments and all(m.role == "system" for m in self.messages):
            raise ValueError("attachments need a user turn to attach to")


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
