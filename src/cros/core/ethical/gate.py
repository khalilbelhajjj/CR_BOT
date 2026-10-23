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

**Two strategies for the model layer** (2026-09-23). ``single`` asks one
question holding every policy category in mind at once, and told to prefer
REVIEW_REQUIRED whenever unsure, a local model is unsure of *something* among
a dozen categories on almost every brief - the same "size of the question, not
size of the model" wall ``sections.py`` documents for parsing. ``sectioned``
asks one closed question per category instead, each seeing only that
category's own name, plus one more for what none of them cover. See
``EthicalGate._review_sectioned``. Routed the same way brief parsing is - a
hosted frontier model needs neither help and would pay for it in calls it does
not need.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Final, Literal

from cros.core.domain.enums import CostCategory, Verdict
from cros.core.errors import ProviderError
from cros.core.ethical.denylist import evaluate, screening_text
from cros.core.ethical.models import MODEL_JUDGEMENT, DeterministicOutcome, EthicalVerdict
from cros.core.ethical.prompt import (
    CATEGORY_SCHEMA,
    VERDICT_SCHEMA,
    render_catchall_system_prompt,
    render_category_system_prompt,
    render_system_prompt,
    render_user_prompt,
)
from cros.core.logging import get_logger
from cros.core.policies.loader import EthicalPolicy, load_policy
from cros.core.ports.llm import LLMClient, LLMMessage, LLMRequest, LLMResponse
from cros.core.ports.usage import Money, ProviderCall, Usage

logger = get_logger(__name__)

PURPOSE: Final[str] = "ethical_review"
STRATEGIES: Final[frozenset[str]] = frozenset({"single", "sectioned"})


