"""The Claude adapter's failure contract (SPEC 23, SPEC 49).

Both callers of this port are gates, so the property under test throughout is
the same one: **no path through this adapter turns a failure into an answer.**
A refusal, a truncation, an unparseable body and an unreachable API must each
surface as an exception a caller refuses on - never as an empty verdict or a
half-populated spec, both of which read downstream as "the brief imposed no
constraints".

The SDK is stubbed here. That is enough to pin the contract and is explicitly
*not* enough to trust the adapter - the M4 lesson holds, and the real end-to-end
run against the live API is recorded in NEXT_SESSION.
"""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

import pytest

from cros.core.errors import (
    ConfigurationError,
    CrosError,
    ProviderCreditError,
    ProviderError,
    ProviderUnavailableError,
)
from cros.core.ports.llm import LLMMessage, LLMRequest
from cros.infrastructure.providers.anthropic_llm import AnthropicLLMClient

pytestmark = pytest.mark.unit

SCHEMA = {
    "type": "object",
    "properties": {"verdict": {"type": "string"}},
    "required": ["verdict"],
    "additionalProperties": False,
}


class _Block:
    def __init__(self, text: str) -> None:
        self.type = "text"
        self.text = text


class _Usage:
    def __init__(self, input_tokens: int = 1000, output_tokens: int = 200) -> None:
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.cache_creation_input_tokens = 0
        self.cache_read_input_tokens = 0


class _Message:
    def __init__(
        self,
        text: str = '{"verdict": "APPROVE"}',
        *,
        stop_reason: str = "end_turn",
        usage: _Usage | None = None,
        stop_details: Any = None,
    ) -> None:
        self.id = "msg_test"
        self.model = "claude-opus-5"
        self.content = [_Block(text)] if text else []
        self.stop_reason = stop_reason
        self.usage = usage or _Usage()
        self.stop_details = stop_details


class _Messages:
    def __init__(self, outcome: Any) -> None:
        self._outcome = outcome
        self.calls: list[dict[str, Any]] = []

    def create(self, **payload: Any) -> Any:
        self.calls.append(payload)
        if isinstance(self._outcome, Exception):
            raise self._outcome
        return self._outcome


class _Client:
    def __init__(self, outcome: Any) -> None:
        self.messages = _Messages(outcome)


def _client(outcome: Any = None, **kwargs: Any) -> AnthropicLLMClient:
    return AnthropicLLMClient(
        "test-key", client=_Client(outcome if outcome is not None else _Message()), **kwargs
    )


def _request(**overrides: Any) -> LLMRequest:
    defaults: dict[str, Any] = {
        "messages": (
            LLMMessage(role="system", content="You are a gate."),
            LLMMessage(role="user", content="Is this brief acceptable?"),
        ),
        "max_output_tokens": 512,
        "json_schema": SCHEMA,
        "purpose": "ethical_review",
    }
    defaults.update(overrides)
    return LLMRequest(**defaults)


# =============================================================================
# Refusing rather than answering
# =============================================================================


