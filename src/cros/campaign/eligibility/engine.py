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

**Rejecting is not the same as concluding.** When nothing qualifies, the engine
asks :mod:`cros.campaign.eligibility.remedy` what would change the answer, and
a campaign whose remedy is a bounded job an operator can finish - make one
channel, refresh one number - comes back ``REVIEW_REQUIRED`` rather than
``REJECT``. ``REJECT`` is wired to the terminal ``NOT_ELIGIBLE``, and terminal
states belong to conclusions no operator action reverses. "You do not own the
right channel *yet*" is a statement about this week's inventory, not about the
brief, and burning a campaign for it loses work that one account would recover.

This is the M2 rule about ceilings, applied one gate later: a number CROS can
move parks the campaign for a human, and only arithmetic on the brief itself
reaches a terminal state.
"""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal

from cros.campaign.eligibility.models import (
    AccountKPI,
    AccountRejection,
    EligibilityResult,
)
from cros.campaign.eligibility.remedy import RemedyAssessment, assess
from cros.core.domain.enums import Verdict
from cros.core.domain.platforms import permits_platform
from cros.core.domain.rules_spec import RulesSpec
from cros.core.logging import get_logger

logger = get_logger(__name__)


def check(rules: RulesSpec, accounts: Sequence[AccountKPI]) -> EligibilityResult:
    """Return which accounts may run this campaign, and why the rest may not."""
    if not accounts:
        # Not NOT_ELIGIBLE: nothing was tested. Reporting "no account
        # qualifies" when no account was examined would be a false negative
        # that looks like a decision.
        #
        # The remedy is still computed, and this is the case it was written
        # for. An operator running CROS for the first time has no accounts at
        # all, and "eligibility could not be established" is a true sentence
        # that leaves them nowhere. What the brief needs is knowable from the
        # brief, with or without an inventory to compare it against.
        empty = assess(rules)
        return EligibilityResult(
            verdict=Verdict.REVIEW_REQUIRED,
            reason=(
                "No accounts were supplied, so eligibility could not be established. "
                f"{empty.explain()}"
            ),
            remedy=empty,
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

    # Debug, not info: this is a pure function the board calls once per card
    # to price it - 60 lines per page view - and the pipeline step that acts on
    # the answer records it in the audit log as ELIGIBILITY_CHECKED anyway.
    if eligible:
        logger.debug(
            "eligibility.checked",
            verdict=Verdict.APPROVE.value,
            eligible=len(eligible),
            rejected=len(rejections),
        )
        return EligibilityResult(
            verdict=Verdict.APPROVE,
            reason=(
                f"{len(eligible)} of {len(accounts)} account(s) meet the brief's requirements."
            ),
            eligible=tuple(eligible),
            rejections=tuple(rejections),
        )

    remedy: RemedyAssessment = assess(rules, rejections)
    # An actionable remedy is the difference between parking and closing. See
    # the module docstring: NOT_ELIGIBLE is terminal, and a campaign that one
    # new account would qualify for has not reached a conclusion yet.
    verdict = Verdict.REVIEW_REQUIRED if remedy.is_actionable else Verdict.REJECT
    reason = (
        f"None of the {len(accounts)} account(s) meet the brief's requirements. {remedy.explain()}"
    )

    logger.debug(
        "eligibility.checked",
        verdict=verdict.value,
        eligible=0,
        rejected=len(rejections),
        remedy=remedy.remedy.value,
    )
    return EligibilityResult(
        verdict=verdict,
        reason=reason,
        eligible=(),
        rejections=tuple(rejections),
        remedy=remedy,
    )


def fails_brief(rules: RulesSpec, account: AccountKPI) -> AccountRejection | None:
    """Which of the **brief's own** requirements this account fails, if any.

    The health rule is deliberately not asked here, and the split is the whole
    reason this is public. Health is a judgement CROS makes about a channel and
    it has two different thresholds for two different questions: ``HEALTHY``
    alone may be *allocated* (SPEC 49), while ``HEALTHY`` or ``WATCH`` may be
    *published as* - a channel worth watching is not a channel withdrawn from
    service. A publication path that asked :func:`check` would therefore refuse
    every ``WATCH`` channel as a side effect of asking about the brief.

    So this is the half that is arithmetic on the brief, and it is the half the
    publisher enforces. It is the M2 rule one gate further on: **a policy number
    can be moved, a brief cannot.** Whether a channel is fit to publish is a
    call about the channel and belongs to whoever makes that call; whether it
    meets the audience the advertiser wrote down is not negotiable by anybody.

    An unknown metric fails, exactly as it does inside :func:`check`. The
    engine's own docstring says why: a stated requirement whose value nobody has
    established is not cleared by guessing a number that would clear it.
    """
    failure = _brief_failure(rules, account)
    if failure is None:
        return None
    code, detail = failure
    return AccountRejection(
        account_id=account.account_id, label=account.label(), code=code, detail=detail
    )


def _first_failure(rules: RulesSpec, account: AccountKPI) -> tuple[str, str] | None:
    """The first requirement this account fails, or ``None``.

    First rather than all: the rejection reason should name the thing to fix,
    and an account that fails on health is not usefully described by also
    listing every audience threshold it happens to miss.

    Health first, then the brief. The order is the reason the two are separable:
    an unhealthy account is refused before any of the brief's numbers are read,
    so the brief half stands alone and :func:`fails_brief` is exactly it.
    """
    if not account.health.allows_allocation:
        return (
            "account_health",
            f"Health is {account.health.value}; only HEALTHY accounts may be allocated.",
        )
    return _brief_failure(rules, account)


def _brief_failure(rules: RulesSpec, account: AccountKPI) -> tuple[str, str] | None:
    """Everything the brief itself asks of a channel, in the order it is read."""
    allowed_platforms = rules.publication.allowed_platforms
    # Compared through the platform vocabulary rather than literally: a brief
    # that says "YouTube Shorts" is a brief that pays a YouTube channel, and
    # comparing the strings ruled every one of them ineligible - terminally.
    if allowed_platforms and not permits_platform(allowed_platforms, account.platform):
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
        if account.niches is None:
            return (
                "niche_unknown",
                f"The brief requires {', '.join(audience.niches)} and this account's "
                "niches are not established.",
            )
        # Any, not all. A channel that posts gaming *and* finance qualifies for
        # a brief asking for finance: the brief cares that the audience is
        # there, not that nothing else is.
        wanted = {n.lower() for n in audience.niches}
        if not any(niche.lower() in wanted for niche in account.niches):
            declared = ", ".join(account.niches) or "none"
            return (
                "niche_not_allowed",
                f"Account niches ({declared}) include none of {', '.join(audience.niches)}.",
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
