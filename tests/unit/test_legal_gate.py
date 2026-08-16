"""LegalGate: rights before republication (V7 correction #3).

The matrix under test is small and complete: five content types crossed with
the four states a rights grant can be in. Two of the five types republish
third-party material and need a grant; three produce original work and do not.

The case worth arguing about is a grant with no declared scope. It is neither
approved nor rejected. A real clause usually grants broad usage without
enumerating CROS's internal taxonomy, so rejecting would block legitimate work -
but "broad enough" is a reading, and readings of licences are what humans are
for.
"""

from __future__ import annotations

import pytest

from cros.core.domain.enums import ContentType, Verdict
from cros.core.domain.rules_spec import (
    ContentConstraints,
    ModificationPolicy,
    RightsGrant,
    RulesSpec,
)
from cros.core.legal import legal_gate

pytestmark = pytest.mark.unit

REPUBLISHING = (ContentType.DIRECT_CLIP, ContentType.NO_MODIFICATION)
ORIGINAL = (ContentType.CREATIVE_CLIP, ContentType.CAMPAIGN_SPECIFIC, ContentType.AI_UGC)


def _spec(
    grant: RightsGrant | None = None,
    allowed: tuple[ContentType, ...] = tuple(ContentType),
) -> RulesSpec:
    return RulesSpec(
        content=ContentConstraints(allowed_content_types=allowed),
        rights_grant=grant,
    )


class TestTypesThatNeedNoGrant:
    @pytest.mark.parametrize("content_type", ORIGINAL, ids=lambda t: t.value)
    def test_original_work_is_cleared_without_a_grant(self, content_type: ContentType) -> None:
        verdict = legal_gate.review(_spec(), (content_type,))
        assert verdict.verdict is Verdict.APPROVE
        assert verdict.cleared_types == (content_type,)


class TestTypesThatNeedAGrant:
    @pytest.mark.parametrize("content_type", REPUBLISHING, ids=lambda t: t.value)
    def test_no_grant_is_a_rejection(self, content_type: ContentType) -> None:
        """A brief inviting clipping is an instruction, not a licence."""
        verdict = legal_gate.review(_spec(), (content_type,))
        assert verdict.verdict is Verdict.REJECT
        assert "not a licence" in verdict.findings[0].reason

    @pytest.mark.parametrize("content_type", REPUBLISHING, ids=lambda t: t.value)
    def test_a_grant_naming_the_type_clears_it(self, content_type: ContentType) -> None:
        grant = RightsGrant(
            clause_text="Creators may clip and repost any episode.",
            source_url="https://example.invalid/brief",
            covers_content_types=(content_type,),
        )
        verdict = legal_gate.review(_spec(grant), (content_type,))
        assert verdict.verdict is Verdict.APPROVE

    @pytest.mark.parametrize("content_type", REPUBLISHING, ids=lambda t: t.value)
    def test_a_grant_with_no_declared_scope_goes_to_a_human(
        self, content_type: ContentType
    ) -> None:
        grant = RightsGrant(clause_text="You may use our material.")
        verdict = legal_gate.review(_spec(grant), (content_type,))
        assert verdict.verdict is Verdict.REVIEW_REQUIRED
        assert "does not say which production types" in verdict.findings[0].reason

    def test_a_grant_covering_another_type_does_not_transfer(self) -> None:
        grant = RightsGrant(
            clause_text="You may repost episodes unedited.",
            covers_content_types=(ContentType.NO_MODIFICATION,),
        )
        verdict = legal_gate.review(_spec(grant), (ContentType.DIRECT_CLIP,))
        assert verdict.verdict is Verdict.REJECT
        assert "does not extend" in verdict.findings[0].reason

    def test_a_blank_clause_is_no_clause(self) -> None:
        """``RightsGrant`` forbids an empty clause, so a whitespace one is the gap."""
        grant = RightsGrant(clause_text="   ", covers_content_types=(ContentType.DIRECT_CLIP,))
        verdict = legal_gate.review(_spec(grant), (ContentType.DIRECT_CLIP,))
        assert verdict.verdict is Verdict.REJECT
        assert "no clause text" in verdict.findings[0].reason


class TestCombinations:
    def test_one_blocked_type_drives_the_overall_verdict(self) -> None:
        verdict = legal_gate.review(_spec(), (ContentType.CREATIVE_CLIP, ContentType.DIRECT_CLIP))
        assert verdict.verdict is Verdict.REJECT

    def test_the_types_that_did_clear_are_still_reported(self) -> None:
        """A blocked type must not silently take the workable ones with it."""
        verdict = legal_gate.review(_spec(), (ContentType.CREATIVE_CLIP, ContentType.DIRECT_CLIP))
        assert verdict.cleared_types == (ContentType.CREATIVE_CLIP,)
        assert len(verdict.findings) == 2

    def test_a_type_the_brief_forbids_is_rejected_before_rights_are_considered(self) -> None:
        spec = _spec(allowed=(ContentType.CREATIVE_CLIP,))
        verdict = legal_gate.review(spec, (ContentType.DIRECT_CLIP,))
        assert verdict.verdict is Verdict.REJECT
        assert "does not permit this production type" in verdict.findings[0].reason


class TestDefaultTypes:
    def test_a_silent_brief_defaults_to_the_types_needing_no_grant(self) -> None:
        """Absence is not permission: TYPE A and D are simply not attempted."""
        verdict = legal_gate.review(RulesSpec())
        assert verdict.verdict is Verdict.APPROVE
        assert set(verdict.cleared_types) == set(ORIGINAL)

    def test_a_no_modification_brief_with_no_grant_is_blocked(self) -> None:
        spec = RulesSpec(
            content=ContentConstraints(modification_policy=ModificationPolicy.NO_MODIFICATION)
        )
        verdict = legal_gate.review(spec)
        assert verdict.verdict is Verdict.REJECT

    def test_a_brief_permitting_nothing_executable_goes_to_a_human(self) -> None:
        spec = RulesSpec(content=ContentConstraints(allowed_content_types=()))
        verdict = legal_gate.review(spec, ())
        assert verdict.verdict is Verdict.REVIEW_REQUIRED


class TestAuditPayload:
    def test_the_payload_names_every_finding(self) -> None:
        verdict = legal_gate.review(_spec(), (ContentType.CREATIVE_CLIP, ContentType.DIRECT_CLIP))
        payload = verdict.payload()
        assert payload["verdict"] == "REJECT"
        assert len(payload["findings"]) == 2  # type: ignore[arg-type]
        assert payload["cleared_types"] == ["B_CREATIVE_CLIP"]

    def test_the_clause_is_quoted_for_the_audit_trail(self) -> None:
        grant = RightsGrant(
            clause_text="  Creators   may clip\nand repost any episode.  ",
            covers_content_types=(ContentType.DIRECT_CLIP,),
        )
        verdict = legal_gate.review(_spec(grant), (ContentType.DIRECT_CLIP,))
        assert verdict.clause_excerpt == "Creators may clip and repost any episode."

    def test_a_long_clause_is_truncated_not_dropped(self) -> None:
        grant = RightsGrant(clause_text="word " * 200)
        verdict = legal_gate.review(_spec(grant), (ContentType.DIRECT_CLIP,))
        assert verdict.clause_excerpt is not None
        assert verdict.clause_excerpt.endswith("...")
        assert len(verdict.clause_excerpt) <= 243
