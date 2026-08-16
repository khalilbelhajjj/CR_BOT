"""RiskGate: ordinal levels, contributing factors, no invented numbers.

Two properties matter more than any individual rule:

**Monotonicity.** Because the level is the maximum over factors, adding a factor
can never lower it. A more thorough assessment is therefore never a more
optimistic one - which is the behaviour you want from something whose job is to
notice problems.

**No probabilities.** Nothing in a risk payload may look like a measured
quantity. "HIGH, because no rights grant is on file" invites the right kind of
scepticism; "ban risk: 3%" invites trust that a sample of tens of clips cannot
support (SPEC 7.2, V7 correction #2).
"""

from __future__ import annotations

import json
from decimal import Decimal

import pytest

from cros.core.domain.enums import (
    ConfidenceLevel,
    ContentType,
    PublishMode,
    RiskLevel,
)
from cros.core.domain.rules_spec import (
    ContentConstraints,
    ModificationPolicy,
    PayoutModel,
    PayoutTerms,
    PublicationRules,
    RightsGrant,
    RulesSpec,
)
from cros.core.risk import RiskContext, assess

pytestmark = pytest.mark.unit

#: A brief with nothing wrong with it: quantified, fully parsed, disclosure
#: mandated, editing policy stated.
CLEAN = RulesSpec(
    payout=PayoutTerms(model_type=PayoutModel.PER_THOUSAND_VIEWS, rate=Decimal("2")),
    content=ContentConstraints(
        modification_policy=ModificationPolicy.EDITING_ALLOWED,
        required_disclosure="#ad",
    ),
)

#: An execution context with a lawful path available.
OK_CONTEXT = RiskContext(publish_mode=PublishMode.OFFICIAL_API)


class TestBaseline:
    def test_a_clean_brief_on_an_official_api_is_low(self) -> None:
        assessment = assess(CLEAN, (ContentType.CREATIVE_CLIP,), OK_CONTEXT)
        assert assessment.level is RiskLevel.LOW
        assert assessment.factors == ()

    def test_no_factors_still_explains_itself(self) -> None:
        assert "no risk factors" in assess(CLEAN, (), OK_CONTEXT).explain()


class TestBlocking:
    def test_republication_with_no_grant_is_blocked(self) -> None:
        """A copyright strike is permanent; no expected value offsets it."""
        assessment = assess(CLEAN, (ContentType.DIRECT_CLIP,), OK_CONTEXT)
        assert assessment.level is RiskLevel.BLOCKED
        assert assessment.is_blocked
        assert any(f.code == "rights_absent" for f in assessment.factors)

    def test_no_authorised_publishing_path_is_blocked(self) -> None:
        assessment = assess(CLEAN, (ContentType.CREATIVE_CLIP,), RiskContext())
        assert assessment.level is RiskLevel.BLOCKED
        assert any(f.code == "publish_mode_unsupported" for f in assessment.factors)

    def test_blocked_is_reserved_for_no_lawful_path(self) -> None:
        """Everything short of that must stay reviewable rather than terminal."""
        messy = RulesSpec(unparsed_clauses=("something nobody could read",))
        assessment = assess(messy, (ContentType.CREATIVE_CLIP,), OK_CONTEXT)
        assert assessment.level is RiskLevel.HIGH


