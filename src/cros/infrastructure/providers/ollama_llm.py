"""A local model behind the ``LLMClient`` port (SPEC 23, open question 5).

The free half of the parsing pipeline. Same port as ``anthropic_llm.py``, same
two callers - the brief parser and the ethical gate - and therefore the same
governing rule: **when this adapter is unsure, it raises.** There is no path
through this file that turns a failure into a permissive answer (SPEC 49). That
matters more here, not less, than it does for a hosted model: a local model is
weaker, so it declines to follow a schema more often, and the temptation to
"just take what it said" is exactly the corner that would let an unread brief
reach the economics engine as a spec with no constraints in it.

Five things about Ollama that this adapter has to reconcile with a port written
for hosted APIs:

* **``temperature`` is sendable, and is sent.** The opposite of the Anthropic
  adapter, which has to refuse it because the current Claude models removed
  sampling parameters. Here the port's default of 0 is passed through as
  ``options.temperature``, which is what actually makes a gate reproducible on
  a local model - left unset, Ollama applies the model's own default, which is
  not 0 and would make the same brief parse differently on two runs.

* **``num_predict`` is the answer budget, and there is no thinking to pay for.**
  So ``max_output_tokens`` goes through unchanged, with no headroom added. A
  local model that thinks out loud does it *inside* the answer, and the schema
  is what keeps that out - not a token allowance.

* **A schema is a grammar, and grammars fail to compile.** Ollama converts
  ``format`` into a constrained-decoding grammar, and the conversion rejects
  things a JSON Schema may legally contain - ``pattern``, ``$ref``, some
  ``anyOf`` shapes. That is a 400 on a request that is otherwise fine, so it is
  retried once *without* the schema and with the schema written into the
  system prompt instead, exactly as the Anthropic adapter does. What is lost is
  a guarantee; what is kept is the campaign, and the answer is still validated
  against ``RulesSpec`` afterwards, which is where the real refusal lives.

* **There is no refusal channel.** No ``stop_reason: "refusal"``, no safety
  classifier - a local model that will not answer returns an empty string with
  ``done_reason: "stop"``. An empty answer is therefore mapped to
  ``ProviderError`` rather than read as "nothing objectionable found", which
  would invert the ethical gate.

* **"Model not found" is a configuration error, not an outage.** Ollama answers
  404 with ``model 'x' not found, try pulling it first``, and retrying that
  forever is what a transient classification would cause. It is refused with
  the ``ollama pull`` command in the message.

**Cost is zero and that is measured, not assumed.** ``Usage.free`` with
``is_estimate=False``: nothing was spent because the weights are on this
machine. The token counts Ollama reports are still recorded in ``units``, so a
switch from a paid model to a local one shows up on the dashboard as the same
work at no cost rather than as work that stopped being tracked.

**httpx and not the ollama package.** The API is JSON over HTTP and this uses
one endpoint of it, so the adapter is smaller than the dependency's
configuration would be - the same reasoning that kept ``python-telegram-bot``
out of the control plane.
"""

from __future__ import annotations

import base64
import json
import time
from decimal import Decimal
from typing import Any, Final

import httpx

from cros.core.domain.enums import CostCategory
from cros.core.errors import ConfigurationError, ProviderError, ProviderUnavailableError
from cros.core.logging import get_logger
from cros.core.ports.llm import LLMRequest, LLMResponse
from cros.core.ports.usage import Money, ProviderCall, Usage
from cros.infrastructure.providers.json_answers import unfenced, with_schema

logger = get_logger(__name__)

PROVIDER: Final[str] = "ollama"

#: Where a local Ollama listens by default. Inside Docker Compose this is
#: ``http://host.docker.internal:11434`` or a service name - see
#: ``build_llm_client`` and ``.env``; a worker in a container reaching
#: ``localhost`` finds its own container and nothing else.
DEFAULT_BASE_URL: Final[str] = "http://localhost:11434"

