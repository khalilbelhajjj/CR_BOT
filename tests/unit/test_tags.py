"""Which tags go under a post (SPEC 5, SPEC 26).

Two things are being held down here and they are not the same thing:

* **the brief wins.** A tag it forbids never reaches a post, whoever proposed
  it - and until this module existed, ``forbidden_hashtags`` was parsed out of
  every brief since M1 and enforced at exactly zero use sites.
* **a proposal is never disguised as an obligation.** ``required`` and
  ``suggested`` stay separate all the way to the publisher, because an operator
  removing a tag from a card needs to know which of the two they are touching.
"""

from __future__ import annotations

import json

import pytest

from cros.core.content.tag_prompt import MIN_TRANSCRIPT_CHARS
from cros.core.content.tagger import MAX_TAG_CHARS, TagSuggester
from cros.core.content.tags import DEFAULT_LIMIT, assemble, normalise
from cros.core.domain.enums import CostCategory
from cros.core.errors import ProviderError
from cros.core.ports.llm import LLMRequest, LLMResponse
from cros.core.ports.usage import Money, ProviderCall, Usage

pytestmark = pytest.mark.unit

TRANSCRIPT = (
    "The single biggest mistake people make with an emergency fund is keeping it "
    "in a current account earning nothing at all."
)


# =============================================================================
# Assembling a plan
# =============================================================================


class TestTheBriefsObligations:
    def test_required_tags_are_kept_in_order(self) -> None:
        plan = assemble(required=("#ad", "#FocusPodcast"))
        assert plan.required == ("#ad", "#FocusPodcast")
        assert plan.all_tags == ("#ad", "#FocusPodcast")

    def test_required_tags_are_deduplicated_on_the_first_spelling(self) -> None:
        """``#MyBrand`` and ``#mybrand`` are one tag to a platform and two
        different things to the brand whose name it is."""
        plan = assemble(required=("#MyBrand", "#mybrand", "MyBrand"))
        assert plan.required == ("#MyBrand",)

    def test_required_tags_survive_past_the_limit(self) -> None:
        """An obligation is not subject to a budget. A missing disclosure is an
        undisclosed advertisement whatever the tag count says."""
        required = tuple(f"#req{n}" for n in range(DEFAULT_LIMIT + 5))
        plan = assemble(required=required)
        assert len(plan.required) == DEFAULT_LIMIT + 5


class TestWhatTheBriefForbids:
    def test_a_forbidden_suggestion_never_reaches_the_post(self) -> None:
        """The gap this module was written to close."""
        plan = assemble(forbidden=("#competitor",), suggested=("#finance", "#competitor"))

        assert plan.suggested == ("#finance",)
        assert [r.tag for r in plan.refused] == ["#competitor"]
        assert "forbids" in plan.refused[0].reason

    def test_forbidding_is_case_insensitive_and_ignores_the_hash(self) -> None:
        plan = assemble(forbidden=("competitor",), suggested=("#Competitor",))
        assert plan.suggested == ()

    def test_forbidding_is_exact_not_substring(self) -> None:
        """Deliberate. A brief forbidding ``#crypto`` that silently also dropped
        ``#cryptography`` would be a rule nobody can predict from reading it -
        and topics are the ethical and legal gates' job, not this list's."""
        plan = assemble(forbidden=("#crypto",), suggested=("#cryptography",))
        assert plan.suggested == ("#cryptography",)

    def test_a_tag_both_required_and_forbidden_makes_the_plan_unpostable(self) -> None:
        """Not resolved here. Both readings came from one parse of one piece of
        prose, and a merge function is not where that gets settled."""
        plan = assemble(required=("#ad",), forbidden=("#ad",), suggested=("#finance",))

        assert plan.conflicts == ("#ad",)
        assert plan.is_postable is False
        # Nothing else was computed: a partial plan is a plan someone might post.
        assert plan.all_tags == ()

    def test_an_ordinary_plan_is_postable(self) -> None:
        assert assemble(required=("#ad",), suggested=("#finance",)).is_postable is True


class TestSuggestions:
    def test_they_come_after_the_required_ones(self) -> None:
        """Order is load-bearing downstream: YouTube spends a 500-character tag
        budget in the order it is given, so obligations first means obligations
        are the last to be dropped."""
        plan = assemble(required=("#ad",), suggested=("#finance", "#budgeting"))
        assert plan.all_tags == ("#ad", "#finance", "#budgeting")

    def test_a_suggestion_that_repeats_a_required_tag_is_dropped_with_a_reason(self) -> None:
        plan = assemble(required=("#finance",), suggested=("#Finance",))

        assert plan.suggested == ()
        assert "already carried" in plan.refused[0].reason

    def test_suggestions_stop_at_the_limit_and_say_so(self) -> None:
        suggested = tuple(f"#tag{n}" for n in range(DEFAULT_LIMIT + 3))
        plan = assemble(suggested=suggested)

        assert len(plan.all_tags) == DEFAULT_LIMIT
        assert len(plan.refused) == 3
        assert "limit" in plan.refused[0].reason

    def test_required_tags_count_against_the_suggestion_budget(self) -> None:
        plan = assemble(
            required=tuple(f"#r{n}" for n in range(DEFAULT_LIMIT)),
            suggested=("#extra",),
        )
        assert plan.suggested == ()

    def test_blank_tags_are_dropped_without_a_refusal(self) -> None:
        """A model returning "#" is a model being a model, not an event."""
        plan = assemble(suggested=("#", "  ", "#real"))
        assert plan.suggested == ("#real",)
        assert plan.refused == ()


