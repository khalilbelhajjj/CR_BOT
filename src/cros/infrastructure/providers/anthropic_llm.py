"""Claude behind the ``LLMClient`` port (SPEC 23, open question 5).

The two callers are both gates. ``LLMBriefParser`` turns a brief into the
``RulesSpec`` every downstream decision reads, and ``EthicalGate`` decides
whether CROS engages with a campaign at all. That shapes every choice here:
when this adapter is unsure, it raises. There is no path through this file that
turns a failure into a permissive answer (SPEC 49).

Four things about the current Claude API that this adapter has to reconcile
with a port written before it, each of which would be a silent defect if
absorbed quietly:

* **``temperature`` cannot be sent.** ``LLMRequest.temperature`` defaults to 0
  because "a gate that classifies the same brief differently on two runs is not
  a gate". Current Claude models removed the sampling parameters entirely and
  reject them with a 400. So the port's *intent* is satisfied by construction
  and its *parameter* is unsendable. A non-default value is refused rather than
  dropped: silently ignoring a caller's request for variance would make the
  request a lie, and nothing in CROS asks for one today.

* **``max_tokens`` bounds thinking *and* answer together.** The port's
  ``max_output_tokens`` means "how much answer" - the ethical gate asks for 512.
  Thinking is on by default on this model family, so sending 512 straight
  through would spend the answer budget on reasoning and truncate the verdict.
  The adapter adds :data:`THINKING_HEADROOM` on top of what the caller asked
  for, so the caller still gets the answer budget it requested.

* **A refusal is a 200, not an exception.** Safety classifiers can decline a
  request: HTTP 200, ``stop_reason: "refusal"``, and an empty or partial
  ``content``. Code that reads ``content[0]`` unconditionally would crash, and
  code that treated the empty result as "nothing objectionable found" would
  invert the ethical gate. It is mapped to ``ProviderError``.

* **Truncation is not a short answer.** ``stop_reason: "max_tokens"`` is passed
  through as the port's ``finish_reason`` so ``LLMResponse.was_truncated``
  fires and the caller refuses, rather than validating half a JSON document.

**Cost is measured, never estimated.** ``economic_policy.yaml`` carries a
recipe estimate for a brief parse (``llm_brief_parse``, 0.004); this adapter
reports what the call *actually* cost from the token counts the API returned,
with ``is_estimate=False``. That difference is the whole point of carrying both
(V7 correction #7): it is what makes the recipe estimate correctable instead of
permanent.
"""

from __future__ import annotations

import base64
import json
import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Final

from cros.core.domain.enums import CostCategory
from cros.core.errors import (
    ConfigurationError,
    ProviderCreditError,
    ProviderError,
    ProviderUnavailableError,
)
from cros.core.logging import get_logger
from cros.core.ports.llm import LLMRequest, LLMResponse
from cros.core.ports.usage import Money, ProviderCall, Usage

logger = get_logger(__name__)

PROVIDER: Final[str] = "anthropic"

#: Tokens of headroom added to the caller's ``max_output_tokens`` to pay for
#: thinking. Generous on purpose: an under-sized budget does not degrade
#: gracefully, it truncates a verdict mid-JSON, and the tokens are only billed
#: if they are actually used.
THINKING_HEADROOM: Final[int] = 4096


@dataclass(frozen=True, slots=True)
class ModelPrice:
    """List price per million tokens, as published.

    Facts checkable against an invoice, which is the standard
    ``economic_policy.yaml`` holds every other price to. Recorded per model
    because the adapter bills what it actually used, not what a recipe guessed.
    """

    input_per_mtok: Decimal
    output_per_mtok: Decimal


#: Published multipliers on the input rate. A cache write costs more than a
#: fresh read and a cache read costs far less; carrying them means the cost
#: stays correct if prompt caching is ever switched on, instead of quietly
#: under-reporting from the day it is.
CACHE_WRITE_MULTIPLIER: Final[Decimal] = Decimal("1.25")
CACHE_READ_MULTIPLIER: Final[Decimal] = Decimal("0.10")