#: The model assumed when nobody names one, and the same tag ``.env.example``
#: tells the operator to pull. 14B-class is the smallest observed to hold the
#: parser's JSON schema: a smaller model does not fail cleanly, it answers
#: something plausible, and a plausible spec is worse than no spec.
DEFAULT_MODEL: Final[str] = "qwen2.5:14b"

#: Generous, and for a reason a hosted-API timeout does not have: the *first*
#: call after a model is cold pays for loading several gigabytes of weights off
#: disk, which on a laptop can take a minute before a single token is produced.
#: A timeout tuned to a warm call would make every restart look like an outage.
DEFAULT_TIMEOUT_S: Final[float] = 300.0

#: How long Ollama keeps the model in memory after a call. Long, because the
#: alternative is paying the cold-load above on every campaign in a sweep.
DEFAULT_KEEP_ALIVE: Final[str] = "30m"

#: What a local model's ``done_reason`` says when it ran out of budget. Mapped
#: onto the port's truncation vocabulary so ``LLMResponse.was_truncated``
#: fires and the caller refuses, rather than validating half a JSON document.
_TRUNCATED_REASONS: Final[frozenset[str]] = frozenset({"length", "max_tokens"})


class OllamaLLMClient:
    """``LLMClient`` against a local Ollama server's ``/api/chat``.

    Constructed with an explicit base URL and model - nothing is read from the
    ambient environment here, so a test cannot accidentally reach a server that
    happens to be running on the developer's machine. The settings-driven
    construction lives in
    :func:`cros.infrastructure.providers.wiring.build_llm_client`.
    """

    def __init__(
        self,
        *,
        base_url: str = DEFAULT_BASE_URL,
        model: str = DEFAULT_MODEL,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        keep_alive: str = DEFAULT_KEEP_ALIVE,
        num_ctx: int | None = None,
        think: bool | None = None,
        client: httpx.Client | None = None,
    ) -> None:
        if not model.strip():
            raise ConfigurationError(
                "No local model was named",
                remediation="set CROS_OLLAMA_MODEL, e.g. qwen2.5:14b",
            )
        if not base_url.strip():
            raise ConfigurationError(
                "No Ollama base URL was supplied",
                remediation=f"set CROS_OLLAMA_BASE_URL, e.g. {DEFAULT_BASE_URL}",
            )

        self._model = model.strip()
        self._base_url = base_url.strip().rstrip("/")
        self._keep_alive = keep_alive
        #: The context window to ask for. ``None`` leaves the model's own
        #: default, which is the honest choice: a brief that overflows the
        #: window is silently truncated *by the server*, and guessing a larger
        #: number than the machine can hold trades that for an OOM. Set it
        #: deliberately once you know both the model and the machine.
        self._num_ctx = num_ctx
        #: ``None`` sends nothing, so a model without a thinking mode is asked
        #: exactly what it always was. See ``Settings.ollama_think``.
        self._think = think
        self._client = client or httpx.Client(timeout=timeout_s)

    @property
    def model_id(self) -> str:
        """Identity persisted beside every decision this model influenced.

        Prefixed with the provider, and that is not decoration. It is written
        to ``ethical_reviews.llm_model``, and a row saying ``llama3.1:8b`` does
        not say *where* those weights ran - the same tag served by two different
        machines with two different quantisations is two different reviewers.
        The prefix at least makes "this was decided locally" queryable, which is
        what a re-review after switching models has to be able to ask.
        """
        return f"{PROVIDER}:{self._model}"

    def complete(self, request: LLMRequest) -> ProviderCall[LLMResponse]:
        """Run one completion. Raises rather than returning a usable-looking dud."""
        if request.documents:
            # No local model served by Ollama reads a PDF as a document block;
            # the API has an images field and nothing else. Refused rather than
            # silently dropped, because a brief that arrived as a PDF would
            # otherwise be parsed from its covering note alone - and a spec
            # derived from an attachment nobody read is the most dangerous
            # possible output of this system.
            raise ProviderError(
                "A local model cannot read a PDF; only images are supported",
                provider=PROVIDER,
                model=self._model,
                purpose=request.purpose,
                documents=len(request.documents),
                remediation=(
                    "route briefs that arrive as PDFs to a hosted model, or "
                    "convert the pages to images before parsing"
                ),
            )

        payload = self._payload(request)
        started = time.monotonic()
        try:
            body = self._post(payload)
        except _SchemaRefused as refusal:
            # The schema was the problem, not the request. Ask again without it
            # rather than failing the campaign - see the module docstring.
            body = self._retry_unconstrained(payload, request, refusal)
        latency_ms = int((time.monotonic() - started) * 1000)

        response = self._read(body, request)
        usage = self._usage(body, latency_ms)

        logger.info(
            "llm.completed",
            provider=PROVIDER,
            model=self._model,
            purpose=request.purpose,
            finish_reason=response.finish_reason,
            cost="0",
            latency_ms=latency_ms,
        )
        return ProviderCall(result=response, usage=usage, raw={"id": None})

    # =========================================================================
    # Request
    # =========================================================================

    def _payload(self, request: LLMRequest) -> dict[str, Any]:
        """Build the ``/api/chat`` body.

        System messages are joined and kept as a ``system`` turn at the front,
        which is where this API expects them. ``stream`` is false because every
        caller here wants one whole answer to validate, and a streamed response
        would have to be reassembled before it could be judged anyway.
        """
        system = "\n\n".join(m.content for m in request.messages if m.role == "system")
        turns: list[dict[str, Any]] = [
            {"role": m.role, "content": m.content} for m in request.messages if m.role != "system"
        ]
        if not turns:
            raise ProviderError(
                "The request carries no user turn",
                provider=PROVIDER,
                purpose=request.purpose,
            )

        if request.images:
            # Images ride on the first user turn, base64 without a data-URI
            # prefix, which is what this API accepts. Only that turn, because
            # it is the one the caller wrote the instruction in.
            turns[0]["images"] = [
                base64.b64encode(image.data).decode("ascii") for image in request.images
            ]

        messages = ([{"role": "system", "content": system}] if system else []) + turns

        options: dict[str, Any] = {
            # Sent explicitly even at 0: unset, the model's own default applies,
            # and a gate that classifies the same brief differently on two runs
            # is not a gate.
            "temperature": request.temperature,
            "num_predict": request.max_output_tokens,
        }
        if request.stop:
            options["stop"] = list(request.stop)
        if self._num_ctx is not None:
            options["num_ctx"] = self._num_ctx

        payload: dict[str, Any] = {
            "model": self._model,
            "messages": messages,
            "stream": False,
            "keep_alive": self._keep_alive,
            "options": options,
        }
        if self._think is not None:
            payload["think"] = self._think
        if request.json_schema is not None:
            # Schema-constrained rather than ``format: "json"``: the parser and
            # the gate both validate what comes back, and a local model asked
            # only for "some JSON" invents field names freely.
            payload["format"] = request.json_schema
        return payload

    def _retry_unconstrained(
        self, payload: dict[str, Any], request: LLMRequest, cause: _SchemaRefused
    ) -> dict[str, Any]:
        """Ask again without the grammar, once, when the grammar was refused.

        **What is lost, and why it is safe to lose.** The schema is a hint about
        shape; the guarantee of correctness was never the model's, it is
        ``RulesSpec.model_validate``'s, and that still runs on the answer. So an
        unconstrained retry can produce something unusable - and when it does,
        the campaign is refused with a reason, which is exactly what would have
        happened without the retry, only after a failure nobody could act on.

        Once, and not in a loop: a grammar that will not compile will not
        compile on the third attempt either.
        """
        logger.warning(
            "llm.schema_refused_retrying_unconstrained",
            provider=PROVIDER,
            model=self._model,
            purpose=request.purpose,
            detail=cause.detail,
            schema_keys=sorted((request.json_schema or {}).keys()),
        )
        unconstrained = dict(payload)
        unconstrained.pop("format", None)
        if request.json_schema is not None:
            # The schema has to move into the prompt: without the grammar, the
            # only thing telling the model which field names to use is the
            # instruction, and until now the grammar was supplying it.
            messages = [dict(m) for m in unconstrained["messages"]]
            if messages and messages[0].get("role") == "system":
                messages[0]["content"] = with_schema(
                    str(messages[0]["content"]), request.json_schema
                )
            else:
                messages.insert(
                    0,
                    {"role": "system", "content": with_schema("", request.json_schema)},
                )
            unconstrained["messages"] = messages

        try:
            return self._post(unconstrained)
        except _SchemaRefused as exc:  # pragma: no cover - no schema was sent
            raise ProviderError(
                "The local model refused the request twice",
                provider=PROVIDER,
                model=self._model,
                purpose=request.purpose,
                detail=exc.detail,
            ) from exc

    def _post(self, payload: dict[str, Any]) -> dict[str, Any]:
        """One HTTP call, with every failure mapped onto the port's two kinds.

        The split is what the caller does next. ``ProviderUnavailableError``
        means "try again later, nothing was decided"; ``ProviderError`` means
        the server answered and the answer is unusable. Both refuse - neither
        approves - but only the first is worth retrying.
        """
        url = f"{self._base_url}/api/chat"
        try:
            response = self._client.post(url, json=payload)
        except httpx.TimeoutException as exc:
            raise ProviderUnavailableError(
                "The local model did not answer in time",
                provider=PROVIDER,
                model=self._model,
                detail=str(exc),
                remediation=(
                    "a cold model can take a minute to load; raise "
                    "CROS_OLLAMA_TIMEOUT_SECONDS or keep it warm with keep_alive"
                ),
            ) from exc
        except httpx.HTTPError as exc:
            raise ProviderUnavailableError(
                f"No Ollama server answered at {self._base_url}",
                provider=PROVIDER,
                model=self._model,
                detail=str(exc),
                remediation=(
                    "start it with `ollama serve`, and from a container point "
                    "CROS_OLLAMA_BASE_URL at the host rather than at localhost"
                ),
            ) from exc

        if response.status_code >= 400:
            self._raise_for(response)

        try:
            body = response.json()
        except ValueError as exc:
            raise ProviderError(
                "Ollama's answer was not JSON",
                provider=PROVIDER,
                model=self._model,
                excerpt=response.text[:200],
            ) from exc
        if not isinstance(body, dict):
            raise ProviderError(
                "Ollama's answer was not a JSON object",
                provider=PROVIDER,
                model=self._model,
                got=type(body).__name__,
            )
        return body

    def _raise_for(self, response: httpx.Response) -> None:
        """Turn a non-2xx into the right one of three failures."""
        detail = _error_detail(response)
        lowered = detail.lower()

        if response.status_code == 404 or "not found" in lowered:
            # A model that was never pulled. Configuration, not weather: every
            # retry fails identically until a human runs one command.
            raise ConfigurationError(
                f"The local model {self._model!r} is not installed on this Ollama",
                provider=PROVIDER,
                detail=detail,
                remediation=f"run `ollama pull {self._model}`, then try again",
            )

        if _is_schema_refusal(response.status_code, lowered):
            raise _SchemaRefused(detail)

        if response.status_code >= 500:
            raise ProviderUnavailableError(
                "The local Ollama server failed",
                provider=PROVIDER,
                model=self._model,
                status=response.status_code,
                detail=detail,
            )
        raise ProviderError(
            "Ollama refused the request",
            provider=PROVIDER,
            model=self._model,
            status=response.status_code,
            detail=detail,
        )

    # =========================================================================
    # Response
    # =========================================================================

    def _read(self, body: dict[str, Any], request: LLMRequest) -> LLMResponse:
        message = body.get("message")
        text = str(message.get("content", "")) if isinstance(message, dict) else ""
        # Ollama reports ``stop`` for a natural end and omits the field on some
        # builds; ``end_turn`` is the port's word for the same thing.
        finish_reason = str(body.get("done_reason") or "end_turn")
        if finish_reason == "stop":
            finish_reason = "end_turn"

        truncated = finish_reason in _TRUNCATED_REASONS
        if not truncated and not text.strip():
            # **No refusal channel exists, so this is the refusal.** An empty
            # answer read as "nothing objectionable found" would invert the
            # ethical gate, which is the one inversion in this system that
            # cannot be allowed to happen quietly.
            raise ProviderError(
                "The local model returned no text",
                provider=PROVIDER,
                model=self._model,
                purpose=request.purpose,
                finish_reason=finish_reason,
                remediation=(
                    "a model too small to follow the schema often answers with "
                    "nothing; try a larger local model for this step"
                ),
            )

        parsed: dict[str, Any] | None = None
        if request.json_schema is not None and not truncated:
            try:
                loaded = json.loads(unfenced(text))
            except json.JSONDecodeError as exc:
                raise ProviderError(
                    "The model's answer was requested as JSON and did not parse",
                    provider=PROVIDER,
                    model=self._model,
                    purpose=request.purpose,
                    detail=str(exc),
                    excerpt=text[:200],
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
            # What actually answered, as the server reports it - not the tag
            # that was asked for. They differ when a tag has been re-pulled.
            model=f"{PROVIDER}:{body.get('model') or self._model}",
            finish_reason=finish_reason,
            parsed=parsed,
        )

    def _usage(self, body: dict[str, Any], latency_ms: int) -> Usage:
        """Zero, measured rather than assumed. See the module docstring."""
        return Usage(
            provider=PROVIDER,
            category=CostCategory.LLM,
            cost=Money.zero(),
            # **False, deliberately.** ``is_estimate`` means "derived from a
            # price table rather than from what happened". This is not an
            # estimate of a cost - it is the cost, and it is nothing, because
            # the weights ran on a machine that is already paid for.
            is_estimate=False,
            units={
                "input_tokens": _count(body, "prompt_eval_count"),
                "output_tokens": _count(body, "eval_count"),
                # Kept because it is the number that tells an operator whether a
                # local model is worth it: a parse that takes ninety seconds is
                # free and still too slow to put behind a phone.
                "total_duration_ms": Decimal(int(_count(body, "total_duration") / 1_000_000)),
            },
            provider_request_id=None,
            latency_ms=latency_ms,
            model=self._model,
        )

    def close(self) -> None:
        """Release the HTTP connection pool. Safe to call twice."""
        self._client.close()


