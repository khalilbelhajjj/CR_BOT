"""Eligibility: account KPIs against the brief (SPEC 17).

The asymmetry this file pins down:

* a requirement the brief does not state imposes **no** filter;
* a requirement the brief does state, against a value the account does not
  have, is **not** met.

Both come from the same rule - never invent what is not there. The first would
be inventing a constraint, the second would be inventing a follower count. It
looks inconsistent only if you read "unknown" as "probably fine", which is
exactly the reading that gets accounts banned.
"""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest

from cros.campaign.eligibility import AccountKPI, check, fails_brief
from cros.core.domain.enums import AccountHealth, Verdict
from cros.core.domain.rules_spec import AudienceRequirements, PublicationRules, RulesSpec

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


def _spec(**audience: object) -> RulesSpec:
    return RulesSpec(audience=AudienceRequirements(**audience))  # type: ignore[arg-type]


class TestNoAccounts:
    def test_an_empty_account_list_is_not_a_rejection(self) -> None:
        """Nothing was tested, so "no account qualifies" would be a false claim."""
        result = check(RulesSpec(), [])
        assert result.verdict is Verdict.REVIEW_REQUIRED
        assert "could not be established" in result.reason


class TestUnstatedRequirements:
    def test_a_silent_brief_filters_on_nothing(self) -> None:
        result = check(RulesSpec(), [_account()])
        assert result.verdict is Verdict.APPROVE
        assert len(result.eligible) == 1

    def test_a_silent_brief_accepts_an_account_with_unknown_metrics(self) -> None:
        """No requirement means no value is needed to satisfy it."""
        blank = _account(
            followers=None, niches=None, country=None, language=None, account_age_days=None
        )
        assert check(RulesSpec(), [blank]).verdict is Verdict.APPROVE


class TestStatedRequirements:
    def test_a_threshold_is_applied(self) -> None:
        result = check(_spec(min_followers=100_000), [_account(followers=50_000)])
        assert result.verdict is Verdict.REJECT
        assert result.rejections[0].code == "min_followers"

    def test_a_met_threshold_passes(self) -> None:
        assert check(_spec(min_followers=10_000), [_account()]).verdict is Verdict.APPROVE

    def test_an_upper_bound_is_applied(self) -> None:
        result = check(_spec(max_followers=10_000), [_account(followers=50_000)])
        assert result.rejections[0].code == "max_followers"

    @pytest.mark.parametrize(
        ("requirement", "field", "expected_code"),
        [
            ({"min_followers": 1_000}, "followers", "followers_unknown"),
            ({"max_followers": 1_000}, "followers", "followers_unknown"),
            ({"min_account_age_days": 30}, "account_age_days", "account_age_days_unknown"),
            ({"countries": ("FR",)}, "country", "country_unknown"),
            ({"languages": ("fr",)}, "language", "language_unknown"),
            ({"niches": ("fitness",)}, "niches", "niche_unknown"),
            (
                {"min_engagement_rate": Decimal("0.01")},
                "engagement_rate",
                "engagement_rate_unknown",
            ),
        ],
    )
    def test_a_stated_requirement_against_an_unknown_value_fails(
        self, requirement: dict[str, object], field: str, expected_code: str
    ) -> None:
        """We do not guess a metric in order to clear a threshold.

        The account does not pass, which is the subject here. Whether that
        lands the *campaign* at NOT_ELIGIBLE or parks it for a human is a
        separate question, and ``TestRemedyRouting`` is where it is asked.
        """
        result = check(_spec(**requirement), [_account(**{field: None})])
        assert not result.approved
        assert result.rejections[0].code == expected_code

    def test_country_matching_ignores_case(self) -> None:
        assert check(_spec(countries=("fr",)), [_account(country="FR")]).approved

    def test_language_matching_ignores_case(self) -> None:
        assert check(_spec(languages=("FR",)), [_account(language="fr")]).approved

    def test_a_country_outside_the_list_is_rejected(self) -> None:
        result = check(_spec(countries=("US", "CA")), [_account(country="FR")])
        assert result.rejections[0].code == "country_not_allowed"

    def test_engagement_rate_is_compared_exactly(self) -> None:
        strict = _spec(min_engagement_rate=Decimal("0.050001"))
        assert check(strict, [_account(engagement_rate=Decimal("0.05"))]).verdict is Verdict.REJECT


class TestHealth:
    @pytest.mark.parametrize(
        ("health", "eligible"),
        [
            (AccountHealth.HEALTHY, True),
            (AccountHealth.WATCH, False),
            (AccountHealth.QUARANTINE, False),
            (AccountHealth.DISABLED, False),
            (AccountHealth.UNKNOWN, False),
        ],
        ids=lambda v: str(v),
    )
    def test_only_healthy_accounts_are_allocated(
        self, health: AccountHealth, eligible: bool
    ) -> None:
        """UNKNOWN blocks: a state we cannot establish is not a healthy one."""
        result = check(RulesSpec(), [_account(health=health)])
        assert result.approved is eligible
        if not eligible:
            assert result.rejections[0].code == "account_health"

    def test_health_is_checked_before_anything_else(self) -> None:
        """The reason should name the thing to fix, not a downstream symptom."""
        result = check(
            _spec(min_followers=1_000_000),
            [_account(health=AccountHealth.QUARANTINE, followers=10)],
        )
        assert result.rejections[0].code == "account_health"


