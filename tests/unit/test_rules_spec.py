"""RulesSpec tests (SPEC 16.2).

The design rule under test: **absence is not permission.** A constraint the
parser could not extract must never read as "anything goes".
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from pydantic import ValidationError

from cros.core.domain.enums import ContentType
from cros.core.domain.rules_spec import (
    ContentConstraints,
    ModificationPolicy,
    PayoutModel,
    PayoutTerms,
    RightsGrant,
    RulesSpec,
)

pytestmark = pytest.mark.unit


class TestPayoutTerms:
    def test_unknown_payout_is_not_quantified(self) -> None:
        """An unquantified campaign cannot be scored, so EV must refuse it."""
        assert not PayoutTerms().is_quantified

    def test_rate_without_model_is_not_quantified(self) -> None:
        assert not PayoutTerms(rate=Decimal("2")).is_quantified

    def test_model_and_rate_together_are_quantified(self) -> None:
        terms = PayoutTerms(model_type=PayoutModel.PER_THOUSAND_VIEWS, rate=Decimal("2"))
        assert terms.is_quantified


class TestContentConstraints:
    def test_inverted_duration_bounds_are_rejected(self) -> None:
        with pytest.raises(ValidationError, match="min_duration_s"):
            ContentConstraints(min_duration_s=60, max_duration_s=30)

    def test_equal_bounds_are_accepted(self) -> None:
        assert ContentConstraints(min_duration_s=30, max_duration_s=30).min_duration_s == 30

    def test_unknown_fields_are_rejected(self) -> None:
        """extra='forbid': a hallucinated field from the parser must not slip in."""
        with pytest.raises(ValidationError):
            ContentConstraints(invented_field="x")  # type: ignore[call-arg]


class TestRulesSpec:
    def test_empty_spec_requires_human_review(self) -> None:
        """A brief CROS did not understand goes to a human, not to scoring."""
        assert RulesSpec().requires_human_review()

    def test_unparsed_clauses_force_review(self) -> None:
        spec = RulesSpec(
            payout=PayoutTerms(model_type=PayoutModel.FLAT_PER_POST, rate=Decimal("5")),
            unparsed_clauses=("Bonus terms are negotiated case by case.",),
        )
        assert spec.requires_human_review()

    def test_fully_quantified_spec_does_not_require_review(self) -> None:
        spec = RulesSpec(
            payout=PayoutTerms(model_type=PayoutModel.PER_THOUSAND_VIEWS, rate=Decimal("2"))
        )
        assert not spec.requires_human_review()

    def test_spec_is_immutable(self) -> None:
        """A past decision must stay explainable against the spec it used."""
        spec = RulesSpec()
        with pytest.raises(ValidationError):
            spec.summary = "changed"  # type: ignore[misc]

    def test_is_fully_parsed_accounts_for_warnings(self) -> None:
        assert RulesSpec().is_fully_parsed
        assert not RulesSpec(parser_warnings=("payout wording ambiguous",)).is_fully_parsed


class TestContentTypePermissions:
    def test_republication_types_need_explicit_permission(self) -> None:
        """V7 #3: silence in a brief is not a licence."""
        spec = RulesSpec()
        assert not spec.permits_content_type(ContentType.DIRECT_CLIP)
        assert not spec.permits_content_type(ContentType.NO_MODIFICATION)

    def test_original_edit_types_are_allowed_by_default(self) -> None:
        spec = RulesSpec()
        assert spec.permits_content_type(ContentType.CREATIVE_CLIP)
        assert spec.permits_content_type(ContentType.AI_UGC)

    def test_explicit_allowlist_is_authoritative(self) -> None:
        spec = RulesSpec(
            content=ContentConstraints(allowed_content_types=(ContentType.DIRECT_CLIP,))
        )
        assert spec.permits_content_type(ContentType.DIRECT_CLIP)
        assert not spec.permits_content_type(ContentType.CREATIVE_CLIP)

    def test_no_modification_policy_restricts_to_type_d(self) -> None:
        spec = RulesSpec(
            content=ContentConstraints(modification_policy=ModificationPolicy.NO_MODIFICATION)
        )
        assert spec.permits_content_type(ContentType.NO_MODIFICATION)
        assert not spec.permits_content_type(ContentType.CREATIVE_CLIP)

    @pytest.mark.parametrize(
        ("content_type", "needs_rights"),
        [
            (ContentType.DIRECT_CLIP, True),
            (ContentType.NO_MODIFICATION, True),
            (ContentType.CREATIVE_CLIP, False),
            (ContentType.CAMPAIGN_SPECIFIC, False),
            (ContentType.AI_UGC, False),
        ],
    )
    def test_rights_requirement_by_type(
        self, content_type: ContentType, needs_rights: bool
    ) -> None:
        assert content_type.requires_rights_grant is needs_rights


class TestRightsGrant:
    def test_grant_requires_a_quotable_clause(self) -> None:
        with pytest.raises(ValidationError):
            RightsGrant(clause_text="")

    def test_grant_records_where_the_evidence_lives(self) -> None:
        grant = RightsGrant(
            clause_text="Creators may clip and repost any episode.",
            source_url="https://example.invalid/brief",
            evidence_key="evidence/brief-42.png",
            covers_content_types=(ContentType.DIRECT_CLIP,),
        )
        assert grant.evidence_key
        assert ContentType.DIRECT_CLIP in grant.covers_content_types

    def test_spec_without_grant_has_none(self) -> None:
        """NULL rights_grant is what the LegalGate blocks TYPE A/D on."""
        assert RulesSpec().rights_grant is None
