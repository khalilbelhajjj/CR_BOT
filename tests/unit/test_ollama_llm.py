"""A local model behind the same port, and the failures it must not soften.

The adapter is interchangeable with the Anthropic one by construction, so what
is worth testing is not "does it return text" - it is every path where a weaker
model or an absent server could produce something that *looks* usable:

* an empty answer, which on a local model is what a refusal looks like, and
  which read as "nothing objectionable found" would invert the ethical gate;
* a truncated answer, which is half a spec and more permissive than the brief;
* a schema the server cannot compile into a grammar, which is a 400 on a
  request that is otherwise fine and must not cost the campaign;
* a model nobody pulled, which is configuration and not weather;
* a PDF, which no local model reads and which must be refused rather than
  silently dropped - a spec derived from an attachment nobody read is the most
  dangerous output this system has.

And one number: the call costs nothing, and that zero is measured rather than
estimated.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from cros.core.errors import ConfigurationError, ProviderError, ProviderUnavailableError
from cros.core.ports.llm import LLMClient, LLMDocument, LLMImage, LLMMessage, LLMRequest
from cros.infrastructure.providers.ollama_llm import OllamaLLMClient

pytestmark = pytest.mark.unit

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"summary": {"type": "string"}},
    "required": ["summary"],
}


def _request(**overrides: Any) -> LLMRequest:
    defaults: dict[str, Any] = {
        "messages": (LLMMessage("system", "You parse briefs."), LLMMessage("user", "a brief")),
        "json_schema": SCHEMA,
        "max_output_tokens": 256,
        "purpose": "brief_parsing",
    }
    defaults.update(overrides)
    return LLMRequest(**defaults)


def _client(handler: Any, **overrides: Any) -> OllamaLLMClient:
    return OllamaLLMClient(
        model=overrides.pop("model", "llama3.1:8b"),
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        **overrides,
    )


def _answer(content: str, **extra: Any) -> httpx.Response:
    body = {
        "model": "llama3.1:8b",
        "done_reason": "stop",
        "message": {"role": "assistant", "content": content},
        "prompt_eval_count": 1200,
        "eval_count": 64,
        "total_duration": 4_500_000_000,
    }
    body.update(extra)
    return httpx.Response(200, json=body)


def test_it_satisfies_the_port_it_claims() -> None:
    """Structural, because the port is a Protocol and nothing inherits from it."""
    assert isinstance(_client(lambda r: _answer("{}")), LLMClient)


def test_a_schema_constrained_answer_comes_back_parsed() -> None:
    call = _client(lambda r: _answer('{"summary":"clip gameplay"}')).complete(_request())

    assert call.result.parsed == {"summary": "clip gameplay"}
    assert call.result.finish_reason == "end_turn"
    # Prefixed, so a row in ``ethical_reviews`` can be asked "was this decided
    # locally" - see the adapter's ``model_id``.
    assert call.result.model.startswith("ollama:")


def test_temperature_is_sent_because_here_it_can_be() -> None:
    """The opposite of the hosted adapter, and for a stated reason.

    Left unset, Ollama applies the model's own default - which is not 0 - and a
    gate that classifies the same brief differently on two runs is not a gate.
    """
    sent: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        sent.update(json.loads(request.content))
        return _answer('{"summary":"x"}')

    _client(handler).complete(_request())

    assert sent["options"]["temperature"] == 0.0
    assert sent["options"]["num_predict"] == 256
    # No thinking headroom is added: there is no separate thinking budget to
    # pay for, so the caller's number goes through unchanged.
    assert sent["stream"] is False
    assert sent["format"] == SCHEMA


def test_think_is_sent_only_when_it_was_set() -> None:
    """A model with no thinking mode must be asked exactly what it always was;
    ``think: false`` is for the ones that write their thinking before the
    answer, which on a CPU is most of the time an answer takes."""
    sent: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return _answer('{"summary":"x"}')

    _client(handler).complete(_request())
    _client(handler, think=False).complete(_request())

    assert "think" not in sent[0]
    assert sent[1]["think"] is False


def test_a_schema_the_server_cannot_compile_is_retried_without_it() -> None:
    attempts: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        attempts.append(body)
        if "format" in body:
            return httpx.Response(
                400, json={"error": "invalid format: failed to compile grammar for schema"}
            )
        return _answer('```json\n{"summary":"fenced"}\n```')

    call = _client(handler).complete(_request())

    assert len(attempts) == 2
    # The guarantee is gone, so the instruction has to carry the field names.
    assert "JSON Schema" in attempts[1]["messages"][0]["content"]
    # And a fenced answer is a formatted answer, not a malformed one.
    assert call.result.parsed == {"summary": "fenced"}


def test_a_truncated_answer_is_reported_rather_than_repaired() -> None:
    call = _client(lambda r: _answer('{"summary":"cut o', done_reason="length")).complete(
        _request()
    )

    assert call.result.was_truncated is True
    # Never half-parsed: half a RulesSpec validates to something more
    # permissive than the brief said.
    assert call.result.parsed is None


def test_an_empty_answer_is_a_refusal_and_never_an_approval() -> None:
    """There is no refusal channel on a local model, so this is the refusal."""
    with pytest.raises(ProviderError, match="returned no text"):
        _client(lambda r: _answer("   ")).complete(_request())


def test_a_model_nobody_pulled_is_configuration_not_weather() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            404, json={"error": "model 'llama3.1:8b' not found, try pulling it first"}
        )

    with pytest.raises(ConfigurationError, match="not installed") as caught:
        _client(handler).complete(_request())

    assert "ollama pull" in str(caught.value.context["remediation"])


def test_no_server_is_unavailable_which_is_the_retryable_kind() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    with pytest.raises(ProviderUnavailableError, match="No Ollama server"):
        _client(handler).complete(_request())


def test_a_server_error_is_unavailable_and_a_bad_request_is_not() -> None:
    with pytest.raises(ProviderUnavailableError):
        _client(lambda r: httpx.Response(500, json={"error": "out of memory"})).complete(_request())

    def bad_request(request: httpx.Request) -> httpx.Response:
        return httpx.Response(422, json={"error": "messages must not be empty"})

    with pytest.raises(ProviderError, match="refused the request"):
        _client(bad_request).complete(_request(json_schema=None))


def test_a_pdf_is_refused_rather_than_silently_dropped() -> None:
    with pytest.raises(ProviderError, match="cannot read a PDF"):
        _client(lambda r: _answer("{}")).complete(
            _request(
                messages=(LLMMessage("user", "read this"),),
                json_schema=None,
                documents=(LLMDocument(b"%PDF-1.4 ...", name="brief.pdf"),),
            )
        )


def test_an_image_rides_on_the_first_user_turn() -> None:
    sent: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        sent.update(json.loads(request.content))
        return _answer("a screenshot of a campaign")

    _client(handler).complete(
        _request(
            messages=(LLMMessage("system", "s"), LLMMessage("user", "read this")),
            json_schema=None,
            images=(LLMImage(b"\xff\xd8\xff not really a jpeg", media_type="image/jpeg"),),
        )
    )

    # Index 1: the system turn is first, and the instruction is on the user's.
    assert sent["messages"][1]["role"] == "user"
    assert len(sent["messages"][1]["images"]) == 1


def test_the_call_costs_nothing_and_that_zero_is_measured() -> None:
    call = _client(lambda r: _answer('{"summary":"x"}')).complete(_request())

    assert call.usage.cost.is_zero
    # ``is_estimate`` means "derived from a price table". This is not an
    # estimate of a cost - it is the cost, and it is nothing.
    assert call.usage.is_estimate is False
    assert call.usage.units["input_tokens"] == 1200
    assert call.usage.units["output_tokens"] == 64
    # The number that says whether a free model is actually usable.
    assert call.usage.units["total_duration_ms"] == 4500


def test_an_unnamed_model_is_refused_at_construction() -> None:
    with pytest.raises(ConfigurationError, match="No local model"):
        OllamaLLMClient(model="  ")