#: Published list prices, USD per million tokens, as of 2026-08-18.
#: A model absent from this table cannot be priced, and an unpriceable call is
#: refused at construction rather than billed as zero - a fabricated zero is
#: the exact failure this project refuses everywhere else.
PRICES: Final[dict[str, ModelPrice]] = {
    "claude-opus-5": ModelPrice(Decimal("5"), Decimal("25")),
    "claude-opus-4-8": ModelPrice(Decimal("5"), Decimal("25")),
    "claude-opus-4-7": ModelPrice(Decimal("5"), Decimal("25")),
    "claude-sonnet-5": ModelPrice(Decimal("3"), Decimal("15")),
    "claude-sonnet-4-6": ModelPrice(Decimal("3"), Decimal("15")),
    "claude-haiku-4-5": ModelPrice(Decimal("1"), Decimal("5")),
    "claude-fable-5": ModelPrice(Decimal("10"), Decimal("50")),
}

_MILLION: Final[Decimal] = Decimal("1000000")

#: Effort levels the API accepts. Checked here so a typo in ``.env`` fails at
#: start-up with the valid set, rather than as a 400 on the first campaign.
_EFFORTS: Final[frozenset[str]] = frozenset({"low", "medium", "high", "xhigh", "max"})


class AnthropicLLMClient:
    """``LLMClient`` against the Anthropic Messages API.

    Constructed with an explicit key and model - nothing is read from the
    ambient environment here, so a test cannot accidentally reach the network
    and a worker cannot accidentally run on someone's personal key. The
    settings-driven construction lives in
    :func:`cros.infrastructure.providers.wiring.build_llm_client`.
    """

    def __init__(
        self,
        api_key: str,
        *,
        model: str = "claude-opus-5",
        effort: str = "medium",
        thinking_headroom: int = THINKING_HEADROOM,
        price: ModelPrice | None = None,
        timeout_s: float = 120.0,
        max_retries: int = 2,
        client: Any | None = None,
    ) -> None:
        if not api_key:
            raise ConfigurationError(
                "No Anthropic API key was supplied",
                remediation="set CROS_ANTHROPIC_API_KEY",
            )
        if effort not in _EFFORTS:
            raise ConfigurationError(
                f"Unknown effort level {effort!r}",
                known=sorted(_EFFORTS),
            )

        resolved = price or PRICES.get(model)
        if resolved is None:
            raise ConfigurationError(
                f"No published price is on file for model {model!r}, so its calls "
                "could not be costed",
                known=sorted(PRICES),
                remediation="use a listed model, or supply price= explicitly",
            )

        self._model = model
        self._effort = effort
        self._headroom = thinking_headroom
        self._price = resolved
        self._client = (
            client
            if client is not None
            else _build_sdk_client(api_key, timeout_s=timeout_s, max_retries=max_retries)
        )

    @property
    def model_id(self) -> str:
        """Identity persisted beside every decision this model influenced.

        The bare model id and nothing else. Effort and headroom change what a
        call costs and how long it takes, not which weights answered - folding
        them in would make ``ethical_reviews.llm_model`` disagree with itself
        across two runs that reached the same verdict for the same reason.
        """
        return self._model

    def complete(self, request: LLMRequest) -> ProviderCall[LLMResponse]:
        """Run one completion. Raises rather than returning a usable-looking dud."""
        if request.temperature != 0.0:
            raise ProviderError(
                "This model does not accept a sampling temperature; it was removed "
                "from the API. Refusing rather than silently ignoring the request.",
                provider=PROVIDER,
                model=self._model,
                requested_temperature=str(request.temperature),
            )

        payload = self._payload(request)
        started = time.monotonic()
        try:
            message = self._client.messages.create(**payload)
        except Exception as exc:
            if _is_schema_refusal(exc) and "format" in payload.get("output_config", {}):
                # The schema was the problem, not the request. Ask again without
                # it rather than failing the campaign - see _retry_unconstrained.
                message = self._retry_unconstrained(payload, request, exc)
            else:
                # Every other SDK failure becomes one of the port's two kinds.
                # Nothing escapes as a raw vendor exception, nothing is swallowed.
                raise _translate(exc, model=self._model, purpose=request.purpose) from exc
        latency_ms = int((time.monotonic() - started) * 1000)

        response = self._read(message, request)
        usage = self._usage(message, latency_ms)

        logger.info(
            "llm.completed",
            provider=PROVIDER,
            model=self._model,
            purpose=request.purpose,
            finish_reason=response.finish_reason,
            cost=str(usage.cost.amount),
            latency_ms=latency_ms,
        )
        return ProviderCall(result=response, usage=usage, raw={"id": _message_id(message)})

    # =========================================================================
    # Request
    # =========================================================================

    def _retry_unconstrained(
        self, payload: dict[str, Any], request: LLMRequest, cause: Exception
    ) -> Any:
        """Ask again without the schema, once, when the schema was refused.

        **Why this is a fallback and not a failure.** ``RulesSpec`` has enough
        optional fields that pydantic emits thirty-one ``anyOf`` branches, and
        the API compiles a constrained-decoding grammar from those; past a size
        it declines. The refusal is about the *shape of the request*, not about
        the brief - so failing the campaign here would park a perfectly good
        brief for a reason that has nothing to do with it.

        **What is lost, and why it is safe to lose.** The schema is a hint about
        the shape of an answer. The guarantee has always been local validation:
        ``LLMBriefParser`` builds a ``RulesSpec`` from whatever comes back, and a
        malformed one raises and routes the campaign to REVIEW_REQUIRED. A model
        answering prose therefore cannot produce a permissive parse - it produces
        a human looking at it (SPEC 49).

        **Once, and loudly.** No loop: if the unconstrained call fails too, the
        original refusal is what the caller sees, because that is the one that
        explains the problem. The warning names the schema so this shows up as
        an operating fact rather than as a mysteriously expensive campaign.
        """
        logger.warning(
            "llm.schema_refused_retrying_unconstrained",
            provider=PROVIDER,
            model=self._model,
            purpose=request.purpose,
            detail=str(cause)[:200],
            consequence="the answer is validated locally instead of by the API",
        )
        unconstrained = dict(payload)
        config = dict(unconstrained.get("output_config", {}))
        config.pop("format", None)
        unconstrained["output_config"] = config

        # The schema has to move into the prompt, and this is the part that is
        # easy to miss: the callers' instructions already say "matching the
        # supplied schema", and until now the only thing supplying it was the
        # field just removed. Without this the model answers a *plausible*
        # shape - `rate_per_views`, `total_budget`, `model_type: "CPM"` - which
        # then fails RulesSpec validation and parks a good brief.
        if request.json_schema is not None:
            unconstrained["system"] = _with_schema(payload.get("system", ""), request.json_schema)

        try:
            return self._client.messages.create(**unconstrained)
        except Exception as exc:
            raise _translate(exc, model=self._model, purpose=request.purpose) from exc

    def _payload(self, request: LLMRequest) -> dict[str, Any]:
        """Build the request body.

        System messages are hoisted out of ``messages`` into the top-level
        ``system`` field, which is where this API expects them - a ``system``
        role inside ``messages`` means something different here (a
        mid-conversation operator instruction) and is not what the callers mean.
        """
        system = "\n\n".join(m.content for m in request.messages if m.role == "system")
        # ``content`` is a string for a text-only turn and a list of blocks once
        # images are attached below, which is what this API accepts for both.
        turns: list[dict[str, Any]] = [
            {"role": m.role, "content": m.content} for m in request.messages if m.role != "system"
        ]
        if not turns:
            raise ProviderError(
                "The request carries no user turn",
                provider=PROVIDER,
                purpose=request.purpose,
            )

        if request.attachments:
            # Files before the text, which is what this API is documented to
            # work best with, and on the first user turn because that is the
            # one the caller wrote the instruction in.
            first = turns[0]
            first["content"] = [
                *(
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": image.media_type,
                            "data": base64.b64encode(image.data).decode("ascii"),
                        },
                    }
                    for image in request.images
                ),
                *(
                    {
                        "type": "document",
                        "source": {
                            "type": "base64",
                            "media_type": document.media_type,
                            "data": base64.b64encode(document.data).decode("ascii"),
                        },
                    }
                    for document in request.documents
                ),
                {"type": "text", "text": str(first["content"])},
            ]

        output_config: dict[str, Any] = {"effort": self._effort}
        if request.json_schema is not None:
            # Schema-constrained rather than "please answer in JSON": the
            # parser and the gate both validate what comes back, and a model
            # that free-forms prose around its JSON turns a decision into a
            # parsing problem.
            output_config["format"] = {
                "type": "json_schema",
                "schema": _accepted_schema(request.json_schema),
            }

        payload: dict[str, Any] = {
            "model": self._model,
            # The caller's answer budget plus room to think. See the module
            # docstring - this is the one place the adapter does not pass a
            # caller's number through unchanged, and it is additive so the
            # caller still gets what it asked for.
            "max_tokens": request.max_output_tokens + self._headroom,
            "messages": turns,
            "output_config": output_config,
        }
        if system:
            payload["system"] = system
        if request.stop:
            payload["stop_sequences"] = list(request.stop)
        return payload

    # =========================================================================
    # Response
    # =========================================================================

    def _read(self, message: Any, request: LLMRequest) -> LLMResponse:
        stop_reason = getattr(message, "stop_reason", None) or "end_turn"

        if stop_reason == "refusal":
            # A 200 that means no. Never an approval, and never an empty
            # verdict that a caller might read as "nothing found".
            raise ProviderError(
                "The model declined to answer this request",
                provider=PROVIDER,
                model=self._model,
                purpose=request.purpose,
                category=_refusal_category(message),
            )

        text = "".join(
            block.text
            for block in getattr(message, "content", [])
            if getattr(block, "type", None) == "text"
        )

        # Truncation is reported, not repaired. The port's ``was_truncated``
        # turns this into a refusal at the caller, which is right: half a
        # RulesSpec validates to something more permissive than the brief said.
        if stop_reason != "max_tokens" and not text.strip():
            raise ProviderError(
                "The model returned no text",
                provider=PROVIDER,
                model=self._model,
                purpose=request.purpose,
                stop_reason=stop_reason,
            )

        parsed: dict[str, Any] | None = None
        if request.json_schema is not None and stop_reason != "max_tokens":
            try:
                loaded = json.loads(_unfenced(text))
            except json.JSONDecodeError as exc:
                raise ProviderError(
                    "The model's answer was requested as JSON and did not parse",
                    provider=PROVIDER,
                    model=self._model,
                    purpose=request.purpose,
                    detail=str(exc),
                ) from exc
            if not isinstance(loaded, dict):
                raise ProviderError(
                    "The model's JSON answer was not an object",
                    provider=PROVIDER,
                    model=self._model,
                    purpose=request.purpose,
                    got=type(loaded).__name__,
                )
            parsed = loaded

        return LLMResponse(
            text=text,
            model=str(getattr(message, "model", self._model)),
            finish_reason=str(stop_reason),
            parsed=parsed,
        )

    def _usage(self, message: Any, latency_ms: int) -> Usage:
        """What the call actually consumed, priced at the published rate."""
        raw = getattr(message, "usage", None)
        counts = {
            "input_tokens": _count(raw, "input_tokens"),
            "output_tokens": _count(raw, "output_tokens"),
            "cache_write_tokens": _count(raw, "cache_creation_input_tokens"),
            "cache_read_tokens": _count(raw, "cache_read_input_tokens"),
        }
        price = self._price
        amount = (
            counts["input_tokens"] * price.input_per_mtok
            + counts["output_tokens"] * price.output_per_mtok
            + counts["cache_write_tokens"] * price.input_per_mtok * CACHE_WRITE_MULTIPLIER
            + counts["cache_read_tokens"] * price.input_per_mtok * CACHE_READ_MULTIPLIER
        ) / _MILLION

        return Usage(
            provider=PROVIDER,
            category=CostCategory.LLM,
            cost=Money(amount),
            # Measured from the counts the API returned, not derived from a
            # recipe. This is the ``amount_actual`` side of V7 #7.
            is_estimate=False,
            units=dict(counts),
            provider_request_id=_message_id(message),
            latency_ms=latency_ms,
            model=self._model,
        )


