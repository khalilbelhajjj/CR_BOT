"""The EthicalGate (SPEC 5).

Two layers, in a fixed order, with a fixed rule about how they combine.

**Deterministic first.** The denylist runs before any model. A ``REJECT`` there
returns immediately: no call is made, nothing is billed, and no model gets the
opportunity to argue.

**The model may only harden.** When the denylist does not terminate the review,
the model layer runs and its verdict is combined with ``max`` over severity. So
a model that answers ``APPROVE`` to something the denylist marked
``REVIEW_REQUIRED`` changes nothing. There is no code path in which the model
makes an outcome more permissive - not a discouraged one, none.

**Failure is REVIEW_REQUIRED.** Timeout, refusal, truncation, unparseable
JSON, a verdict string the schema does not know: every one of them means a human
looks at it. The one thing a broken provider must never produce is an approval
(SPEC 49).
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any, Final

from cros.core.domain.enums import CostCategory, Verdict
from cros.core.errors import ProviderError
from cros.core.ethical.denylist import evaluate, screening_text
from cros.core.ethical.models import DeterministicOutcome, EthicalVerdict
from cros.core.ethical.prompt import VERDICT_SCHEMA, render_system_prompt, render_user_prompt
from cros.core.logging import get_logger
from cros.core.policies.loader import EthicalPolicy, load_policy
from cros.core.ports.llm import LLMClient, LLMMessage, LLMRequest, LLMResponse
from cros.core.ports.usage import ProviderCall, Usage

logger = get_logger(__name__)

PURPOSE: Final[str] = "ethical_review"


class EthicalGate:
    """Screens a campaign brief against the policy."""

    def __init__(
        self,
        llm: LLMClient,
        policy: EthicalPolicy | None = None,
        *,
        max_output_tokens: int = 512,
    ) -> None:
        #: An LLM is required even though the denylist could answer alone.
        #: Approving on the denylist's silence would mean approving everything
        #: nobody thought to write a pattern for. A deployment without a
        #: provider should inject one that fails, which yields REVIEW_REQUIRED.
        self._llm = llm
        self._policy = policy or load_policy()
        self._max_output_tokens = max_output_tokens

    @property
    def policy(self) -> EthicalPolicy:
        return self._policy

    def review(
        self,
        *,
        title: str,
        brief: str,
        advertiser: str | None = None,
        category: str | None = None,
        forbidden_tags: Sequence[str] = (),
        cleared_categories: Sequence[str] = (),
    ) -> ProviderCall[EthicalVerdict]:
        """Return a verdict and what producing it cost.

        ``forbidden_tags`` are the hashtags the brief itself refuses, and
        ``cleared_categories`` the deterministic findings a human has already
        looked at and released for this brief. Both narrow the *deterministic*
        layer only, and neither reaches the model: it is shown the brief as
        written, and its answer is still combined with ``max``. There remains
        no path by which a model makes an outcome more permissive.
        """
        text = screening_text(title, brief, advertiser, category)
        deterministic = evaluate(
            text,
            self._policy,
            forbidden_tags=forbidden_tags,
            cleared_categories=cleared_categories,
        )

        if deterministic.is_terminal:
            logger.info(
                "ethical_gate.deterministic_reject",
                rule=deterministic.rule,
                categories=list(deterministic.categories),
            )
            return _free(
                EthicalVerdict(
                    verdict=Verdict.REJECT,
                    reasoning=(
                        "Rejected by the deterministic policy layer under "
                        f"{deterministic.rule}. No model was consulted."
                    ),
                    policy_version=self._policy.version_tag,
                    deterministic_rule=deterministic.rule,
                    categories=deterministic.categories,
                    llm_status="skipped_deterministic_reject",
                    cleared=deterministic.cleared,
                )
            )

        return self._review_with_model(
            deterministic=deterministic,
            title=title,
            brief=brief,
            advertiser=advertiser,
            category=category,
        )

    # -- model layer ---------------------------------------------------------

    def _review_with_model(
        self,
        *,
        deterministic: DeterministicOutcome,
        title: str,
        brief: str,
        advertiser: str | None,
        category: str | None,
    ) -> ProviderCall[EthicalVerdict]:
        system = render_system_prompt(self._policy)
        user = render_user_prompt(
            title=title,
            brief=brief,
            advertiser=advertiser,
            category=category,
            deterministic_note=deterministic.rule,
        )
        request = LLMRequest(
            messages=(LLMMessage("system", system), LLMMessage("user", user)),
            max_output_tokens=self._max_output_tokens,
            temperature=0.0,
            json_schema=VERDICT_SCHEMA,
            purpose=PURPOSE,
            metadata={"policy_version": self._policy.version_tag},
        )
        prompt_record = f"{system}\n\n---\n\n{user}"

        try:
            call = self._llm.complete(request)
        except ProviderError as exc:
            logger.warning("ethical_gate.provider_failed", code=exc.code, error=str(exc))
            return _free(
                self._deferred(
                    deterministic,
                    prompt=prompt_record,
                    status="provider_error",
                    detail=f"{exc.code}: {exc.message}",
                )
            )

        response = call.result
        verdict = self._verdict_from(response, deterministic, prompt_record)
        return ProviderCall(result=verdict, usage=call.usage, raw=call.raw)

    def _verdict_from(
        self,
        response: LLMResponse,
        deterministic: DeterministicOutcome,
        prompt: str,
    ) -> EthicalVerdict:
        if response.was_truncated:
            return self._deferred(
                deterministic,
                prompt=prompt,
                status="truncated",
                detail=f"finish_reason={response.finish_reason}",
                response=response,
            )

        payload = _payload_of(response)
        if payload is None:
            return self._deferred(
                deterministic,
                prompt=prompt,
                status="unparseable",
                detail="the response was not a JSON object",
                response=response,
            )

        raw_verdict = payload.get("verdict")
        try:
            if not isinstance(raw_verdict, str):
                raise ValueError(type(raw_verdict).__name__)
            model_verdict = Verdict(raw_verdict)
        except ValueError:
            return self._deferred(
                deterministic,
                prompt=prompt,
                status="invalid_verdict",
                detail=f"verdict={raw_verdict!r}",
                response=response,
            )

        model_categories = _string_tuple(payload.get("categories"))
        reasoning = str(payload.get("reasoning") or "").strip() or "(the model gave no reasoning)"
        final = Verdict.strictest(deterministic.verdict, model_verdict)

        if final is not model_verdict:
            reasoning = (
                f"{reasoning} [hardened from {model_verdict.value} to {final.value} "
                f"by the deterministic layer: {deterministic.rule}]"
            )

        return EthicalVerdict(
            verdict=final,
            reasoning=reasoning,
            policy_version=self._policy.version_tag,
            deterministic_rule=deterministic.rule,
            categories=_merge(deterministic.categories, model_categories),
            llm_model=response.model,
            llm_prompt=prompt,
            llm_response=response.text,
            llm_status="ok",
            cleared=deterministic.cleared,
            extra={
                "model_verdict": model_verdict.value,
                "masked_tags": list(deterministic.masked_tags),
            },
        )

    def _deferred(
        self,
        deterministic: DeterministicOutcome,
        *,
        prompt: str,
        status: str,
        detail: str,
        response: LLMResponse | None = None,
    ) -> EthicalVerdict:
        """The model layer could not answer usably: defer to a human.

        Note the ``strictest`` call. Deferring must not *lower* a deterministic
        ``REVIEW_REQUIRED``, and could never raise one to ``APPROVE`` - but
        writing it as a max rather than a constant means that stays true if a
        verdict is ever added to the vocabulary.
        """
        logger.warning("ethical_gate.review_required", status=status, detail=detail)
        return EthicalVerdict(
            verdict=Verdict.strictest(deterministic.verdict, Verdict.REVIEW_REQUIRED),
            reasoning=(
                f"The model layer could not produce a usable verdict ({status}: {detail}). "
                "Deferred to human review; an unusable answer is never an approval."
            ),
            policy_version=self._policy.version_tag,
            deterministic_rule=deterministic.rule,
            categories=deterministic.categories,
            llm_model=response.model if response else None,
            llm_prompt=prompt,
            llm_response=response.text if response else None,
            llm_status=status,
            cleared=deterministic.cleared,
            extra={"detail": detail},
        )


# --- helpers ----------------------------------------------------------------


def _free(verdict: EthicalVerdict) -> ProviderCall[EthicalVerdict]:
    """Wrap a verdict reached without spending anything.

    The gate returns a ``ProviderCall`` on every path, including the free ones,
    so a caller can account for cost without first asking whether there was
    any.
    """
    return ProviderCall(
        result=verdict,
        usage=Usage.free("ethical-gate", CostCategory.LLM),
    )


def _payload_of(response: LLMResponse) -> dict[str, Any] | None:
    """The structured body of a response, from ``parsed`` or from the text."""
    if isinstance(response.parsed, dict):
        return response.parsed
    try:
        decoded = json.loads(response.text)
    except (json.JSONDecodeError, TypeError):
        return None
    return decoded if isinstance(decoded, dict) else None


def _string_tuple(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(str(item) for item in value if isinstance(item, str | int | float))


def _merge(*groups: tuple[str, ...]) -> tuple[str, ...]:
    """Union, order-preserving, first occurrence wins."""
    seen: dict[str, None] = {}
    for group in groups:
        for item in group:
            seen.setdefault(item, None)
    return tuple(seen)