# =============================================================================
# Helpers
# =============================================================================


class _SchemaRefused(Exception):
    """The server rejected the schema, not the request. Retried once, above."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


def _is_schema_refusal(status: int, lowered_detail: str) -> bool:
    """Whether this 4xx is about the grammar rather than about the request.

    Matched on the message because the API has no machine-readable code for it.
    Deliberately narrow: a false positive drops constrained decoding for a
    request that could have used it, so only the phrases the grammar converter
    actually produces are matched.
    """
    if not 400 <= status < 500:
        return False
    return any(
        phrase in lowered_detail
        for phrase in ("format", "schema", "grammar", "json_schema", "invalid character")
    )


def _error_detail(response: httpx.Response) -> str:
    """Ollama's own explanation, which is JSON ``{"error": "..."}`` when it is."""
    try:
        body = response.json()
    except ValueError:
        return response.text[:500]
    if isinstance(body, dict) and body.get("error"):
        return str(body["error"])[:500]
    return response.text[:500]


def _count(body: dict[str, Any], field: str) -> Decimal:
    value = body.get(field)
    return Decimal(int(value)) if isinstance(value, int | float) else Decimal(0)


__all__ = [
    "DEFAULT_BASE_URL",
    "DEFAULT_KEEP_ALIVE",
    "DEFAULT_MODEL",
    "DEFAULT_TIMEOUT_S",
    "PROVIDER",
    "OllamaLLMClient",
]