def test_normalise_strips_the_hash_and_folds_case() -> None:
    assert normalise("  #MyBrand ") == "mybrand"
    assert normalise("#") == ""


# =============================================================================
# Proposing them
# =============================================================================


class StubLLM:
    """Answers with whatever it was constructed with, and records the ask."""

    def __init__(self, text: str, *, truncated: bool = False, fail: bool = False) -> None:
        self._text = text
        self._truncated = truncated
        self._fail = fail
        self.requests: list[LLMRequest] = []

    @property
    def model_id(self) -> str:
        return "stub"

    def complete(self, request: LLMRequest) -> ProviderCall[LLMResponse]:
        self.requests.append(request)
        if self._fail:
            raise ProviderError("the model is down")
        return ProviderCall(
            result=LLMResponse(
                text=self._text,
                model="stub",
                finish_reason="max_tokens" if self._truncated else "end_turn",
            ),
            usage=Usage(provider="stub", category=CostCategory.LLM, cost=Money.zero()),
        )


def _answer(*tags: str) -> str:
    return json.dumps({"tags": list(tags), "reasoning": "about money"})


class TestTheSuggester:
    def test_it_proposes_what_the_model_returned(self) -> None:
        llm = StubLLM(_answer("emergencyfund", "personalfinance"))
        result = TagSuggester(llm).suggest(transcript=TRANSCRIPT).result

        assert result.tags == ("emergencyfund", "personalfinance")
        assert result.reason is None

    def test_a_leading_hash_is_stripped(self) -> None:
        result = TagSuggester(StubLLM(_answer("#finance"))).suggest(transcript=TRANSCRIPT).result
        assert result.tags == ("finance",)

    def test_duplicates_in_different_casing_are_collapsed(self) -> None:
        llm = StubLLM(_answer("Finance", "finance", "FINANCE"))
        assert TagSuggester(llm).suggest(transcript=TRANSCRIPT).result.tags == ("Finance",)

    def test_a_sentence_is_not_a_tag(self) -> None:
        long_tag = "a" * (MAX_TAG_CHARS + 1)
        llm = StubLLM(_answer(long_tag, "finance"))
        assert TagSuggester(llm).suggest(transcript=TRANSCRIPT).result.tags == ("finance",)

    def test_it_stops_at_the_maximum(self) -> None:
        llm = StubLLM(_answer(*[f"tag{n}" for n in range(20)]))
        assert len(TagSuggester(llm, maximum=4).suggest(transcript=TRANSCRIPT).result.tags) == 4

    def test_the_transcript_reaches_the_prompt(self) -> None:
        """Tags describe the clip. A tag for something absent from the video is
        a false description of it."""
        llm = StubLLM(_answer("finance"))
        TagSuggester(llm).suggest(transcript=TRANSCRIPT, platform="youtube")

        user = llm.requests[0].messages[1].content
        assert "emergency fund" in user
        assert "youtube" in user


class TestFailingClosed:
    """Every failure yields no tags. A tag layer that failed *open* would put a
    model's malfunction into a public caption."""

    def test_a_short_transcript_is_refused_before_the_call(self) -> None:
        llm = StubLLM(_answer("finance"))
        result = TagSuggester(llm).suggest(transcript="too short").result

        assert result.is_empty
        assert str(MIN_TRANSCRIPT_CHARS) in (result.reason or "")
        assert llm.requests == []

    def test_an_unreachable_model_proposes_nothing(self) -> None:
        result = TagSuggester(StubLLM("", fail=True)).suggest(transcript=TRANSCRIPT).result
        assert result.is_empty
        assert "could not be reached" in (result.reason or "")

    def test_a_truncated_answer_is_refused_rather_than_half_read(self) -> None:
        """The dangerous case: a cut-off JSON array can parse into a shorter
        valid one, so it looks like an answer."""
        llm = StubLLM(_answer("finance", "budget"), truncated=True)
        result = TagSuggester(llm).suggest(transcript=TRANSCRIPT).result

        assert result.is_empty
        assert "cut off" in (result.reason or "")

    def test_unparseable_json_proposes_nothing(self) -> None:
        result = TagSuggester(StubLLM("not json at all")).suggest(transcript=TRANSCRIPT).result
        assert result.is_empty
        assert "required format" in (result.reason or "")

    def test_an_empty_list_is_an_answer_and_carries_a_reason(self) -> None:
        """ "No tags" and "no tags because the clip is eleven words" are
        different facts, and only one is actionable."""
        result = (
            TagSuggester(StubLLM(json.dumps({"tags": []}))).suggest(transcript=TRANSCRIPT).result
        )

        assert result.is_empty
        assert result.reason is not None

    def test_a_refusal_before_the_call_still_reports_usage(self) -> None:
        """At zero, but reported: no path obtains a result without accounting."""
        call = TagSuggester(StubLLM(_answer("x"))).suggest(transcript="short")
        assert call.usage.cost.amount == 0