# =============================================================================
# Helpers
# =============================================================================


def _build_sdk_client(api_key: str, *, timeout_s: float, max_retries: int) -> Any:
    """Import and construct the SDK, or refuse with what to install.

    ``ProviderUnavailableError`` and not ``ProviderError``: a missing package
    is a statement about this machine, not about the brief. The pipeline steps
    re-raise it without failing the campaign, exactly as the whisper adapter's
    absence does not fail an asset.
    """
    try:
        from anthropic import Anthropic
    except ImportError as exc:  # pragma: no cover - exercised by absence
        raise ProviderUnavailableError(
            "The anthropic package is not installed",
            provider=PROVIDER,
            remediation="pip install 'cros[llm]'",
        ) from exc
    return Anthropic(api_key=api_key, timeout=timeout_s, max_retries=max_retries)


#: What an exhausted account says. Anthropic returns this as a 400 with the
#: reason in the message, so there is no code to switch on. Kept lowercase and
#: matched as substrings against the lowered message.
_CREDIT_PHRASES: Final[tuple[str, ...]] = (
    "credit balance is too low",
    "insufficient credit",
    "purchase credits",
    "plans & billing",
    "payment required",
)


def _translate(exc: Exception, *, model: str, purpose: str) -> ProviderError:
    """Map an SDK exception onto the port's two failure kinds.

    The split is what the caller does next. ``ProviderUnavailableError`` means
    "try again later, nothing was decided"; ``ProviderError`` means the
    provider answered and the answer is unusable. Both refuse - neither
    approves - but only the first is worth retrying.

    Matched on class name rather than by importing the SDK's exception types,
    so this stays importable and testable with the package absent.
    """
    name = type(exc).__name__
    detail_lower = str(exc).lower()
    # A rate limit is checked first and deliberately: an organisation that has
    # hit a spend cap is throttled, not broke, and calling that "out of credit"
    # would send the operator to a billing page to fix something a wait fixes.
    if name != "RateLimitError" and any(phrase in detail_lower for phrase in _CREDIT_PHRASES):
        # **Matched on the message, because the status code does not say it.**
        # An exhausted account is an ordinary 400 `invalid_request_error` with
        # the reason in prose, indistinguishable by status from a malformed
        # request - so the prose is what there is to read. A phrase that stops
        # matching costs a credit refusal its own name and nothing else: it
        # falls back to the ProviderError below, which is where it used to go.
        return ProviderCreditError(
            "Anthropic refused the call: the account is out of credit",
            provider=PROVIDER,
            model=model,
            purpose=purpose,
            error=name,
            detail=str(exc),
            remediation="top up at console.anthropic.com, then /topup anthropic <balance>",
        )
    transient = {
        "APIConnectionError",
        "APITimeoutError",
        "RateLimitError",
        "InternalServerError",
        "APIStatusError",
    }
    detail = str(exc)
    status = getattr(exc, "status_code", None)

    if name in transient and not (isinstance(status, int) and 400 <= status < 500):
        return ProviderUnavailableError(
            "The Anthropic API could not be reached or was overloaded",
            provider=PROVIDER,
            model=model,
            purpose=purpose,
            error=name,
            detail=detail,
        )
    return ProviderError(
        "The Anthropic API refused the request",
        provider=PROVIDER,
        model=model,
        purpose=purpose,
        error=name,
        detail=detail,
    )


