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
from cros.core.risk import RiskContext, assess, resolve_targets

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


# =============================================================================
# Which platforms a campaign is actually aimed at
#
# Not a fact anybody writes down: nothing in CROS allocates an account to a
# campaign, so this is inferred from the inventory and the brief. Inferring it
# wrongly is how a gate raises a factor about something that was never going to
# happen, which is worse than the empty default it replaced - that one could
# only ever stay silent.
# =============================================================================


class TestResolvingTargets:
    def test_a_brief_that_names_no_platforms_targets_whatever_exists(self) -> None:
        assert resolve_targets(("tiktok", "youtube"), ()) == ("tiktok", "youtube")

    def test_only_the_permitted_channels_are_targets(self) -> None:
        """The case that must not raise a factor.

        A TikTok-only brief, an operator who also owns a YouTube channel: the
        post is going to TikTok, and reporting "target platform outside the
        brief" because of a channel nothing would have used is a wrong verdict.
        """
        assert resolve_targets(("tiktok", "youtube"), ("tiktok",)) == ("tiktok",)

    def test_a_brief_permitting_nothing_available_names_what_there_is(self) -> None:
        """The case the whole thing exists for.

        A brief that permits only platforms nobody has a channel on is a
        campaign that cannot be served, and it should say so before a render is
        spent on it. Returning the available set is what makes the factor fire
        *and* name them.
        """
        available = ("tiktok",)
        assert resolve_targets(available, ("youtube",)) == available

    def test_nothing_linked_is_no_target_either_way(self) -> None:
        """Empty in, empty out.

        The execution factor skips an empty target set, which is right: having
        no channel at all is an eligibility problem with a remedy attached, not
        a risk factor, and saying it twice in two vocabularies helps nobody.
        """
        assert resolve_targets((), ("tiktok",)) == ()


class TestAcceptingAFactor:
    """A human reading something is the only thing that retires a factor.

    The gap this closes was found by driving a real brief the whole way. Every
    real brief has clauses a schema cannot hold - this one had eight - and
    ``unparsed_clauses`` is HIGH, so every real brief parked at the risk gate
    for ever. The operator had already read those eight clauses, in order to
    release the campaign from its *first* park. There was no way to say so.
    """

    #: ``CLEAN`` with the one thing every real brief has: a clause the schema
    #: could not hold.
    UNREAD = CLEAN.model_copy(update={"unparsed_clauses": ("a clause nobody could map",)})

    def _brief_with_unread_clauses(self) -> RulesSpec:
        return self.UNREAD

    def test_an_unread_clause_is_high_until_somebody_reads_it(self) -> None:
        rules = self._brief_with_unread_clauses()

        assessment = assess(rules, (ContentType.CREATIVE_CLIP,), OK_CONTEXT)

        assert any(f.code == "unparsed_clauses" for f in assessment.factors)
        assert assessment.level is RiskLevel.HIGH

    def test_accepting_it_lowers_the_level(self) -> None:
        rules = self._brief_with_unread_clauses()

        before = assess(rules, (ContentType.CREATIVE_CLIP,), OK_CONTEXT)
        after = assess(
            rules, (ContentType.CREATIVE_CLIP,), OK_CONTEXT, acknowledged=("unparsed_clauses",)
        )

        assert before.level is RiskLevel.HIGH
        assert after.level is RiskLevel.LOW
        assert after.acknowledged == ("unparsed_clauses",)

    def test_the_factor_is_still_reported(self) -> None:
        """Dropped from the level, never from the record.

        A factor that vanished when accepted would make an accepted risk
        indistinguishable from one that never fired, which is the opposite of
        what an audit trail is for.
        """
        assessment = assess(
            self._brief_with_unread_clauses(),
            (ContentType.CREATIVE_CLIP,),
            OK_CONTEXT,
            acknowledged=("unparsed_clauses",),
        )

        assert any(f.code == "unparsed_clauses" for f in assessment.factors)
        assert "unparsed_clauses" in assessment.payload()["acknowledged"]
        assert "Accepted by the operator" in assessment.explain()

    def test_a_factor_nobody_may_accept_is_not_accepted(self) -> None:
        """The list is short and the reason is uniform: an acknowledgement can
        only retire a factor whose whole content is "this was not looked at".

        A platform the brief does not permit is a fact about the account
        inventory, and a sentence does not change what channels exist.
        """
        rules = CLEAN.model_copy(
            update={"publication": PublicationRules(allowed_platforms=("tiktok",))}
        )
        context = RiskContext(publish_mode=PublishMode.OFFICIAL_API, target_platforms=("youtube",))

        before = assess(rules, context=context)
        after = assess(rules, context=context, acknowledged=("platform_not_permitted",))

        assert after.level is before.level
        assert after.acknowledged == ()

    def test_accepting_one_factor_leaves_the_others_counting(self) -> None:
        rules = CLEAN.model_copy(
            update={
                "publication": PublicationRules(allowed_platforms=("tiktok",)),
                "unparsed_clauses": ("a clause nobody could map",),
            }
        )
        context = RiskContext(publish_mode=PublishMode.OFFICIAL_API, target_platforms=("youtube",))

        assessment = assess(rules, context=context, acknowledged=("unparsed_clauses",))

        # The platform factor is untouched and still HIGH, so the level is too.
        assert assessment.level.rank >= RiskLevel.HIGH.rank
