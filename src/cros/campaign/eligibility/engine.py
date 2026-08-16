"""Eligibility: account KPIs against the brief's requirements (SPEC 17).

There is an asymmetry here that looks like an inconsistency until it is said
out loud, so it is said out loud:

* An unstated **permission** is a refusal. "The brief does not say we may
  republish" means we do not republish. That rule lives in
  ``RulesSpec.permits_content_type``.
* An unstated **requirement** is no constraint. "The brief does not state a
  minimum follower count" means there is no follower filter - not that every
  account fails one.

Both follow from the same principle: never invent what the brief did not say. A
permission that was not granted was not granted; a filter that was not imposed
was not imposed. Reading either the other way would be inventing text.

The third case is separate and stricter: a requirement *is* stated and the
account's value for it is unknown. That account does not pass. We do not guess
a follower count in order to clear a threshold.
"""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal

from cros.campaign.eligibility.models import (
    AccountKPI,
    AccountRejection,
    EligibilityResult,
)
from cros.core.domain.enums import Verdict
from cros.core.domain.rules_spec import RulesSpec
from cros.core.logging import get_logger

logger = get_logger(__name__)


def check(rules: RulesSpec, accounts: Sequence[AccountKPI]) -> EligibilityResult:
    """Return which accounts may run this campaign, and why the rest may not."""
    if not accounts:
        # Not NOT_ELIGIBLE: nothing was tested. Reporting "no account
        # qualifies" when no account was examined would be a false negative
        # that looks like a decision.
        return EligibilityResult(
            verdict=Verdict.REVIEW_REQUIRED,
            reason="No accounts were supplied, so eligibility could not be established.",
        )

    eligible: list[AccountKPI] = []
    rejections: list[AccountRejection] = []

    for account in accounts:
        failure = _first_failure(rules, account)
        if failure is None:
            eligible.append(account)
        else:
            code, detail = failure
            rejections.append(
                AccountRejection(
                    account_id=account.account_id,
                    label=account.label(),
                    code=code,
                    detail=detail,
                )
            )

    if eligible:
        verdict, reason = (
            Verdict.APPROVE,
            f"{len(eligible)} of {len(accounts)} account(s) meet the brief's requirements.",
        )
    else:
        verdict, reason = (
            Verdict.REJECT,
            f"None of the {len(accounts)} account(s) meet the brief's requirements.",
        )

    logger.info(
        "eligibility.checked",
        verdict=verdict.value,
        eligible=len(eligible),
        rejected=len(rejections),
    )
    return EligibilityResult(
        verdict=verdict,
        reason=reason,
        eligible=tuple(eligible),
        rejections=tuple(rejections),
    )


def _first_failure(rules: RulesSpec, account: AccountKPI) -> tuple[str, str] | None:
    """The first requirement this account fails, or ``None``.

    First rather than all: the rejection reason should name the thing to fix,
    and an account that fails on health is not usefully described by also
    listing every audience threshold it happens to miss.
    """
    if not account.health.allows_allocation:
        return (
            "account_health",
            f"Health is {account.health.value}; only HEALTHY accounts may be allocated.",
        )

    allowed_platforms = rules.publication.allowed_platforms
    if allowed_platforms and account.platform not in allowed_platforms:
        return (
            "platform_not_allowed",
            f"The brief allows {', '.join(allowed_platforms)}; this account is on "
            f"{account.platform}.",
        )

    audience = rules.audience

    if audience.min_followers is not None:
        failure = _check_minimum(
            "followers", account.followers, audience.min_followers, "min_followers"
        )
        if failure:
            return failure

    if audience.max_followers is not None:
        if account.followers is None:
            return (
                "followers_unknown",
                "The brief caps followers and this account's count is not established.",
            )
        if account.followers > audience.max_followers:
            return (
                "max_followers",
                f"{account.followers} followers exceeds the cap of {audience.max_followers}.",
            )

    if audience.min_account_age_days is not None:
        failure = _check_minimum(
            "account_age_days",
            account.account_age_days,
            audience.min_account_age_days,
            "min_account_age_days",
        )
        if failure:
            return failure

    if audience.min_engagement_rate is not None:
        failure = _check_minimum_decimal(account.engagement_rate, audience.min_engagement_rate)
        if failure:
            return failure

    if audience.countries:
        if account.country is None:
            return (
                "country_unknown",
                f"The brief requires {', '.join(audience.countries)} and this account's "
                "country is not established.",
            )
        if account.country.upper() not in {c.upper() for c in audience.countries}:
            return (
                "country_not_allowed",
                f"Account country {account.country} is not in {', '.join(audience.countries)}.",
            )

    if audience.languages:
        if account.language is None:
            return (
                "language_unknown",
                f"The brief requires {', '.join(audience.languages)} and this account's "
                "language is not established.",
            )
        if account.language.lower() not in {lang.lower() for lang in audience.languages}:
            return (
                "language_not_allowed",
                f"Account language {account.language} is not in {', '.join(audience.languages)}.",
            )

    if audience.niches:
        if account.niche is None:
            return (
                "niche_unknown",
                f"The brief requires {', '.join(audience.niches)} and this account's "
                "niche is not established.",
            )
        if account.niche.lower() not in {n.lower() for n in audience.niches}:
            return (
                "niche_not_allowed",
                f"Account niche {account.niche} is not in {', '.join(audience.niches)}.",
            )

    return None


def _check_minimum(
    field: str, value: int | None, threshold: int, requirement: str
) -> tuple[str, str] | None:
    if value is None:
        return (
            f"{field}_unknown",
            f"The brief sets {requirement}={threshold} and this account's {field} "
            "is not established.",
        )
    if value < threshold:
        return (requirement, f"{field}={value} is below the required {threshold}.")
    return None


def _check_minimum_decimal(value: Decimal | None, threshold: Decimal) -> tuple[str, str] | None:
    if value is None:
        return (
            "engagement_rate_unknown",
            f"The brief sets min_engagement_rate={threshold} and this account's "
            "engagement rate is not established.",
        )
    if value < threshold:
        return (
            "min_engagement_rate",
            f"engagement_rate={value} is below the required {threshold}.",
        )
    return None