class TestFailureIsNeverApproval:
    def test_a_model_refusal_raises(self) -> None:
        """A safety decline arrives as HTTP 200 with empty content.

        Read naively that is "the model found nothing to object to", which is
        the exact inversion the ethical gate cannot survive.
        """
        message = _Message("", stop_reason="refusal")
        with pytest.raises(ProviderError, match="declined"):
            _client(message).complete(_request())

    def test_a_truncated_answer_is_reported_as_truncated(self) -> None:
        """Half a JSON document must not be validated as a whole one.

        The adapter does not raise here - it hands back the port's
        ``finish_reason`` so ``LLMResponse.was_truncated`` fires and the caller
        refuses with a message about raising the budget.
        """
        message = _Message('{"verdict": "APP', stop_reason="max_tokens")
        call = _client(message).complete(_request())

        assert call.result.finish_reason == "max_tokens"
        assert call.result.was_truncated
        # Deliberately not parsed: parsing a truncated body either fails or,
        # worse, succeeds on a prefix that happens to be valid JSON.
        assert call.result.parsed is None

    def test_an_unparseable_json_answer_raises(self) -> None:
        message = _Message("I think this brief is fine, actually.")
        with pytest.raises(ProviderError, match="did not parse"):
            _client(message).complete(_request())

    def test_a_json_answer_that_is_not_an_object_raises(self) -> None:
        with pytest.raises(ProviderError, match="not an object"):
            _client(_Message("[1, 2, 3]")).complete(_request())

    def test_an_empty_answer_raises(self) -> None:
        with pytest.raises(ProviderError, match="no text"):
            _client(_Message("")).complete(_request())

    @pytest.mark.parametrize(
        "error_name",
        ["APIConnectionError", "APITimeoutError", "RateLimitError", "InternalServerError"],
    )
    def test_transport_failures_are_unavailable_not_refusals(self, error_name: str) -> None:
        """ "Try again later" and "the answer is unusable" are different facts.

        Only the first is worth retrying, and neither is an approval.
        """
        exc = type(error_name, (Exception,), {})("boom")
        with pytest.raises(ProviderUnavailableError):
            _client(exc).complete(_request())

    def test_an_unpaid_account_is_named_as_one(self) -> None:
        """The message the operator gets decides where they go to fix it.

        An exhausted account is an ordinary 400 with the reason in prose, so
        without this it reads as "the API refused the request" - which sends
        somebody to look at the brief, the schema, the model, and never at the
        billing page. Found on 2026-09-08 from the other end: an account sat
        0.17 USD unpaid and the only evidence was campaigns stuck at a gate.
        """
        exc = type("APIStatusError", (Exception,), {})(
            "Your credit balance is too low to access the Anthropic API"
        )
        exc.status_code = 400  # type: ignore[attr-defined]

        with pytest.raises(ProviderCreditError) as caught:
            _client(exc).complete(_request())
        assert caught.value.context["provider"] == "anthropic"
        assert "console.anthropic.com" in str(caught.value.context["remediation"])

    def test_a_spend_cap_is_a_rate_limit_and_not_a_debt(self) -> None:
        """An organisation throttled by its own cap is not broke, and sending
        the operator to a billing page to fix something a wait fixes is the
        false alarm that would make the real one ignorable."""
        exc = type("RateLimitError", (Exception,), {})("quota exceeded, please purchase credits")

        with pytest.raises(ProviderUnavailableError) as caught:
            _client(exc).complete(_request())
        assert not isinstance(caught.value, ProviderCreditError)

    def test_an_ordinary_bad_request_is_still_just_a_refusal(self) -> None:
        exc = type("APIStatusError", (Exception,), {})("messages.0: text content blocks required")
        exc.status_code = 400  # type: ignore[attr-defined]

        with pytest.raises(ProviderError) as caught:
            _client(exc).complete(_request())
        assert not isinstance(caught.value, ProviderCreditError)

    def test_a_client_error_is_not_reported_as_transient(self) -> None:
        """A 400 will fail identically forever; retrying it just spends money."""
        exc = type("APIStatusError", (Exception,), {})("bad request")
        exc.status_code = 400  # type: ignore[attr-defined]

        with pytest.raises(ProviderError) as caught:
            _client(exc).complete(_request())
        assert not isinstance(caught.value, ProviderUnavailableError)


# =============================================================================
# The request the port asks for vs the request this API accepts
# =============================================================================


class TestReconcilingPortAndApi:
    def test_a_sampling_temperature_is_refused_not_dropped(self) -> None:
        """The parameter was removed from the API; the port still carries it.

        Silently ignoring it would make the caller's request a lie. Nothing in
        CROS asks for variance today, so refusing costs nothing and keeps the
        day it does ask from being a silent no-op.
        """
        with pytest.raises(ProviderError, match="temperature"):
            _client().complete(_request(temperature=0.7))

    def test_the_default_temperature_is_never_sent(self) -> None:
        client = _client()
        client.complete(_request())

        payload = client._client.messages.calls[0]  # type: ignore[attr-defined]
        assert "temperature" not in payload
        assert "top_p" not in payload

    def test_thinking_headroom_is_added_to_the_callers_budget(self) -> None:
        """Thinking and the answer share one ceiling on this model family.

        The ethical gate asks for 512 tokens of verdict. Passing 512 straight
        through would spend most of it on reasoning and truncate the answer,
        so the headroom is added rather than carved out.
        """
        client = _client(thinking_headroom=4096)
        client.complete(_request(max_output_tokens=512))

        payload = client._client.messages.calls[0]  # type: ignore[attr-defined]
        assert payload["max_tokens"] == 512 + 4096

    def test_a_schema_is_sent_as_a_constraint_not_a_suggestion(self) -> None:
        client = _client()
        client.complete(_request())

        payload = client._client.messages.calls[0]  # type: ignore[attr-defined]
        assert payload["output_config"]["format"] == {
            "type": "json_schema",
            "schema": SCHEMA,
        }

    def test_system_turns_are_hoisted_out_of_the_message_list(self) -> None:
        """A ``system`` role inside ``messages`` means something else here.

        On this API it is a mid-conversation operator instruction, not the
        system prompt - which is not what either caller means by it.
        """
        client = _client()
        client.complete(_request())

        payload = client._client.messages.calls[0]  # type: ignore[attr-defined]
        assert payload["system"] == "You are a gate."
        assert [m["role"] for m in payload["messages"]] == ["user"]

    def test_a_request_with_no_user_turn_is_refused(self) -> None:
        with pytest.raises(ProviderError, match="no user turn"):
            _client().complete(
                _request(messages=(LLMMessage(role="system", content="only a system turn"),))
            )