class TestRightsGradations:
    def test_an_unscoped_grant_is_high_not_blocked(self) -> None:
        spec = RulesSpec(rights_grant=RightsGrant(clause_text="You may use our material."))
        assessment = assess(spec, (ContentType.DIRECT_CLIP,), OK_CONTEXT)
        assert assessment.level is RiskLevel.HIGH
        assert any(f.code == "rights_unscoped" for f in assessment.factors)

    def test_a_grant_covering_only_some_types_is_high(self) -> None:
        spec = RulesSpec(
            rights_grant=RightsGrant(
                clause_text="Repost unedited only.",
                covers_content_types=(ContentType.NO_MODIFICATION,),
            )
        )
        assessment = assess(
            spec, (ContentType.NO_MODIFICATION, ContentType.DIRECT_CLIP), OK_CONTEXT
        )
        assert any(f.code == "rights_partial" for f in assessment.factors)

    def test_a_grant_with_no_evidence_link_is_medium(self) -> None:
        """A clause nobody can re-verify after the brief is edited."""
        spec = RulesSpec(
            payout=CLEAN.payout,
            content=CLEAN.content,
            rights_grant=RightsGrant(
                clause_text="Clip freely.",
                covers_content_types=(ContentType.DIRECT_CLIP,),
            ),
        )
        assessment = assess(spec, (ContentType.DIRECT_CLIP,), OK_CONTEXT)
        assert assessment.level is RiskLevel.MEDIUM
        assert any(f.code == "rights_unevidenced" for f in assessment.factors)

    def test_a_fully_evidenced_grant_adds_no_rights_factor(self) -> None:
        spec = RulesSpec(
            payout=CLEAN.payout,
            content=CLEAN.content,
            rights_grant=RightsGrant(
                clause_text="Clip freely.",
                source_url="https://example.invalid/brief",
                evidence_key="evidence/brief.png",
                covers_content_types=(ContentType.DIRECT_CLIP,),
            ),
        )
        assessment = assess(spec, (ContentType.DIRECT_CLIP,), OK_CONTEXT)
        assert not [f for f in assessment.factors if f.code.startswith("rights_")]


class TestComprehension:
    def test_unparsed_clauses_are_high(self) -> None:
        spec = RulesSpec(payout=CLEAN.payout, content=CLEAN.content, unparsed_clauses=("x",))
        assert assess(spec, (), OK_CONTEXT).level is RiskLevel.HIGH

    def test_parser_warnings_alone_are_medium(self) -> None:
        spec = RulesSpec(payout=CLEAN.payout, content=CLEAN.content, parser_warnings=("unsure",))
        assert assess(spec, (), OK_CONTEXT).level is RiskLevel.MEDIUM

    def test_an_unquantified_payout_is_flagged(self) -> None:
        spec = RulesSpec(content=CLEAN.content)
        codes = {f.code for f in assess(spec, (), OK_CONTEXT).factors}
        assert "payout_unquantified" in codes

    def test_an_unstated_edit_policy_is_flagged(self) -> None:
        """Absence of a stated policy is not permission to edit."""
        spec = RulesSpec(
            payout=CLEAN.payout,
            content=ContentConstraints(required_disclosure="#ad"),
        )
        codes = {f.code for f in assess(spec, (), OK_CONTEXT).factors}
        assert "modification_policy_unknown" in codes


class TestCompliance:
    def test_a_brief_without_a_disclosure_requirement_is_flagged(self) -> None:
        """The obligation is the publisher's whether or not the brief asks."""
        spec = RulesSpec(
            payout=CLEAN.payout,
            content=ContentConstraints(modification_policy=ModificationPolicy.EDITING_ALLOWED),
        )
        codes = {f.code for f in assess(spec, (), OK_CONTEXT).factors}
        assert "disclosure_unspecified" in codes

    def test_publishing_outside_the_permitted_platforms_is_high(self) -> None:
        spec = RulesSpec(
            payout=CLEAN.payout,
            content=CLEAN.content,
            publication=PublicationRules(allowed_platforms=("tiktok",)),
        )
        context = RiskContext(
            publish_mode=PublishMode.OFFICIAL_API, target_platforms=("tiktok", "youtube")
        )
        assessment = assess(spec, (), context)
        assert assessment.level is RiskLevel.HIGH
        assert any(f.code == "platform_not_permitted" for f in assessment.factors)

    def test_quarantined_accounts_raise_the_level(self) -> None:
        context = RiskContext(publish_mode=PublishMode.OFFICIAL_API, quarantined_accounts=2)
        assessment = assess(CLEAN, (), context)
        assert any(f.code == "accounts_quarantined" for f in assessment.factors)

    def test_assisted_publishing_is_noted_but_low(self) -> None:
        context = RiskContext(publish_mode=PublishMode.ASSISTED)
        assessment = assess(CLEAN, (), context)
        assert assessment.level is RiskLevel.LOW
        assert any(f.code == "publish_mode_assisted" for f in assessment.factors)


