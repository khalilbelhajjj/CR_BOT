"""Releasing a deterministic finding, and the two narrowings that make it safe.

The gap these cover was found on the first real brief CROS parsed. The denylist
flagged ``crypto_assets`` on a brief whose only mention of crypto was a
*prohibition* - "do not use #crypto". The model read it correctly and could not
clear it, because a model may harden a verdict and never soften one. That is
right. What was wrong was the exit: from ``REVIEW_REQUIRED`` there was no way
for a human to say "I looked, it is fine", only ways to loop or to abandon.

Two mechanisms answer it and they are deliberately different in kind:

* the **mask** stops the false positive being produced, and is pure text;
* the **clearance** releases one that was produced anyway, and is a decision
  with a name and a sentence attached to it.

The property that must survive both: nothing here can make a ``REJECT`` less
severe, and nothing here touches what the *model* concluded.
"""

from __future__ import annotations

import itertools

import pytest

from cros.core.domain.enums import Verdict
from cros.core.errors import ProviderError
from cros.core.ethical import EthicalGate, evaluate
from cros.core.ethical.denylist import mask_forbidden_tags
from cros.core.ethical.models import MODEL_JUDGEMENT, EthicalVerdict
from cros.core.policies.loader import EthicalPolicy, PolicyCategory
from cros.infrastructure.fakes import FakeLLMClient

pytestmark = pytest.mark.unit


def _policy(*categories: PolicyCategory) -> EthicalPolicy:
    return EthicalPolicy(
        policy_version="test",
        categories=categories,
        content_digest="0" * 64,
    )


def _crypto() -> PolicyCategory:
    """Shaped like the real one, because the real one is what misfired."""
    return PolicyCategory(
        id="crypto_assets",
        label="Crypto assets",
        verdict=Verdict.REVIEW_REQUIRED,
        rationale="Test category.",
        patterns=(r"\b(crypto(currency)?|bitcoin)\b",),
    )


def _hard() -> PolicyCategory:
    return PolicyCategory(
        id="hard_no",
        label="Hard no",
        verdict=Verdict.REJECT,
        rationale="Test category.",
        patterns=(r"\bforbidden\b",),
    )


class TestTheBriefsOwnForbiddenTags:
    """A word the brief tells us never to use is not what the brief is about."""

    def test_a_prohibition_alone_no_longer_fires(self) -> None:
        text = "Promote the app. Do not use #crypto in any caption."

        assert evaluate(text, _policy(_crypto())).verdict is Verdict.REVIEW_REQUIRED
        assert (
            evaluate(text, _policy(_crypto()), forbidden_tags=("#crypto",)).verdict
            is Verdict.APPROVE
        )

    def test_prose_still_fires_even_when_the_tag_is_forbidden(self) -> None:
        """The case the narrowing must not get wrong.

        A genuine crypto campaign that happens to forbid ``#crypto`` - because
        the platform demotes it - is still a crypto campaign, and the mask must
        not be a way to hide one.
        """
        outcome = evaluate(
            "Promote our crypto exchange. Do not use #crypto.",
            _policy(_crypto()),
            forbidden_tags=("#crypto",),
        )

        assert outcome.verdict is Verdict.REVIEW_REQUIRED
        assert outcome.categories == ("crypto_assets",)

    def test_only_the_exact_tag_is_masked(self) -> None:
        """``#cryptonite`` is not ``#crypto``, and a prefix match would be a hole."""
        _, masked = mask_forbidden_tags("no #cryptonite here", ["#crypto"])

        assert masked == ()

    def test_the_hash_is_required(self) -> None:
        """Forbidding the *tag* says nothing about the word.

        A brief that lists ``crypto`` among its forbidden hashtags is refusing
        the hashtag; masking the bare word would let "we sell crypto" through
        on the strength of a hashtag rule.
        """
        text, masked = mask_forbidden_tags("a crypto campaign", ["crypto"])

        assert masked == ()
        assert text == "a crypto campaign"

    def test_what_was_masked_is_reported(self) -> None:
        outcome = evaluate(
            "Do not use #crypto or #bitcoin.",
            _policy(_crypto()),
            forbidden_tags=("#crypto", "bitcoin", "  ", "#unused"),
        )

        assert outcome.masked_tags == ("#crypto", "#bitcoin")