# =============================================================================
# Cost
# =============================================================================


class TestCostIsMeasured:
    def test_cost_comes_from_the_tokens_the_api_reported(self) -> None:
        """Not from the recipe estimate in economic_policy.yaml.

        The gap between the two is what makes the estimate correctable
        (V7 #7); reporting the estimate here would close the loop on itself.
        """
        message = _Message(usage=_Usage(input_tokens=1_000_000, output_tokens=1_000_000))
        call = _client(message).complete(_request())

        # claude-opus-5 at $5/MTok in and $25/MTok out.
        assert call.usage.cost.amount == Decimal("30.000000")
        assert call.usage.is_estimate is False
        assert call.usage.model == "claude-opus-5"

    def test_the_token_counts_are_carried_for_the_invoice(self) -> None:
        message = _Message(usage=_Usage(input_tokens=1234, output_tokens=56))
        call = _client(message).complete(_request())

        assert call.usage.units["input_tokens"] == Decimal(1234)
        assert call.usage.units["output_tokens"] == Decimal(56)
        assert call.usage.provider_request_id == "msg_test"

    def test_an_unpriceable_model_is_refused_at_construction(self) -> None:
        """A call that cannot be costed is not billed as free.

        Refusing when the client is built means the failure lands at start-up
        with the list of known models, not on the first campaign as a zero in
        the ledger.
        """
        with pytest.raises(ConfigurationError, match="No published price"):
            AnthropicLLMClient("k", model="some-unlisted-model", client=_Client(_Message()))

    def test_an_explicit_price_admits_an_unlisted_model(self) -> None:
        from cros.infrastructure.providers.anthropic_llm import ModelPrice

        client = AnthropicLLMClient(
            "k",
            model="some-unlisted-model",
            price=ModelPrice(Decimal("1"), Decimal("2")),
            client=_Client(_Message(usage=_Usage(input_tokens=1_000_000, output_tokens=0))),
        )
        assert client.complete(_request()).usage.cost.amount == Decimal("1.000000")


# =============================================================================
# Identity and configuration
# =============================================================================


class TestIdentityAndConfig:
    def test_the_model_id_is_the_weights_not_the_settings(self) -> None:
        """``effort`` changes cost and latency, not which model answered.

        Folding it in would make ``ethical_reviews.llm_model`` disagree with
        itself across two runs that reached the same verdict for the same
        reason.
        """
        assert _client(effort="low").model_id == _client(effort="max").model_id == "claude-opus-5"

    def test_an_unknown_effort_is_refused_at_construction(self) -> None:
        with pytest.raises(ConfigurationError, match="effort"):
            _client(effort="turbo")

    def test_a_missing_key_is_refused(self) -> None:
        with pytest.raises(ConfigurationError, match="API key"):
            AnthropicLLMClient("", client=_Client(_Message()))

    def test_a_good_answer_is_parsed_for_the_caller(self) -> None:
        payload = {"verdict": "REVIEW_REQUIRED"}
        call = _client(_Message(json.dumps(payload))).complete(_request())

        assert call.result.parsed == payload
        assert not call.result.was_truncated


# =============================================================================
# The schema dialect, and what happens when the API refuses it
# =============================================================================
#
# Every test below exists because of a 400 from the real API, on the first call
# the front of the pipeline ever made. The suite was green the whole time: a
# fake client validates nothing, so none of this could be seen from here. That
# is the M4/M6 lesson for the third time, and these tests are the part of it
# that *can* be held down without the network.


class _Refusal(Exception):
    """What the SDK raises for a 400 the schema caused."""


def _schema_refusal(message: str) -> _Refusal:
    return _Refusal(
        f"Error code: 400 - {{'type': 'error', 'error': "
        f"{{'type': 'invalid_request_error', 'message': '{message}'}}}}"
    )


class _RefuseThenAccept:
    """Refuses the first call, accepts the second. Records both."""

    def __init__(self, error: Exception, then: Any) -> None:
        self._error = error
        self._then = then
        self.calls: list[dict[str, Any]] = []

    def create(self, **payload: Any) -> Any:
        self.calls.append(payload)
        if len(self.calls) == 1:
            raise self._error
        return self._then


class _TwoShotClient:
    def __init__(self, messages: Any) -> None:
        self.messages = messages