def _count(usage: Any, field: str) -> Decimal:
    value = getattr(usage, field, None) if usage is not None else None
    return Decimal(int(value)) if isinstance(value, int) else Decimal(0)


def _message_id(message: Any) -> str | None:
    value = getattr(message, "id", None)
    return str(value) if value else None


def _refusal_category(message: Any) -> str:
    details = getattr(message, "stop_details", None)
    category = getattr(details, "category", None) if details is not None else None
    return str(category) if category else "unspecified"


def _with_schema(system: str, schema: dict[str, Any]) -> str:
    """The system prompt, with the schema spelled out in it.

    Only used on the unconstrained path. The full schema goes in rather than a
    summary: field *names* are the thing the model gets wrong without it, and
    the difference between a summary and the schema is a few hundred tokens
    against a campaign that would otherwise be parked for nothing.
    """
    instruction = (
        "The JSON object you return must match this JSON Schema exactly. Use "
        "these field names and no others; omit a field rather than renaming it."
    )
    rendered = json.dumps(schema, separators=(",", ":"))
    return (
        "\n\n".join([system, instruction, rendered])
        if system
        else ("\n\n".join([instruction, rendered]))
    )


def _is_schema_refusal(exc: Exception) -> bool:
    """Whether this 400 is about the schema rather than about the request.

    Matched on the message because the API has no machine-readable code for it.
    Deliberately narrow: a false positive here would silently drop constrained
    decoding for a request that could have used it, so only the two things the
    validator actually says are matched.
    """
    detail = str(exc).lower()
    if "invalid_request_error" not in detail and "400" not in detail:
        return False
    return "schema" in detail or "compiled grammar" in detail


