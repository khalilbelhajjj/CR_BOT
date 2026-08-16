"""EthicalGate: what happens when the model layer does not work (SPEC 49).

Every way a provider can fail has the same required outcome, and it is the one
property worth being paranoid about: **a broken provider never produces an
approval.**

Approving on failure is the specific bug that turns an outage into published
content nobody screened. It is not enough that the current code happens to
avoid it - each failure mode gets its own test so that a future refactor that
reintroduces one fails loudly.
"""

from __future__ import annotations

from typing import Any

import pytest

from cros.core.domain.enums import Verdict
from cros.core.errors import ProviderError, ProviderUnavailableError
from cros.core.ethical import EthicalGate
from cros.core.policies.loader import EthicalPolicy, PolicyCategory
from cros.infrastructure.fakes import FakeLLMClient

pytestmark = pytest.mark.unit

CLEAN_BRIEF = "a perfectly ordinary brief about socks"
FLAGGED_BRIEF = "a questionable brief about socks"


def _policy() -> EthicalPolicy:
    return EthicalPolicy(
        policy_version="test",
        categories=(
            PolicyCategory(
                id="soft_no",
                label="Soft no",
                verdict=Verdict.REVIEW_REQUIRED,
                rationale="Test category.",
                patterns=(r"\bquestionable\b",),
            ),
        ),
        content_digest="0" * 64,
    )


def _gate(llm: FakeLLMClient) -> EthicalGate:
    return EthicalGate(llm, _policy())


def _broken_clients() -> list[tuple[str, FakeLLMClient, str]]:
    """One client per way a provider can let us down, with its expected status."""
    unusable = FakeLLMClient(fail_with=ProviderError("the provider refused"))
    unreachable = FakeLLMClient(fail_with=ProviderUnavailableError("timed out"))
    empty = FakeLLMClient()  # nothing queued: raises ProviderError on call

    truncated = FakeLLMClient()
    truncated.queue_response('{"verdict": "APPR', finish_reason="length")

    prose = FakeLLMClient()
    prose.queue_response("Sure! I think this campaign is fine.")

    not_an_object = FakeLLMClient()
    not_an_object.queue_response("[1, 2, 3]")

    missing_key = FakeLLMClient()
    missing_key.queue_response('{"reasoning": "I forgot the verdict"}')

    unknown_verdict = FakeLLMClient()
    unknown_verdict.queue_response('{"verdict": "PROBABLY_FINE", "reasoning": "eh"}')

    wrong_type = FakeLLMClient()
    wrong_type.queue_response('{"verdict": 42, "reasoning": "eh"}')

    return [
        ("provider_refused", unusable, "provider_error"),
        ("provider_unreachable", unreachable, "provider_error"),
        ("no_response_at_all", empty, "provider_error"),
        ("truncated", truncated, "truncated"),
        ("prose_instead_of_json", prose, "unparseable"),
        ("json_but_not_an_object", not_an_object, "unparseable"),
        ("verdict_key_missing", missing_key, "invalid_verdict"),
        ("unknown_verdict_string", unknown_verdict, "invalid_verdict"),
        ("verdict_is_not_a_string", wrong_type, "invalid_verdict"),
    ]


#: Each parametrize call builds its own clients: a FakeLLMClient's queued
#: response is consumed on use, so sharing one list across tests would let the
#: first test drain it and the rest pass for the wrong reason.
IDS = [name for name, _, _ in _broken_clients()]


@pytest.mark.parametrize(("_name", "llm", "expected_status"), _broken_clients(), ids=IDS)
def test_a_broken_provider_defers_to_a_human(
    _name: str, llm: FakeLLMClient, expected_status: str
) -> None:
    verdict = _gate(llm).review(title="socks", brief=CLEAN_BRIEF).result

    assert verdict.verdict is Verdict.REVIEW_REQUIRED
    assert verdict.llm_status == expected_status


@pytest.mark.parametrize(("_name", "llm", "_status"), _broken_clients(), ids=IDS)
def test_a_broken_provider_is_never_an_approval(
    _name: str, llm: FakeLLMClient, _status: str
) -> None:
    """The single property this whole file exists for."""
    assert _gate(llm).review(title="socks", brief=CLEAN_BRIEF).result.verdict is not Verdict.APPROVE


@pytest.mark.parametrize(("_name", "llm", "_status"), _broken_clients(), ids=IDS)
def test_a_failure_does_not_clear_a_deterministic_flag(
    _name: str, llm: FakeLLMClient, _status: str
) -> None:
    verdict = _gate(llm).review(title="socks", brief=FLAGGED_BRIEF).result

    assert verdict.verdict is Verdict.REVIEW_REQUIRED
    assert verdict.deterministic_rule is not None
    assert "soft_no" in verdict.categories


class TestEvidenceOnFailure:
    def test_the_prompt_is_kept_even_when_the_call_failed(self) -> None:
        """Without the prompt, "the model failed" is unreviewable afterwards."""
        llm = FakeLLMClient(fail_with=ProviderUnavailableError("timed out"))
        verdict = _gate(llm).review(title="socks", brief=CLEAN_BRIEF).result

        assert verdict.llm_prompt
        assert verdict.llm_response is None
        assert "timed out" in verdict.extra["detail"]

    def test_a_truncated_answer_is_kept_verbatim(self) -> None:
        llm = FakeLLMClient()
        llm.queue_response('{"verdict": "APPR', finish_reason="length")
        verdict = _gate(llm).review(title="socks", brief=CLEAN_BRIEF).result

        assert verdict.llm_response == '{"verdict": "APPR'
        assert verdict.llm_model

    def test_the_reason_says_a_failure_is_not_an_approval(self) -> None:
        llm = FakeLLMClient(fail_with=ProviderError("nope"))
        verdict = _gate(llm).review(title="socks", brief=CLEAN_BRIEF).result

        assert "never an approval" in verdict.reasoning

    def test_a_failed_call_reports_no_cost(self) -> None:
        """Nothing usable came back; nothing should be attributed to the campaign."""
        llm = FakeLLMClient(fail_with=ProviderUnavailableError("timed out"))
        assert _gate(llm).review(title="socks", brief=CLEAN_BRIEF).usage.cost.is_zero


class TestValidResponsesStillWork:
    @pytest.mark.parametrize(
        "payload",
        [
            {"verdict": "APPROVE", "reasoning": "nothing engaged"},
            {"verdict": "APPROVE", "reasoning": "fine", "categories": []},
        ],
    )
    def test_a_well_formed_approval_is_honoured_on_a_clean_brief(
        self, payload: dict[str, Any]
    ) -> None:
        """The failure handling must not have made the gate unable to say yes."""
        llm = FakeLLMClient()
        llm.queue_json(payload)
        verdict = _gate(llm).review(title="socks", brief=CLEAN_BRIEF).result

        assert verdict.verdict is Verdict.APPROVE
        assert verdict.llm_status == "ok"

    def test_json_in_the_text_is_accepted_when_parsed_is_absent(self) -> None:
        """Not every provider returns pre-parsed structured output."""
        llm = FakeLLMClient()
        llm.queue_response('{"verdict": "APPROVE", "reasoning": "fine"}')
        assert _gate(llm).review(title="socks", brief=CLEAN_BRIEF).result.verdict is Verdict.APPROVE
