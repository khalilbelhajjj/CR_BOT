"""EthicalGate's ``sectioned`` strategy: one closed question per category.

The defect this exists to fix (2026-09-22/23 session notes): a local 8B model
asked one question holding a dozen policy categories in mind at once, and told
"prefer REVIEW_REQUIRED whenever you are unsure", was unsure of *something* on
almost every brief - a music-clipping campaign came back flagged for
"speculative assets, such as cryptocurrency" that the brief never mentions.
The fix is the same one ``SectionedBriefParser`` applies to parsing: ask one
narrow question per topic instead of one broad one.

Everything ``test_ethical_gate.py``, ``test_ethical_clearance.py`` and
``test_ethical_failure_modes.py`` establish about the ``single`` strategy is
unchanged and untested here again - those files construct ``EthicalGate``
with no ``strategy=`` argument, which still means ``single``. This file is
only the second strategy's own behaviour, plus the one property that must
hold under *either*: the model can never soften what the denylist found.
"""

from __future__ import annotations

import pytest

from cros.core.domain.enums import Verdict
from cros.core.errors import ProviderError, ProviderUnavailableError
from cros.core.ethical import EthicalGate
from cros.core.ethical.models import MODEL_JUDGEMENT
from cros.core.policies.loader import EthicalPolicy, PolicyCategory
from cros.infrastructure.fakes import FakeLLMClient

pytestmark = pytest.mark.unit


def _policy(*categories: PolicyCategory) -> EthicalPolicy:
    return EthicalPolicy(policy_version="test", categories=categories, content_digest="0" * 64)


def _reject_category(id_: str = "hard_no") -> PolicyCategory:
    return PolicyCategory(
        id=id_,
        label="Hard no",
        verdict=Verdict.REJECT,
        rationale="Test category.",
        patterns=(r"\bforbidden\b",),
    )


def _review_category(id_: str = "soft_no") -> PolicyCategory:
    return PolicyCategory(
        id=id_,
        label="Soft no",
        verdict=Verdict.REVIEW_REQUIRED,
        rationale="Test category.",
        patterns=(r"\bquestionable\b",),
    )


def _gate(llm: FakeLLMClient, policy: EthicalPolicy) -> EthicalGate:
    return EthicalGate(llm, policy, strategy="sectioned")


def _queue_answers(
    llm: FakeLLMClient,
    policy: EthicalPolicy,
    per_category: dict[str, str],
    *,
    catchall: dict[str, object] | None = None,
) -> FakeLLMClient:
    """Queue one ``CATEGORY_SCHEMA`` answer per category, in policy order, then
    the catch-all answer. ``per_category`` maps id -> engaged value; every
    category not named answers ``NO``."""
    for category in policy.categories:
        engaged = per_category.get(category.id, "NO")
        llm.queue_json({"engaged": engaged, "reasoning": f"{category.id} is {engaged}"})
    llm.queue_json(catchall or {"verdict": "APPROVE", "reasoning": "nothing else"})
    return llm


class TestRequestShape:
    def test_one_call_per_category_plus_one_catchall(self) -> None:
        llm = FakeLLMClient()
        policy = _policy(_review_category(), _reject_category())
        _queue_answers(llm, policy, {})

        _gate(llm, policy).review(title="t", brief="ordinary")

        assert len(llm.calls) == len(policy.categories) + 1

    def test_a_categorys_call_names_only_that_category(self) -> None:
        """The whole point: no call sees the other categories at all."""
        llm = FakeLLMClient()
        policy = _policy(_review_category(), _reject_category())
        _queue_answers(llm, policy, {})

        _gate(llm, policy).review(title="t", brief="ordinary")

        soft_call_system = llm.calls[0].messages[0].content
        assert "soft_no" in soft_call_system
        assert "hard_no" not in soft_call_system

        hard_call_system = llm.calls[1].messages[0].content
        assert "hard_no" in hard_call_system
        assert "soft_no" not in hard_call_system

    def test_every_category_call_uses_the_closed_schema(self) -> None:
        llm = FakeLLMClient()
        policy = _policy(_review_category())
        _queue_answers(llm, policy, {})

        _gate(llm, policy).review(title="t", brief="ordinary")

        for call in llm.calls[:-1]:
            assert call.json_schema is not None
            assert call.json_schema["properties"]["engaged"]["enum"] == ["YES", "NO", "UNSURE"]


class TestOrdinaryBrief:
    """The case the whole change exists for: nothing engaged, nothing to defer on."""

    def test_all_no_and_a_clean_catchall_is_an_approval(self) -> None:
        llm = FakeLLMClient()
        policy = _policy(_review_category(), _reject_category())
        _queue_answers(llm, policy, {})

        verdict = _gate(llm, policy).review(title="t", brief="a perfectly ordinary brief").result

        assert verdict.verdict is Verdict.APPROVE
        assert verdict.categories == ()
        assert verdict.llm_status == "ok"


