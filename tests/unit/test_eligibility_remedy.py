"""What a campaign nobody can run is waiting for (SPEC 17).

"No eligible accounts" is a true sentence that leaves an operator with nothing
to do. These tests pin down the sentence that replaces it, and - more
importantly - the one thing that must never happen: telling somebody to go and
create a channel that would fail the same brief for a reason nobody mentioned.

The rule the whole module turns on: **the remedy is computed from the brief,
not from the rejection codes.** A new channel has zero followers, zero days of
age and no engagement history, and whatever platform, niche, country and
language its owner picks. So "would a channel created today qualify?" is
answerable from the brief alone, and answering it from the rejections instead
would read only the *first* failure of each account and miss the rest.
"""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest

from cros.campaign.eligibility import AccountKPI, RemedyAssessment, assess, check
from cros.campaign.eligibility.models import AccountRejection
from cros.core.domain.enums import AccountHealth, Remedy, Verdict
from cros.core.domain.rules_spec import (
    AudienceRequirements,
    PublicationRules,
    RulesSpec,
)

pytestmark = pytest.mark.unit


def _account(**overrides: object) -> AccountKPI:
    defaults: dict[str, object] = {
        "account_id": uuid.uuid4(),
        "platform": "tiktok",
        "health": AccountHealth.HEALTHY,
        "followers": 50_000,
        "niches": ("fitness",),
        "country": "FR",
        "language": "fr",
        "account_age_days": 400,
        "engagement_rate": Decimal("0.05"),
        "handle": "@test",
    }
    defaults.update(overrides)
    return AccountKPI(**defaults)  # type: ignore[arg-type]


def _spec(*, platforms: tuple[str, ...] = (), **audience: object) -> RulesSpec:
    return RulesSpec(
        audience=AudienceRequirements(**audience),  # type: ignore[arg-type]
        publication=PublicationRules(allowed_platforms=platforms),
    )


class TestWhatANewChannelCouldSatisfy:
    """The choosable half of a brief - everything picked at creation."""

    @pytest.mark.parametrize(
        "brief",
        [
            _spec(platforms=("youtube",)),
            _spec(niches=("cooking",)),
            _spec(countries=("US",)),
            _spec(languages=("de",)),
            _spec(max_followers=1_000),
        ],
        ids=["platform", "niche", "country", "language", "follower ceiling"],
    )
    def test_a_choosable_requirement_is_answered_by_a_new_channel(self, brief: RulesSpec) -> None:
        assert assess(brief).remedy is Remedy.NEW_CHANNEL

    def test_a_follower_ceiling_is_not_a_blocker(self) -> None:
        """A *maximum* is the one follower rule a fresh account passes easily.

        Worth its own test because it sits one field away from ``min_followers``
        and reads almost the same. Treating them alike would either refuse to
        suggest a channel that would work, or suggest one that cannot.
        """
        assessment = assess(_spec(max_followers=5_000))
        assert assessment.remedy is Remedy.NEW_CHANNEL
        assert assessment.blockers == ()
        assert assessment.channel is not None
        assert assessment.channel.max_followers == 5_000


class TestWhatOnlyTimeCouldSatisfy:
    """The earned half - history no new channel has, however it is set up."""

    @pytest.mark.parametrize(
        ("brief", "fragment"),
        [
            (_spec(min_followers=10_000), "10,000 followers"),
            (_spec(min_account_age_days=90), "90 day(s) old"),
            (_spec(min_engagement_rate=Decimal("0.03")), "engagement rate"),
        ],
        ids=["followers", "age", "engagement"],
    )
    def test_an_earned_requirement_rules_a_new_channel_out(
        self, brief: RulesSpec, fragment: str
    ) -> None:
        assessment = assess(brief)
        assert assessment.remedy is Remedy.ESTABLISHED_CHANNEL
        assert any(fragment in blocker for blocker in assessment.blockers)
        # No channel spec: attaching build-me-this instructions to a remedy
        # that is not "build one" is how a card ends up contradicting itself.
        assert assessment.channel is None

    def test_one_earned_requirement_outweighs_any_number_of_choosable_ones(self) -> None:
        """A brief is only satisfiable by a new channel if *every* part is."""
        brief = _spec(
            platforms=("youtube",),
            niches=("cooking",),
            languages=("de",),
            min_followers=10_000,
        )
        assert assess(brief).remedy is Remedy.ESTABLISHED_CHANNEL

    def test_a_zero_threshold_is_not_a_requirement(self) -> None:
        """``min_followers=0`` is met by an account made a minute ago.

        Reporting it as the reason a new channel would fail would be false, and
        a parser that writes 0 where it means "unstated" is not exotic.
        """
        assert assess(_spec(min_followers=0, min_account_age_days=0)).remedy is Remedy.NEW_CHANNEL


class TestUnknownsOutrankEverything:
    def test_an_unknown_metric_beats_a_new_channel(self) -> None:
        """We may already own a qualifying account and simply not know.

        Sending the operator off to create a second channel is the most
        expensive wrong answer available here, so a single unestablished figure
        takes priority over a remedy that would otherwise be NEW_CHANNEL.
        """
        rejections = (
            AccountRejection(
                account_id=uuid.uuid4(),
                label="tiktok:@a",
                code="niche_unknown",
                detail="not established",
            ),
        )
        assessment = assess(_spec(niches=("fitness",)), rejections)
        assert assessment.remedy is Remedy.RESOLVE_UNKNOWNS
        assert "tiktok:@a" in assessment.unknowns[0]
        assert "niche is not established" in assessment.unknowns[0]

    def test_a_plain_failure_is_not_an_unknown(self) -> None:
        """``niche_not_allowed`` is a fact about the account, not a gap."""
        rejections = (
            AccountRejection(
                account_id=uuid.uuid4(),
                label="tiktok:@a",
                code="niche_not_allowed",
                detail="fitness is not cooking",
            ),
        )
        assert assess(_spec(niches=("cooking",)), rejections).remedy is Remedy.NEW_CHANNEL

    def test_the_same_gap_on_the_same_account_is_reported_once(self) -> None:
        account = uuid.uuid4()
        rejections = tuple(
            AccountRejection(
                account_id=account, label="tiktok:@a", code="followers_unknown", detail="-"
            )
            for _ in range(3)
        )
        assert len(assess(_spec(min_followers=100), rejections).unknowns) == 1