class TestMonotonicity:
    def test_adding_a_factor_never_lowers_the_level(self) -> None:
        """The property that makes a more thorough assessment trustworthy."""
        base = assess(CLEAN, (), OK_CONTEXT)

        worse_inputs = [
            (RulesSpec(payout=CLEAN.payout, content=CLEAN.content, unparsed_clauses=("x",)), ()),
            (CLEAN, (ContentType.DIRECT_CLIP,)),
            (RulesSpec(content=CLEAN.content), ()),
        ]
        for spec, types in worse_inputs:
            worse = assess(spec, types, OK_CONTEXT)
            assert worse.level.rank >= base.level.rank
            assert len(worse.factors) > len(base.factors)

    def test_the_level_is_the_maximum_of_its_factors(self) -> None:
        assessment = assess(RulesSpec(), (ContentType.DIRECT_CLIP,), RiskContext())
        assert assessment.level.rank == max(f.level.rank for f in assessment.factors)

    def test_assessment_is_deterministic(self) -> None:
        first = assess(RulesSpec(), (ContentType.DIRECT_CLIP,), RiskContext())
        second = assess(RulesSpec(), (ContentType.DIRECT_CLIP,), RiskContext())
        assert first == second


class TestConfidence:
    @pytest.mark.parametrize(
        ("observations", "expected"),
        [
            (0, ConfidenceLevel.NO_DATA),
            (3, ConfidenceLevel.LOW),
            (10, ConfidenceLevel.MEDIUM),
            (50, ConfidenceLevel.HIGH),
        ],
    )
    def test_confidence_follows_the_sample_size(
        self, observations: int, expected: ConfidenceLevel
    ) -> None:
        context = RiskContext(publish_mode=PublishMode.OFFICIAL_API, observation_count=observations)
        assessment = assess(CLEAN, (), context)
        assert assessment.confidence is expected
        assert assessment.observation_count == observations

    def test_evidence_never_lowers_the_level(self) -> None:
        """Confidence describes how sure we are, not how bad it is."""
        blocked = assess(CLEAN, (ContentType.DIRECT_CLIP,), OK_CONTEXT)
        with_history = assess(
            CLEAN,
            (ContentType.DIRECT_CLIP,),
            RiskContext(publish_mode=PublishMode.OFFICIAL_API, observation_count=500),
        )
        assert with_history.level is blocked.level


class TestNoFabricatedNumbers:
    def test_the_payload_contains_no_floats(self) -> None:
        """A decimal point in a risk report reads as a measurement."""
        assessment = assess(RulesSpec(), (ContentType.DIRECT_CLIP,), RiskContext())
        encoded = json.dumps(assessment.payload())
        decoded = json.loads(encoded)

        def walk(node: object) -> None:
            if isinstance(node, float):
                pytest.fail(f"risk payload contains a float: {node}")
            if isinstance(node, dict):
                for value in node.values():
                    walk(value)
            if isinstance(node, list):
                for item in node:
                    walk(item)

        walk(decoded)

    def test_the_payload_reports_a_level_and_its_factors(self) -> None:
        payload = assess(RulesSpec(), (ContentType.DIRECT_CLIP,), RiskContext()).payload()
        assert payload["level"] in {level.value for level in RiskLevel}
        assert payload["factors"]
        assert all({"code", "label", "level", "detail"} == set(f) for f in payload["factors"])  # type: ignore[union-attr]

    def test_confidence_is_always_reported_with_its_count(self) -> None:
        payload = assess(CLEAN, (), OK_CONTEXT).payload()
        assert "confidence" in payload
        assert "observation_count" in payload