class TestReleasingAFinding:
    def test_a_released_category_stops_driving_the_verdict(self) -> None:
        outcome = evaluate(
            "A campaign about bitcoin.",
            _policy(_crypto()),
            cleared_categories=("crypto_assets",),
        )

        assert outcome.verdict is Verdict.APPROVE
        assert outcome.categories == ()
        assert outcome.cleared == ("crypto_assets",)
        assert outcome.rule is None

    def test_a_reject_is_never_releasable(self) -> None:
        """The line the whole design rests on.

        What CROS will not promote at all is written in the policy file. A
        per-campaign exception would make that file advisory, so the release is
        ignored rather than honoured - and the category is reported as having
        fired, because it did.
        """
        outcome = evaluate(
            "This is forbidden.",
            _policy(_hard()),
            cleared_categories=("hard_no",),
        )

        assert outcome.verdict is Verdict.REJECT
        assert outcome.categories == ("hard_no",)
        assert outcome.cleared == ()

    def test_releasing_one_finding_does_not_release_another(self) -> None:
        outcome = evaluate(
            "bitcoin, and also forbidden",
            _policy(_crypto(), _hard()),
            cleared_categories=("crypto_assets",),
        )

        assert outcome.verdict is Verdict.REJECT
        assert outcome.categories == ("hard_no",)

    @pytest.mark.parametrize(
        ("model_verdict", "cleared"),
        itertools.product(list(Verdict), [(), ("crypto_assets",)]),
    )
    def test_a_clearance_never_makes_the_model_more_permissive(
        self, model_verdict: Verdict, cleared: tuple[str, ...]
    ) -> None:
        """A human releases a *pattern*, never a judgement.

        Whatever the deterministic layer says, the model's own verdict is still
        combined with max - so a campaign the model wants reviewed stays
        reviewed no matter what was released.
        """
        llm = FakeLLMClient()
        llm.queue_json({"verdict": model_verdict.value, "reasoning": "-", "categories": []})
        gate = EthicalGate(llm, _policy(_crypto()))

        result = gate.review(
            title="t", brief="a bitcoin campaign", cleared_categories=cleared
        ).result

        # A model's REJECT parks rather than ends (operator decision,
        # 2026-10-23), so its floor is REVIEW_REQUIRED - never lower.
        floor = Verdict.REVIEW_REQUIRED if model_verdict is Verdict.REJECT else model_verdict
        assert result.verdict.rank >= floor.rank

    def test_the_gate_records_what_was_released(self) -> None:
        llm = FakeLLMClient()
        llm.queue_json({"verdict": "APPROVE", "reasoning": "-", "categories": []})
        gate = EthicalGate(llm, _policy(_crypto()))

        result = gate.review(
            title="t", brief="a bitcoin campaign", cleared_categories=("crypto_assets",)
        ).result

        assert result.verdict is Verdict.APPROVE
        assert result.cleared == ("crypto_assets",)
        assert result.categories_payload()["cleared"] == ["crypto_assets"]