class EthicalGate:
    """Screens a campaign brief against the policy."""

    def __init__(
        self,
        llm: LLMClient,
        policy: EthicalPolicy | None = None,
        *,
        max_output_tokens: int = 512,
        strategy: str = "single",
    ) -> None:
        #: An LLM is required even though the denylist could answer alone.
        #: Approving on the denylist's silence would mean approving everything
        #: nobody thought to write a pattern for. A deployment without a
        #: provider should inject one that fails, which yields REVIEW_REQUIRED.
        self._llm = llm
        self._policy = policy or load_policy()
        self._max_output_tokens = max_output_tokens
        if strategy not in STRATEGIES:
            raise ValueError(
                f"{strategy!r} is not an ethical-review strategy; "
                f"expected one of {', '.join(sorted(STRATEGIES))}"
            )
        self._strategy = strategy

    @property
    def model_id(self) -> str | None:
        """Who answers for this gate, as ``ethical_reviews.llm_model`` records it.

        ``None`` for a client that does not say, which then reuses any cached
        verdict exactly as before.
        """
        model_id = getattr(self._llm, "model_id", None)
        return model_id if isinstance(model_id, str) else None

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
        released = tuple(cleared_categories)
        deterministic = evaluate(
            text,
            self._policy,
            forbidden_tags=forbidden_tags,
            cleared_categories=released,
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
                    cleared=released,
                    extra={"cleared_applied": list(deterministic.cleared)},
                )
            )

        return self._review_with_model(
            deterministic=deterministic,
            title=title,
            brief=brief,
            advertiser=advertiser,
            category=category,
            released=released,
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
        released: tuple[str, ...],
    ) -> ProviderCall[EthicalVerdict]:
        if self._strategy == "sectioned":
            return self._review_sectioned(
                deterministic=deterministic,
                title=title,
                brief=brief,
                advertiser=advertiser,
                category=category,
                released=released,
            )
        return self._review_single(
            deterministic=deterministic,
            title=title,
            brief=brief,
            advertiser=advertiser,
            category=category,
            released=released,
        )

    def _review_single(
        self,
        *,
        deterministic: DeterministicOutcome,
        title: str,
        brief: str,
        advertiser: str | None,
        category: str | None,
        released: tuple[str, ...],
    ) -> ProviderCall[EthicalVerdict]:
        """One call holding every policy category in mind at once."""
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
                    released=released,
                )
            )

        response = call.result
        answer, status, detail = _model_verdict_of(response)
        if answer is None:
            verdict = self._deferred(
                deterministic,
                prompt=prompt_record,
                status=status,
                detail=detail,
                response=response,
                released=released,
            )
        else:
            verdict = self._finish(
                deterministic,
                model_verdict=answer.verdict,
                model_categories=answer.categories,
                reasoning=answer.reasoning,
                llm_model=response.model,
                prompt=prompt_record,
                response_text=response.text,
                llm_status="ok",
                released=released,
            )
        return ProviderCall(result=verdict, usage=call.usage, raw=call.raw)

    def _review_sectioned(
        self,
        *,
        deterministic: DeterministicOutcome,
        title: str,
        brief: str,
        advertiser: str | None,
        category: str | None,
        released: tuple[str, ...],
    ) -> ProviderCall[EthicalVerdict]:
        """One closed question per policy category, and one for what is left.

        A category's own answer failing to parse, or its call failing
        outright, is treated the way a provider outage is treated everywhere
        else in this file: conservative, not fatal - it contributes
        ``REVIEW_REQUIRED`` for that one category and the rest are still
        asked. Only *every* question failing - every named category and the
        catch-all both - falls back to :meth:`_deferred`, because that is the
        model being unable to review the brief at all rather than one narrow
        miss.

        Severity for a ``YES`` answer is read off the category's own
        ``verdict`` in the policy document, never invented by the model - the
        model's job here is only "is this engaged", the same division of
        labour the deterministic layer already has with the policy file. The
        catch-all question is what keeps the strategy able to say "unlisted
        but clearly harmful" the way the single-call strategy always could.
        """
        user = render_user_prompt(
            title=title,
            brief=brief,
            advertiser=advertiser,
            category=category,
            deterministic_note=deterministic.rule,
        )
        usages: list[Usage] = []
        raw: dict[str, Any] = {}
        prompt_parts: list[str] = []
        response_parts: list[str] = []
        contributions: list[Verdict] = []
        matched: list[str] = []
        notes: list[str] = []
        model_name: str | None = None
        asked = 0
        answered = 0

        for policy_category in self._policy.categories:
            asked += 1
            system = render_category_system_prompt(policy_category)
            prompt_parts.append(f"=== {policy_category.id} ===\n{system}\n\n---\n\n{user}")
            request = LLMRequest(
                messages=(LLMMessage("system", system), LLMMessage("user", user)),
                max_output_tokens=self._max_output_tokens,
                temperature=0.0,
                json_schema=CATEGORY_SCHEMA,
                purpose=PURPOSE,
                metadata={
                    "policy_version": self._policy.version_tag,
                    "category": policy_category.id,
                },
            )
            try:
                call = self._llm.complete(request)
            except ProviderError as exc:
                logger.warning(
                    "ethical_gate.category_failed", category=policy_category.id, code=exc.code
                )
                contributions.append(Verdict.REVIEW_REQUIRED)
                notes.append(f"{policy_category.id}: could not be asked ({exc.code})")
                continue

            usages.append(call.usage)
            raw[policy_category.id] = call.raw
            response = call.result
            response_parts.append(f"=== {policy_category.id} ===\n{response.text}")
            model_name = model_name or response.model

            engaged, note = _engaged_of(response)
            if engaged is None:
                contributions.append(Verdict.REVIEW_REQUIRED)
                notes.append(f"{policy_category.id}: {note}")
                continue

            answered += 1
            if engaged == "YES":
                contributions.append(policy_category.verdict)
                matched.append(policy_category.id)
                notes.append(f"{policy_category.id}: {note}")
            elif engaged == "UNSURE":
                contributions.append(Verdict.REVIEW_REQUIRED)
                notes.append(f"{policy_category.id} (unsure): {note}")
            # "NO" contributes nothing and is not narrated - the single
            # strategy never explains why it did *not* flag something either.

        asked += 1
        catchall_system = render_catchall_system_prompt(self._policy)
        prompt_parts.append(f"=== (leftover) ===\n{catchall_system}\n\n---\n\n{user}")
        catchall_request = LLMRequest(
            messages=(LLMMessage("system", catchall_system), LLMMessage("user", user)),
            max_output_tokens=self._max_output_tokens,
            temperature=0.0,
            json_schema=VERDICT_SCHEMA,
            purpose=PURPOSE,
            metadata={"policy_version": self._policy.version_tag, "category": "(leftover)"},
        )
        try:
            catchall_call = self._llm.complete(catchall_request)
        except ProviderError as exc:
            logger.warning("ethical_gate.catchall_failed", code=exc.code)
            contributions.append(Verdict.REVIEW_REQUIRED)
            notes.append(f"(leftover): could not be asked ({exc.code})")
        else:
            usages.append(catchall_call.usage)
            raw["(leftover)"] = catchall_call.raw
            response = catchall_call.result
            response_parts.append(f"=== (leftover) ===\n{response.text}")
            model_name = model_name or response.model
            answer, status, detail = _model_verdict_of(response)
            if answer is None:
                contributions.append(Verdict.REVIEW_REQUIRED)
                notes.append(f"(leftover): {status} ({detail})")
            else:
                answered += 1
                if answer.verdict is not Verdict.APPROVE:
                    contributions.append(answer.verdict)
                    matched.extend(c for c in answer.categories if c not in matched)
                    notes.append(f"(leftover): {answer.reasoning}")

        prompt_record = "\n\n".join(prompt_parts)
        if answered == 0:
            verdict = self._deferred(
                deterministic,
                prompt=prompt_record,
                status="provider_error",
                detail=f"none of the {asked} sectioned questions could be answered usably",
                released=released,
            )
            return ProviderCall(result=verdict, usage=_combined(usages), raw=raw)

        model_verdict = Verdict.strictest(*contributions)
        reasoning = "; ".join(notes) if notes else "nothing engaged any policy category"
        verdict = self._finish(
            deterministic,
            model_verdict=model_verdict,
            model_categories=tuple(matched),
            reasoning=reasoning,
            llm_model=model_name,
            prompt=prompt_record,
            response_text="\n\n".join(response_parts) if response_parts else None,
            llm_status="ok" if answered == asked else "partial",
            released=released,
        )
        return ProviderCall(result=verdict, usage=_combined(usages), raw=raw)

    def _finish(
        self,
        deterministic: DeterministicOutcome,
        *,
        model_verdict: Verdict,
        model_categories: tuple[str, ...],
        reasoning: str,
        llm_model: str | None,
        prompt: str,
        response_text: str | None,
        llm_status: str,
        released: tuple[str, ...],
    ) -> EthicalVerdict:
        """Combine a model layer's answer - however it was reached - with the
        deterministic layer. Shared by both strategies so the release
        mechanism, the hardening rule and the audit shape stay one piece of
        logic rather than two that could drift.
        """
        # A human who has looked at the material may set the model's own
        # deferral aside. Only its *deferral*: a REJECT is not released here,
        # and the deterministic layer's verdict is untouched, so the release
        # can only ever lower the answer to what the patterns already said.
        applied = list(deterministic.cleared)
        contribution = model_verdict
        # **The model alone may park a campaign, not end it.** Decided by the
        # operator on 2026-10-23, after qwen3:8b rejected "COINBASE x VALORANT"
        # terminally because the tournament prize was "1 Bitcoin" - which it
        # called a controlled substance. A REJECT is terminal and nothing in
        # CROS can undo it, so a model's REJECT now stops at a person, with the
        # model's reasons on the card; the deterministic layer's REJECT, written
        # by a human into the policy file, still ends the campaign. Nothing here
        # can approve anything: the floor is REVIEW_REQUIRED.
        if model_verdict is Verdict.REJECT and deterministic.verdict is not Verdict.REJECT:
            contribution = Verdict.REVIEW_REQUIRED
            reasoning = (
                f"{reasoning} [the model alone said REJECT; parked for a human rather "
                "than rejected, because a model's reject cannot be undone]"
            )
        if MODEL_JUDGEMENT in released and contribution is Verdict.REVIEW_REQUIRED:
            contribution = Verdict.APPROVE
            applied.append(MODEL_JUDGEMENT)
            reasoning = (
                f"{reasoning} [the model's deferral was released by a human for this "
                "brief; the deterministic layer's verdict stands]"
            )

        final = Verdict.strictest(deterministic.verdict, contribution)

        if final is not contribution:
            reasoning = (
                f"{reasoning} [hardened from {contribution.value} to {final.value} "
                f"by the deterministic layer: {deterministic.rule}]"
            )

        return EthicalVerdict(
            verdict=final,
            reasoning=reasoning,
            policy_version=self._policy.version_tag,
            deterministic_rule=deterministic.rule,
            categories=_merge(deterministic.categories, model_categories),
            llm_model=llm_model,
            llm_prompt=prompt,
            llm_response=response_text,
            llm_status=llm_status,
            cleared=released,
            extra={
                "model_verdict": model_verdict.value,
                "masked_tags": list(deterministic.masked_tags),
                "cleared_applied": applied,
            },
        )

    def _deferred(
        self,
        deterministic: DeterministicOutcome,
        *,
        prompt: str,
        status: str,
        detail: str,
        released: tuple[str, ...] = (),
        response: LLMResponse | None = None,
    ) -> EthicalVerdict:
        """The model layer could not answer usably: defer to a human.

        Note the ``strictest`` call. Deferring must not *lower* a deterministic
        ``REVIEW_REQUIRED``, and could never raise one to ``APPROVE`` - but
        writing it as a max rather than a constant means that stays true if a
        verdict is ever added to the vocabulary.

        A released model judgement is deliberately **not** honoured on this
        path. The human released a reading; a timeout is not a reading, and
        treating one as released would approve a brief nothing ever assessed.
        The release is still recorded on the row, because it is what the caller
        asked with and the cache is keyed on it.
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
            cleared=released,
            extra={"detail": detail, "cleared_applied": list(deterministic.cleared)},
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


@dataclass(frozen=True, slots=True)
class _ModelAnswer:
    """A usable answer to the whole-brief ``VERDICT_SCHEMA`` question."""

    verdict: Verdict
    categories: tuple[str, ...]
    reasoning: str


def _model_verdict_of(response: LLMResponse) -> tuple[_ModelAnswer | None, str, str]:
    """Parse a ``VERDICT_SCHEMA`` answer, or say which failure mode it was.

    Returns ``(answer, status, detail)``. ``answer`` is ``None`` on failure,
    in which case ``status`` is one of the strings :meth:`EthicalGate._deferred`
    is called with elsewhere in this file (``"truncated"``, ``"unparseable"``,
    ``"invalid_verdict"``) and ``detail`` explains it. Shared by the single
    strategy's one call and the sectioned strategy's catch-all call, which ask
    the model the identical question and must fail the identical way.
    """
    if response.was_truncated:
        return None, "truncated", f"finish_reason={response.finish_reason}"

    payload = _payload_of(response)
    if payload is None:
        return None, "unparseable", "the response was not a JSON object"

    raw_verdict = payload.get("verdict")
    try:
        if not isinstance(raw_verdict, str):
            raise ValueError(type(raw_verdict).__name__)
        verdict = Verdict(raw_verdict)
    except ValueError:
        return None, "invalid_verdict", f"verdict={raw_verdict!r}"

    categories = _string_tuple(payload.get("categories"))
    reasoning = str(payload.get("reasoning") or "").strip() or "(the model gave no reasoning)"
    return _ModelAnswer(verdict, categories, reasoning), "ok", ""


def _engaged_of(response: LLMResponse) -> tuple[Literal["YES", "NO", "UNSURE"] | None, str]:
    """Parse a ``CATEGORY_SCHEMA`` answer to one category's own question.

    Returns ``(engaged, note)``. ``engaged`` is ``None`` on any failure -
    truncation, unparseable JSON, a value the enum does not know - and
    ``note`` explains it either way, for the reasoning trail.
    """
    if response.was_truncated:
        return None, f"the answer was cut off (finish_reason={response.finish_reason})"

    payload = _payload_of(response)
    if payload is None:
        return None, "the answer was not a JSON object"

    raw = payload.get("engaged")
    if raw not in ("YES", "NO", "UNSURE"):
        return None, f"engaged={raw!r} is not a value this question allows"

    reasoning = str(payload.get("reasoning") or "").strip() or "(the model gave no reasoning)"
    return raw, reasoning


def _combined(usages: list[Usage]) -> Usage:
    """One ``Usage`` for a whole sectioned review, however many calls it took.

    Mirrors ``SectionedBriefParser._combined``: a review is one priced
    operation to everything downstream whether it took one call or fourteen,
    and the call count rides in ``units`` so that is visible rather than
    hidden.
    """
    if not usages:
        return Usage.free("ethical-gate", CostCategory.LLM)

    first = usages[0]
    total = Decimal("0")
    for usage in usages:
        total += usage.cost.amount
    units: dict[str, int | Decimal] = {"llm_calls": len(usages)}
    for usage in usages:
        for key, value in usage.units.items():
            units[key] = units.get(key, 0) + value
    latencies = [u.latency_ms for u in usages if u.latency_ms is not None]
    return Usage(
        provider=first.provider,
        category=first.category,
        cost=Money(amount=total, currency=first.cost.currency),
        is_estimate=any(u.is_estimate for u in usages),
        units=units,
        provider_request_id=first.provider_request_id,
        latency_ms=sum(latencies) if latencies else None,
        model=next((u.model for u in usages if u.model), None),
    )