class TestPlatform:
    def test_an_account_off_the_permitted_platforms_is_rejected(self) -> None:
        spec = RulesSpec(publication=PublicationRules(allowed_platforms=("youtube",)))
        result = check(spec, [_account(platform="tiktok")])
        assert result.rejections[0].code == "platform_not_allowed"

    def test_an_empty_platform_list_permits_every_platform(self) -> None:
        assert check(RulesSpec(), [_account(platform="anything")]).approved


class TestReporting:
    def test_every_rejection_carries_a_reason(self) -> None:
        """ "0 eligible accounts" with no reasons is not actionable."""
        spec = _spec(min_followers=1_000_000)
        result = check(spec, [_account(), _account(health=AccountHealth.DISABLED)])

        assert result.verdict is Verdict.REJECT
        assert len(result.rejections) == 2
        assert all(r.detail for r in result.rejections)
        assert all(r.label for r in result.rejections)

    def test_a_partial_pass_is_an_approval(self) -> None:
        result = check(
            _spec(min_followers=20_000),
            [_account(followers=50_000), _account(followers=100)],
        )
        assert result.verdict is Verdict.APPROVE
        assert len(result.eligible) == 1
        assert len(result.rejections) == 1

    def test_the_payload_carries_ids_and_reasons(self) -> None:
        result = check(_spec(min_followers=20_000), [_account(followers=100)])
        payload = result.payload()

        assert payload["verdict"] == "REJECT"
        assert payload["eligible_count"] == 0
        assert payload["rejections"][0]["code"] == "min_followers"  # type: ignore[index]

    def test_eligible_ids_are_exposed_for_allocation(self) -> None:
        account = _account()
        result = check(RulesSpec(), [account])
        assert result.eligible_ids == (account.account_id,)


# =============================================================================
# The brief half, on its own
#
# ``fails_brief`` is ``_first_failure`` without the health branch, and it exists
# because publication and allocation ask different questions about health -
# HEALTHY alone may be allocated, HEALTHY or WATCH may be published as - while
# asking exactly the same question about the brief. A publisher calling the
# whole gate would refuse every WATCH channel as a side effect.
# =============================================================================


class TestFailsBrief:
    def test_a_watch_channel_that_meets_the_brief_does_not_fail_it(self) -> None:
        """The reason this function is separate at all.

        ``check`` refuses WATCH, correctly, because allocation is for HEALTHY
        channels only (SPEC 49). Publication accepts WATCH - a channel worth
        watching is not one withdrawn from service - so the publisher needs the
        brief's answer without the allocation rule bundled into it.
        """
        rules = RulesSpec(audience=AudienceRequirements(min_followers=1_000))
        account = AccountKPI(
            account_id=uuid.uuid4(),
            platform="tiktok",
            health=AccountHealth.WATCH,
            followers=5_000,
        )

        assert fails_brief(rules, account) is None
        assert check(rules, [account]).eligible == ()

    def test_a_requirement_the_channel_misses_is_named(self) -> None:
        rules = RulesSpec(audience=AudienceRequirements(niches=("cooking",)))
        account = AccountKPI(
            account_id=uuid.uuid4(),
            platform="tiktok",
            health=AccountHealth.HEALTHY,
            niches=("fitness",),
        )

        rejection = fails_brief(rules, account)

        assert rejection is not None
        assert rejection.code == "niche_not_allowed"
        assert "cooking" in rejection.detail

    def test_an_unestablished_metric_fails_rather_than_passes(self) -> None:
        """The engine's own rule, and it has to hold on this path too.

        A stated requirement is not cleared by guessing a number that would
        clear it. Letting it through here would be the same fabrication, made at
        the moment it costs a real post.
        """
        rules = RulesSpec(audience=AudienceRequirements(min_followers=1_000))
        account = AccountKPI(
            account_id=uuid.uuid4(), platform="tiktok", health=AccountHealth.HEALTHY
        )

        rejection = fails_brief(rules, account)

        assert rejection is not None
        assert "followers" in rejection.code

    def test_a_brief_that_asks_for_nothing_refuses_nothing(self) -> None:
        """An unstated requirement is no constraint - never a filter nobody wrote."""
        account = AccountKPI(
            account_id=uuid.uuid4(), platform="tiktok", health=AccountHealth.HEALTHY
        )

        assert fails_brief(RulesSpec(), account) is None