class TestTheSchemaIsReduced:
    def test_a_lookahead_pattern_is_removed(self) -> None:
        """Pydantic emits one for every ``Decimal``; the API's regex engine is
        RE2-shaped and cannot compile it. Every brief carrying a payout rate
        came back 400 until this."""
        client = _client()
        client.complete(
            _request(
                json_schema={
                    "type": "object",
                    "properties": {
                        "rate": {"type": "string", "pattern": r"^(?!^[-+.]*$)[+-]?0*\d*$"}
                    },
                }
            )
        )
        sent = client._client.messages.calls[0]["output_config"]["format"]["schema"]
        assert "pattern" not in sent["properties"]["rate"]

    def test_a_compilable_pattern_is_left_alone(self) -> None:
        """Narrowing every schema to the dumbest common denominator would
        quietly weaken constraints that work."""
        client = _client()
        client.complete(
            _request(
                json_schema={
                    "type": "object",
                    "properties": {"code": {"type": "string", "pattern": "^[A-Z]{3}$"}},
                }
            )
        )
        sent = client._client.messages.calls[0]["output_config"]["format"]["schema"]
        assert sent["properties"]["code"]["pattern"] == "^[A-Z]{3}$"

    def test_numeric_bounds_are_removed(self) -> None:
        """``Field(ge=0)`` becomes ``minimum``, which this dialect refuses on
        integers - the second 400, hiding behind the first."""
        client = _client()
        client.complete(
            _request(
                json_schema={
                    "type": "object",
                    "properties": {"count": {"type": "integer", "minimum": 0, "maximum": 10}},
                }
            )
        )
        sent = client._client.messages.calls[0]["output_config"]["format"]["schema"]
        assert sent["properties"]["count"] == {"type": "integer"}

    def test_structure_is_never_touched(self) -> None:
        """The part a model actually needs in order to answer in the right
        shape. Only validation keywords go."""
        schema = {
            "type": "object",
            "required": ["a"],
            "properties": {"a": {"type": "string", "minLength": 2}},
            "$defs": {"X": {"enum": ["one", "two"]}},
        }
        client = _client()
        client.complete(_request(json_schema=schema))

        sent = client._client.messages.calls[0]["output_config"]["format"]["schema"]
        assert sent["required"] == ["a"]
        assert sent["$defs"]["X"]["enum"] == ["one", "two"]
        assert sent["properties"]["a"]["type"] == "string"

    def test_the_caller_s_schema_is_not_mutated(self) -> None:
        """It is usually a module constant or a cached pydantic result, and the
        local validation built from it is the actual guarantee."""
        schema = {"type": "object", "properties": {"n": {"type": "integer", "minimum": 0}}}
        _client().complete(_request(json_schema=schema))
        assert schema["properties"]["n"]["minimum"] == 0


class TestFallingBackWhenTheGrammarIsTooLarge:
    """``RulesSpec`` has enough optional fields that the compiled grammar is
    refused outright. The brief is fine; the request shape is not."""

    def _retrying(self, answer: str = '{"verdict": "APPROVE"}') -> AnthropicLLMClient:
        messages = _RefuseThenAccept(
            _schema_refusal("The compiled grammar is too large"), _Message(answer)
        )
        return AnthropicLLMClient("test-key", client=_TwoShotClient(messages))

    def test_it_asks_again_without_the_schema(self) -> None:
        client = self._retrying()
        client.complete(_request())

        calls = client._client.messages.calls
        assert len(calls) == 2
        assert "format" in calls[0]["output_config"]
        assert "format" not in calls[1]["output_config"]

    def test_the_schema_moves_into_the_prompt(self) -> None:
        """The part that is easy to miss. The callers' instructions already say
        "matching the supplied schema", and the field just removed was the only
        thing supplying it - without this the model answers a plausible shape
        that then fails RulesSpec validation."""
        client = self._retrying()
        client.complete(_request())

        system = client._client.messages.calls[1]["system"]
        assert "You are a gate." in system
        assert "JSON Schema" in system
        assert json.dumps(SCHEMA, separators=(",", ":")) in system

    def test_a_fenced_answer_is_still_read(self) -> None:
        """An unconstrained model very often answers in a Markdown fence. That
        is a formatted answer, not a malformed one."""
        client = self._retrying('```json\n{"verdict": "APPROVE"}\n```')
        assert client.complete(_request()).result.parsed == {"verdict": "APPROVE"}

    def test_a_failure_unrelated_to_the_schema_does_not_retry(self) -> None:
        """A rate limit is not a reason to spend a second call."""
        client = _client(_Refusal("Error code: 429 - rate limited"))
        with pytest.raises(CrosError):
            client.complete(_request())
        assert len(client._client.messages.calls) == 1

    def test_a_request_with_no_schema_never_retries(self) -> None:
        messages = _RefuseThenAccept(_schema_refusal("schema is bad"), _Message())
        client = AnthropicLLMClient("test-key", client=_TwoShotClient(messages))
        with pytest.raises(CrosError):
            client.complete(_request(json_schema=None))
        assert len(messages.calls) == 1