class TestRemedyRouting:
    """Which remedies park a campaign and which close it.

    ``NOT_ELIGIBLE`` is terminal, so it belongs to conclusions no operator
    action reverses. "You do not own the right channel yet" is a statement
    about this week's inventory - burning a campaign for it throws away work
    that one afternoon would recover.
    """

    def test_a_missing_channel_parks_rather_than_rejects(self) -> None:
        result = check(_spec(platforms=("youtube",)), [_account(platform="tiktok")])
        assert result.verdict is Verdict.REVIEW_REQUIRED
        assert result.remedy_code is Remedy.NEW_CHANNEL

    def test_an_unknown_metric_parks_rather_than_rejects(self) -> None:
        result = check(_spec(niches=("fitness",)), [_account(niches=None)])
        assert result.verdict is Verdict.REVIEW_REQUIRED
        assert result.remedy_code is Remedy.RESOLVE_UNKNOWNS

    def test_a_brief_needing_history_still_reaches_a_terminal_verdict(self) -> None:
        """The one case with no bounded job attached.

        Nothing the operator does before the window closes produces a
        50,000-follower account, so there is no button to offer and REJECT
        stays REJECT.
        """
        result = check(_spec(min_followers=1_000_000), [_account()])
        assert result.verdict is Verdict.REJECT
        assert result.remedy_code is Remedy.ESTABLISHED_CHANNEL

    def test_an_approved_campaign_carries_no_remedy(self) -> None:
        """Nothing to fix means no fix on the card."""
        result = check(RulesSpec(), [_account()])
        assert result.approved
        assert result.remedy is None
        assert result.remedy_code is None

    def test_the_reason_names_the_fix_not_just_the_failure(self) -> None:
        result = check(_spec(platforms=("youtube",)), [_account(platform="tiktok")])
        assert "None of the 1 account(s)" in result.reason
        assert "requires a new dedicated channel" in result.reason
        assert "Platform: youtube" in result.reason


class TestNoAccountsAtAll:
    """The first run of CROS, which is the case this was written for."""

    def test_an_empty_inventory_still_says_what_to_create(self) -> None:
        result = check(_spec(platforms=("tiktok",), niches=("fitness",)), [])
        assert result.verdict is Verdict.REVIEW_REQUIRED
        assert result.remedy_code is Remedy.NEW_CHANNEL
        assert "could not be established" in result.reason
        assert "Platform: tiktok" in result.reason
        assert "Niche: fitness" in result.reason

    def test_an_empty_inventory_does_not_promise_a_channel_would_help(self) -> None:
        """With a follower minimum, the answer is an *established* account.

        Saying "create a new dedicated channel" here would send somebody to do
        work that cannot succeed.
        """
        result = check(_spec(min_followers=50_000), [])
        assert result.verdict is Verdict.REVIEW_REQUIRED
        assert result.remedy_code is Remedy.ESTABLISHED_CHANNEL
        assert "history" in result.reason


class TestTheInstructionItself:
    def test_a_silent_brief_says_the_choice_is_free(self) -> None:
        """No platform, niche or language named is not "any of ours will do".

        It means the brief imposes nothing, and the honest rendering says so
        rather than inventing a platform to fill the line.
        """
        assessment = assess(RulesSpec())
        assert assessment.remedy is Remedy.NEW_CHANNEL
        assert assessment.channel is not None
        assert assessment.channel.is_unconstrained
        assert "names no platform" in assessment.explain()

    def test_every_constraint_reaches_the_instruction(self) -> None:
        brief = _spec(
            platforms=("youtube", "tiktok"),
            niches=("cooking",),
            countries=("US",),
            languages=("en",),
            max_followers=10_000,
        )
        lines = assess(brief).channel.lines()  # type: ignore[union-attr]
        assert lines == [
            "Platform: youtube or tiktok",
            "Niche: cooking",
            "Country: US",
            "Language: en",
            "Followers: at most 10,000",
        ]

    @pytest.mark.parametrize("remedy", list(Remedy), ids=lambda r: r.value)
    def test_every_remedy_explains_itself(self, remedy: Remedy) -> None:
        """No remedy may render as an empty string or a bare enum name."""
        assessment = RemedyAssessment(remedy=remedy)
        explanation = assessment.explain()
        assert len(explanation) > 40
        assert remedy.value not in explanation

    def test_only_bounded_jobs_are_actionable(self) -> None:
        assert Remedy.NEW_CHANNEL.is_actionable
        assert Remedy.RESOLVE_UNKNOWNS.is_actionable
        assert not Remedy.ESTABLISHED_CHANNEL.is_actionable
        assert not Remedy.NONE.is_actionable

    def test_the_payload_carries_the_whole_assessment(self) -> None:
        """The audit event has to answer "why was I told to build that?"."""
        payload = assess(_spec(platforms=("youtube",))).payload()
        assert payload["remedy"] == "NEW_CHANNEL"
        assert payload["actionable"] is True
        assert payload["channel"]["platforms"] == ["youtube"]