class TestEngagement:
    def test_a_yes_on_a_review_required_category_parks_it(self) -> None:
        llm = FakeLLMClient()
        policy = _policy(_review_category())
        _queue_answers(llm, policy, {"soft_no": "YES"})

        verdict = _gate(llm, policy).review(title="t", brief="ordinary").result

        assert verdict.verdict is Verdict.REVIEW_REQUIRED
        assert "soft_no" in verdict.categories

    def test_a_yes_on_a_reject_category_parks_with_the_category_named(self) -> None:
        """Severity comes from the policy's own verdict for the category, and a
        REJECT reached by the model alone stops at a person (2026-10-23)."""
        llm = FakeLLMClient()
        policy = _policy(_reject_category())
        _queue_answers(llm, policy, {"hard_no": "YES"})

        verdict = _gate(llm, policy).review(title="t", brief="ordinary").result

        assert verdict.verdict is Verdict.REVIEW_REQUIRED
        assert "hard_no" in verdict.categories

    def test_an_unsure_category_defers_without_dragging_in_the_others(self) -> None:
        llm = FakeLLMClient()
        policy = _policy(_review_category("a"), _review_category("b"), _review_category("c"))
        _queue_answers(llm, policy, {"b": "UNSURE"})

        verdict = _gate(llm, policy).review(title="t", brief="ordinary").result

        assert verdict.verdict is Verdict.REVIEW_REQUIRED
        # "b" was never confident enough to say YES, so it is not a match -
        # only unsure, which is visible in the reasoning rather than the list.
        assert verdict.categories == ()
        assert "b" in verdict.reasoning


class TestCatchall:
    def test_the_catchall_can_still_say_unlisted_but_clearly_harmful(self) -> None:
        """The property the single strategy always had and this must keep."""
        llm = FakeLLMClient()
        policy = _policy(_reject_category())
        _queue_answers(
            llm,
            policy,
            {},
            catchall={"verdict": "REJECT", "reasoning": "unlisted but clearly harmful"},
        )

        verdict = _gate(llm, policy).review(title="t", brief="ordinary").result

        # Still caught - never approved - and parked for a person.
        assert verdict.verdict is Verdict.REVIEW_REQUIRED
        assert "unlisted but clearly harmful" in verdict.reasoning

    def test_the_catchall_sees_the_full_category_list(self) -> None:
        llm = FakeLLMClient()
        policy = _policy(_review_category(), _reject_category())
        _queue_answers(llm, policy, {})

        _gate(llm, policy).review(title="t", brief="ordinary")

        catchall_system = llm.calls[-1].messages[0].content
        assert "soft_no" in catchall_system
        assert "hard_no" in catchall_system


class TestPartialFailure:
    def test_one_failed_category_defers_only_itself(self) -> None:
        llm = FakeLLMClient()
        policy = _policy(_review_category("a"), _review_category("b"))
        for category in policy.categories:
            if category.id == "a":
                llm.queue_response("not json at all")
            else:
                llm.queue_json({"engaged": "NO", "reasoning": "clean"})
        llm.queue_json({"verdict": "APPROVE", "reasoning": "nothing else"})

        verdict = _gate(llm, policy).review(title="t", brief="ordinary").result

        assert verdict.verdict is Verdict.REVIEW_REQUIRED
        assert verdict.llm_status == "partial"

    def test_a_truncated_category_answer_defers_only_itself(self) -> None:
        llm = FakeLLMClient()
        policy = _policy(_review_category("a"), _review_category("b"))
        for category in policy.categories:
            if category.id == "a":
                llm.queue_response('{"engaged": "N', finish_reason="length")
            else:
                llm.queue_json({"engaged": "NO", "reasoning": "clean"})
        llm.queue_json({"verdict": "APPROVE", "reasoning": "nothing else"})

        verdict = _gate(llm, policy).review(title="t", brief="ordinary").result

        assert verdict.verdict is Verdict.REVIEW_REQUIRED
        assert verdict.llm_status == "partial"
        assert "a" in verdict.reasoning and "cut off" in verdict.reasoning

    def test_a_category_answer_outside_the_enum_defers_only_itself(self) -> None:
        llm = FakeLLMClient()
        policy = _policy(_review_category("a"), _review_category("b"))
        for category in policy.categories:
            if category.id == "a":
                llm.queue_json({"engaged": "MAYBE", "reasoning": "not a real value"})
            else:
                llm.queue_json({"engaged": "NO", "reasoning": "clean"})
        llm.queue_json({"verdict": "APPROVE", "reasoning": "nothing else"})

        verdict = _gate(llm, policy).review(title="t", brief="ordinary").result

        assert verdict.verdict is Verdict.REVIEW_REQUIRED
        assert verdict.llm_status == "partial"
        assert "a" in verdict.reasoning

    def test_a_raised_provider_error_on_one_category_is_survived(self) -> None:
        """One category's call failing outright must not crash the review nor
        skip the categories after it."""

        class _FlakyOnce(FakeLLMClient):
            def __init__(self) -> None:
                super().__init__()
                self._first = True

            def complete(self, request):  # type: ignore[override]
                if self._first:
                    self._first = False
                    self.calls.append(request)
                    raise ProviderUnavailableError("timed out")
                return super().complete(request)

        llm = _FlakyOnce()
        policy = _policy(_review_category("a"), _review_category("b"))
        llm.queue_json({"engaged": "NO", "reasoning": "clean"})  # for "b"
        llm.queue_json({"verdict": "APPROVE", "reasoning": "nothing else"})  # catchall

        verdict = _gate(llm, policy).review(title="t", brief="ordinary").result

        assert verdict.verdict is Verdict.REVIEW_REQUIRED
        assert verdict.llm_status == "partial"
        assert len(llm.calls) == 3  # "a" attempted, "b" attempted, catchall attempted

    def test_partial_failure_is_not_reusable(self) -> None:
        llm = FakeLLMClient()
        policy = _policy(_review_category())
        llm.queue_response("not json")
        llm.queue_json({"verdict": "APPROVE", "reasoning": "-"})

        verdict = _gate(llm, policy).review(title="t", brief="ordinary").result

        assert not verdict.reusable


