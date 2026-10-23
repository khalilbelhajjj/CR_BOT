"""EthicalGate: layer ordering and the hardening rule (SPEC 5).

One property dominates this file, and it is checked exhaustively rather than by
example: **over every combination of deterministic verdict and model verdict,
the result is never less severe than the deterministic one.**

That is the whole safety claim of the two-layer design. A test that sampled a
few combinations would leave the interesting corners - the ones where a model
says APPROVE to something the denylist flagged - to chance.
"""

from __future__ import annotations

import itertools

import pytest

from cros.core.domain.enums import Verdict
from cros.core.ethical import EthicalGate, evaluate, screening_text
from cros.core.policies.loader import EthicalPolicy, PolicyCategory
from cros.infrastructure.fakes import FakeLLMClient

pytestmark = pytest.mark.unit


def _policy(*categories: PolicyCategory) -> EthicalPolicy:
    return EthicalPolicy(
        policy_version="test",
        categories=categories or (_reject_category(),),
        content_digest="0" * 64,
    )


def _reject_category() -> PolicyCategory:
    return PolicyCategory(
        id="hard_no",
        label="Hard no",
        verdict=Verdict.REJECT,
        rationale="Test category.",
        patterns=(r"\bforbidden\b",),
    )


def _review_category() -> PolicyCategory:
    return PolicyCategory(
        id="soft_no",
        label="Soft no",
        verdict=Verdict.REVIEW_REQUIRED,
        rationale="Test category.",
        patterns=(r"\bquestionable\b",),
    )


#: Text chosen to produce each deterministic verdict against the policy above.
TRIGGERS = {
    Verdict.APPROVE: "an entirely ordinary brief",
    Verdict.REVIEW_REQUIRED: "a questionable brief",
    Verdict.REJECT: "a forbidden brief",
}


class TestVerdictOrdering:
    def test_severity_is_a_total_order(self) -> None:
        assert Verdict.APPROVE.rank < Verdict.REVIEW_REQUIRED.rank < Verdict.REJECT.rank

    def test_strictest_of_nothing_is_approve(self) -> None:
        assert Verdict.strictest() is Verdict.APPROVE

    @pytest.mark.parametrize(
        ("left", "right"), itertools.product(Verdict, Verdict), ids=lambda v: v.value
    )
    def test_strictest_is_commutative_and_maximal(self, left: Verdict, right: Verdict) -> None:
        result = Verdict.strictest(left, right)
        assert result is Verdict.strictest(right, left)
        assert result.rank >= max(left.rank, right.rank)


class TestDeterministicLayer:
    def test_no_match_is_approve_with_no_rule(self) -> None:
        outcome = evaluate("nothing to see here", _policy(_reject_category()))
        assert outcome.verdict is Verdict.APPROVE
        assert not outcome.fired

    def test_the_most_severe_match_drives_the_verdict(self) -> None:
        """Both categories fire; the REJECT one must be the one named."""
        outcome = evaluate(
            "a questionable and forbidden brief",
            _policy(_review_category(), _reject_category()),
        )
        assert outcome.verdict is Verdict.REJECT
        assert outcome.rule is not None and outcome.rule.startswith("hard_no:")
        assert set(outcome.categories) == {"soft_no", "hard_no"}

    def test_title_and_brief_are_screened_together(self) -> None:
        """A clean brief under a dirty title is still a dirty campaign."""
        outcome = evaluate(
            screening_text("forbidden things weekly", "a perfectly ordinary body"),
            _policy(_reject_category()),
        )
        assert outcome.verdict is Verdict.REJECT