def _unfenced(text: str) -> str:
    """JSON out of a Markdown code fence, if it arrived in one.

    Only needed on the unconstrained path: a model told to answer in JSON very
    often answers ```json\n{...}\n```, and that is not a malformed answer, it
    is a formatted one. Stripping it here rather than in each caller keeps
    "the model did not answer in JSON" meaning what it says.
    """
    stripped = text.strip()
    if not stripped.startswith("```"):
        return stripped
    # Drop the opening fence line, which may carry a language tag.
    _, _, body = stripped.partition("\n")
    body = body.rstrip()
    if body.endswith("```"):
        body = body[: -len("```")]
    return body.strip()


# =============================================================================
# The schema dialect this API accepts
# =============================================================================

#: JSON Schema keywords this API's structured-output validator rejects.
#:
#: Every one of them is a *validation* keyword - it constrains a value that
#: already has the right shape. None is structural: nothing here changes which
#: fields exist, what type they are, or which are required, and that is the part
#: a model actually needs in order to answer in the right form.
#:
#: Found one 400 at a time against the real API, because the validator reports
#: only the first keyword it objects to.
_UNSUPPORTED_KEYWORDS: Final[frozenset[str]] = frozenset(
    {
        # Numbers
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
        # Strings
        "minLength",
        "maxLength",
        # Arrays
        "minItems",
        "maxItems",
        "uniqueItems",
        # Objects
        "minProperties",
        "maxProperties",
    }
)