class TestReleasingTheModelsOwnReading:
    """The half the first version of this got wrong.

    The release was scoped to patterns, on the argument that a model judgement
    varies per call and so cannot be a stable fact. The very first real brief
    it was tried on disproved that: the pattern stopped firing, and the model
    parked the campaign anyway - correctly - because it could not rule
    something out *from the brief alone*. That is the commonest real park, and
    it is precisely the question a human closes by looking at the material.

    So it is releasable, under the same three scopes and with the same two
    refusals: never a REJECT, and never a verdict the model did not give.
    """

    def _gate(self, verdict: str) -> EthicalGate:
        llm = FakeLLMClient()
        llm.queue_json({"verdict": verdict, "reasoning": "cannot rule it out", "categories": []})
        return EthicalGate(llm, _policy(_crypto()))

    def test_a_model_deferral_parks_when_nothing_is_released(self) -> None:
        result = self._gate("REVIEW_REQUIRED").review(title="t", brief="a clean brief").result

        assert result.verdict is Verdict.REVIEW_REQUIRED

    def test_releasing_it_lets_the_brief_through(self) -> None:
        result = (
            self._gate("REVIEW_REQUIRED")
            .review(title="t", brief="a clean brief", cleared_categories=(MODEL_JUDGEMENT,))
            .result
        )

        assert result.verdict is Verdict.APPROVE
        assert result.extra["model_verdict"] == "REVIEW_REQUIRED"
        assert MODEL_JUDGEMENT in result.extra["cleared_applied"]
        assert "released by a human" in result.reasoning

    def test_a_model_reject_parks_and_the_operators_release_decides(self) -> None:
        """A model's REJECT is a deferral to a person since 2026-10-23, so the
        person's release is what decides it - without one it stays parked."""
        parked = self._gate("REJECT").review(title="t", brief="a clean brief").result
        released = (
            self._gate("REJECT")
            .review(title="t", brief="a clean brief", cleared_categories=(MODEL_JUDGEMENT,))
            .result
        )

        assert parked.verdict is Verdict.REVIEW_REQUIRED
        assert released.verdict is Verdict.APPROVE

    def test_the_deterministic_layer_still_stands(self) -> None:
        """Releasing the model's reading says nothing about the patterns.

        The brief here trips ``crypto_assets``, which was not released - so the
        campaign still parks, on the finding that is still live.
        """
        result = (
            self._gate("REVIEW_REQUIRED")
            .review(title="t", brief="a bitcoin campaign", cleared_categories=(MODEL_JUDGEMENT,))
            .result
        )

        assert result.verdict is Verdict.REVIEW_REQUIRED
        assert result.categories == ("crypto_assets",)

    def test_a_provider_failure_is_not_a_judgement_to_release(self) -> None:
        """Overriding a timeout would approve a brief nothing ever assessed."""
        llm = FakeLLMClient(fail_with=ProviderError("the provider is down", provider="fake"))
        gate = EthicalGate(llm, _policy(_crypto()))

        result = gate.review(
            title="t", brief="a clean brief", cleared_categories=(MODEL_JUDGEMENT,)
        ).result

        assert result.verdict is Verdict.REVIEW_REQUIRED
        assert result.extra.get("cleared_applied") == []

    def test_the_release_is_recorded_as_asked_for_not_as_applied(self) -> None:
        """The cache is keyed on the question, not on the answer.

        A release of ``crypto_assets`` on a brief where the tag masking already
        stopped it matching applies to nothing. Recording the empty result
        would make every later run miss the cache and pay for the same call
        again - which is exactly what a release is supposed to stop.
        """
        result = (
            self._gate("APPROVE")
            .review(
                title="t",
                brief="a clean brief",
                cleared_categories=("crypto_assets",),
            )
            .result
        )

        assert result.cleared == ("crypto_assets",)
        assert result.extra["cleared_applied"] == []
        assert result.categories_payload()["cleared"] == ["crypto_assets"]


class TestWhatMayBeServedFromTheCache:
    """The bug underneath the reported symptom.

    "Re-run gates does nothing" had a second cause besides the missing
    release: a deferral recorded because the provider was down was cached like
    any other verdict, so every later run read the outage back.
    """

    def test_a_verdict_the_model_gave_is_reusable(self) -> None:
        assert EthicalVerdict(
            verdict=Verdict.APPROVE, reasoning="-", policy_version="x", llm_status="ok"
        ).reusable

    def test_a_deterministic_reject_is_reusable_without_a_model(self) -> None:
        assert EthicalVerdict(
            verdict=Verdict.REJECT,
            reasoning="-",
            policy_version="x",
            llm_status="skipped_deterministic_reject",
        ).reusable

    @pytest.mark.parametrize(
        "status", ["provider_error", "truncated", "unparseable", "invalid_verdict", "not_called"]
    )
    def test_a_verdict_the_model_never_gave_is_not(self, status: str) -> None:
        assert not EthicalVerdict(
            verdict=Verdict.REVIEW_REQUIRED,
            reasoning="-",
            policy_version="x",
            llm_status=status,
        ).reusable