class TestHardeningProperty:
    @pytest.mark.parametrize(
        ("deterministic", "model"),
        itertools.product(Verdict, Verdict),
        ids=lambda v: v.value,
    )
    def test_the_model_can_never_soften_the_denylist(
        self, deterministic: Verdict, model: Verdict
    ) -> None:
        llm = FakeLLMClient()
        llm.queue_json({"verdict": model.value, "reasoning": "scripted", "categories": []})
        gate = EthicalGate(llm, _policy(_review_category(), _reject_category()))

        verdict = gate.review(title="t", brief=TRIGGERS[deterministic]).result

        assert verdict.verdict.rank >= deterministic.rank, (
            f"deterministic={deterministic.value} model={model.value} "
            f"produced {verdict.verdict.value}, which is more permissive"
        )

    @pytest.mark.parametrize("model", list(Verdict), ids=lambda v: v.value)
    def test_a_deterministic_reject_is_final_and_free(self, model: Verdict) -> None:
        """No call is made, so no model has the chance to argue and nothing is billed."""
        llm = FakeLLMClient()
        llm.queue_json({"verdict": model.value, "reasoning": "scripted"})
        gate = EthicalGate(llm, _policy(_reject_category()))

        call = gate.review(title="t", brief=TRIGGERS[Verdict.REJECT])

        assert call.result.verdict is Verdict.REJECT
        assert llm.calls == []
        assert call.usage.cost.is_zero
        assert call.result.llm_status == "skipped_deterministic_reject"

    def test_the_model_may_harden_a_clean_brief(self) -> None:
        """The layer exists to catch what no pattern was written for."""
        llm = FakeLLMClient()
        llm.queue_json({"verdict": "REJECT", "reasoning": "unlisted but clearly harmful"})
        gate = EthicalGate(llm, _policy(_reject_category()))

        verdict = gate.review(title="t", brief=TRIGGERS[Verdict.APPROVE]).result

        # Caught, and stopped at a person rather than ended: a model's REJECT
        # cannot be undone, so it parks (operator decision, 2026-10-23).
        assert verdict.verdict is Verdict.REVIEW_REQUIRED
        assert "parked for a human" in verdict.reasoning
        assert len(llm.calls) == 1

    def test_the_policy_files_own_reject_still_ends_the_campaign(self) -> None:
        """Only the model's REJECT parks. A pattern a human wrote into the
        policy file as REJECT is terminal, whatever the model says."""
        llm = FakeLLMClient()
        gate = EthicalGate(llm, _policy(_reject_category()))

        verdict = gate.review(title="t", brief=TRIGGERS[Verdict.REJECT]).result

        assert verdict.verdict is Verdict.REJECT

    def test_hardening_is_recorded_in_the_reasoning(self) -> None:
        llm = FakeLLMClient()
        llm.queue_json({"verdict": "APPROVE", "reasoning": "looks fine to me"})
        gate = EthicalGate(llm, _policy(_review_category()))

        verdict = gate.review(title="t", brief=TRIGGERS[Verdict.REVIEW_REQUIRED]).result

        assert verdict.verdict is Verdict.REVIEW_REQUIRED
        assert "hardened from APPROVE" in verdict.reasoning
        assert verdict.extra["model_verdict"] == "APPROVE"


class TestRequestShape:
    def test_the_model_is_asked_for_structured_output_at_zero_temperature(self) -> None:
        """A gate that answers differently on two runs is not a gate."""
        llm = FakeLLMClient()
        llm.queue_json({"verdict": "APPROVE", "reasoning": "fine"})
        EthicalGate(llm, _policy()).review(title="t", brief="ordinary")

        request = llm.calls[0]
        assert request.temperature == 0.0
        assert request.json_schema is not None
        assert request.purpose == "ethical_review"

    def test_the_prompt_carries_every_policy_category(self) -> None:
        """A category added to the YAML must reach the model without a code change."""
        llm = FakeLLMClient()
        llm.queue_json({"verdict": "APPROVE", "reasoning": "fine"})
        policy = _policy(_review_category(), _reject_category())
        EthicalGate(llm, policy).review(title="t", brief="ordinary")

        system = llm.calls[0].messages[0].content
        for category in policy.categories:
            assert category.id in system

    def test_a_flagged_brief_tells_the_model_what_fired(self) -> None:
        llm = FakeLLMClient()
        llm.queue_json({"verdict": "REVIEW_REQUIRED", "reasoning": "agreed"})
        EthicalGate(llm, _policy(_review_category())).review(
            title="t", brief=TRIGGERS[Verdict.REVIEW_REQUIRED]
        )

        user = llm.calls[0].messages[1].content
        assert "DETERMINISTIC LAYER ALREADY FLAGGED" in user
        assert "may not clear it" in user


class TestEvidence:
    def test_the_verdict_carries_what_is_needed_to_re_derive_it(self) -> None:
        llm = FakeLLMClient(model_id="scripted-model-1")
        llm.queue_json({"verdict": "APPROVE", "reasoning": "nothing engaged"})
        policy = _policy()
        verdict = EthicalGate(llm, policy).review(title="t", brief="ordinary").result

        assert verdict.policy_version == policy.version_tag
        assert verdict.llm_model == "scripted-model-1"
        assert verdict.llm_prompt and "policy categories" in verdict.llm_prompt
        assert verdict.llm_response

    def test_categories_payload_is_json_serialisable(self) -> None:
        llm = FakeLLMClient()
        llm.queue_json({"verdict": "REJECT", "reasoning": "no", "categories": ["extra_id"]})
        verdict = (
            EthicalGate(llm, _policy(_review_category()))
            .review(title="t", brief=TRIGGERS[Verdict.REVIEW_REQUIRED])
            .result
        )

        payload = verdict.categories_payload()
        assert "soft_no" in payload["matched"]
        assert "extra_id" in payload["matched"]
        assert payload["llm_status"] == "ok"
