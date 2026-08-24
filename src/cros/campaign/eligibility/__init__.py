"""Eligibility: which accounts may run a campaign, and why not (SPEC 17)."""

from cros.campaign.eligibility.engine import check, fails_brief
from cros.campaign.eligibility.models import (
    AccountKPI,
    AccountRejection,
    EligibilityResult,
)
from cros.campaign.eligibility.remedy import ChannelSpec, RemedyAssessment, assess

__all__ = [
    "AccountKPI",
    "AccountRejection",
    "ChannelSpec",
    "EligibilityResult",
    "RemedyAssessment",
    "assess",
    "check",
    "fails_brief",
]