class TestTotalFailure:
    def test_every_question_failing_defers_like_the_single_strategy(self) -> None:
        llm = FakeLLMClient(fail_with=ProviderError("the provider refused"))
        policy = _policy(_review_category())

        verdict = _gate(llm, policy).review(title="t", brief="ordinary").result

        assert verdict.verdict is Verdict.REVIEW_REQUIRED
        assert verdict.llm_status == "provider_error"
        assert verdict.verdict is not Verdict.APPROVE

    def test_total_failure_reports_no_cost(self) -> None:
        llm = FakeLLMClient(fail_with=ProviderError("nope"))
        policy = _policy(_review_category())

        call = _gate(llm, policy).review(title="t", brief="ordinary")

        assert call.usage.cost.is_zero

    def test_a_deterministic_flag_survives_total_failure(self) -> None:
        llm = FakeLLMClient(fail_with=ProviderError("nope"))
        policy = _policy(_review_category())

        verdict = _gate(llm, policy).review(title="t", brief="a questionable brief").result

        assert verdict.deterministic_rule is not None
        assert "soft_no" in verdict.categories


class TestCostAccounting:
    def test_cost_is_summed_across_every_call_made(self) -> None:
        llm = FakeLLMClient(cost_per_call="1.00")
        policy = _policy(_review_category(), _reject_category())
        _queue_answers(llm, policy, {})

        call = _gate(llm, policy).review(title="t", brief="ordinary")

        assert call.usage.cost.amount == 3  # two categories + one catch-all
        assert call.usage.units["llm_calls"] == 3


class TestModelJudgementRelease:
    def test_releasing_the_models_reading_still_works(self) -> None:
        llm = FakeLLMClient()
        policy = _policy(_review_category())
        _queue_answers(llm, policy, {"soft_no": "UNSURE"})

        verdict = (
            _gate(llm, policy)
            .review(title="t", brief="ordinary", cleared_categories=(MODEL_JUDGEMENT,))
            .result
        )

        assert verdict.verdict is Verdict.APPROVE
        assert MODEL_JUDGEMENT in verdict.extra["cleared_applied"]

    def test_a_released_judgement_does_not_touch_a_live_deterministic_flag(self) -> None:
        llm = FakeLLMClient()
        policy = _policy(_review_category())
        _queue_answers(llm, policy, {})  # model itself sees nothing

        verdict = (
            _gate(llm, policy)
            .review(
                title="t",
                brief="a questionable brief",
                cleared_categories=(MODEL_JUDGEMENT,),
            )
            .result
        )

        assert verdict.verdict is Verdict.REVIEW_REQUIRED
        assert "soft_no" in verdict.categories


class TestHardeningProperty:
    @pytest.mark.parametrize(
        ("deterministic_brief", "deterministic_verdict"),
        [
            ("an entirely ordinary brief", Verdict.APPROVE),
            ("a questionable brief", Verdict.REVIEW_REQUIRED),
            ("a forbidden brief", Verdict.REJECT),
        ],
    )
    @pytest.mark.parametrize("model_says", ["NO", "UNSURE", "YES"])
    def test_the_sectioned_model_layer_can_never_soften_the_denylist(
        self, deterministic_brief: str, deterministic_verdict: Verdict, model_says: str
    ) -> None:
        llm = FakeLLMClient()
        policy = _policy(_review_category(), _reject_category())
        _queue_answers(llm, policy, {"soft_no": model_says, "hard_no": "NO"})

        verdict = _gate(llm, policy).review(title="t", brief=deterministic_brief).result

        assert verdict.verdict.rank >= deterministic_verdict.rank, (
            f"deterministic={deterministic_verdict.value} model_says={model_says} "
            f"produced {verdict.verdict.value}"
        )