#: Regex constructs the validator cannot compile even where ``pattern`` itself
#: is accepted. Its engine is RE2-shaped: linear-time, and therefore without the
#: backtracking that lookarounds and backreferences need. Python's ``re``
#: compiles all of them happily, which is exactly why this went unnoticed.
_UNSUPPORTED_REGEX: Final[tuple[str, ...]] = ("(?=", "(?!", "(?<=", "(?<!", "(?P=")


def _accepted_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """The caller's schema, reduced to what this API will actually accept.

    **Found by the first real call the front of the pipeline ever made**, which
    is to say it had never worked. ``RulesSpec`` has ``Decimal`` fields;
    pydantic generates a pattern carrying a negative lookahead for each of them;
    the validator's regex engine cannot compile a lookahead; and so every
    request carrying a payout rate came back 400. Behind that sat a second one:
    ``Field(ge=0)`` becomes ``minimum``, which this dialect does not accept on
    integers either.

    No test could see either failure. A fake client validates nothing, so the
    suite was green against a schema no server would ever have accepted - the
    M4 and M6 lesson for the third time, the first two having been about an
    FFmpeg filtergraph and a presigned URL.

    **Dropping these is a repair rather than a workaround**, because of where
    validation actually happens. A schema handed to a model is a *hint* about
    the shape of an answer. The guarantee is ``RulesSpec`` validating what comes
    back, in this process, where a negative rate or an out-of-range integer is
    refused whatever the model was told. Losing a hint costs a retry at worst;
    losing the request costs the entire pipeline.

    Structure is never touched. ``type``, ``properties``, ``required``,
    ``items``, ``enum``, ``anyOf`` and ``$ref`` pass through unchanged.
    """
    dropped: list[str] = []
    cleaned: dict[str, Any] = _reduce(schema, dropped)
    if dropped:
        logger.debug(
            "llm.schema_reduced",
            provider=PROVIDER,
            dropped=sorted(set(dropped)),
            reason="this API's structured-output dialect rejects these keywords",
        )
    return cleaned


def _reduce(node: Any, dropped: list[str]) -> Any:
    """Walk a schema, copying it, leaving out what would be refused.

    Copies rather than mutates: the caller's schema is usually a module-level
    constant or a cached pydantic result, and reaching into it would quietly
    weaken every later use of the same object - including the local validation
    that is the actual guarantee.
    """
    if isinstance(node, dict):
        out: dict[str, Any] = {}
        for key, value in node.items():
            if key in _UNSUPPORTED_KEYWORDS:
                dropped.append(key)
                continue
            if (
                key == "pattern"
                and isinstance(value, str)
                and any(token in value for token in _UNSUPPORTED_REGEX)
            ):
                dropped.append(key)
                continue
            out[key] = _reduce(value, dropped)
        return out
    if isinstance(node, list):
        return [_reduce(item, dropped) for item in node]
    return node
