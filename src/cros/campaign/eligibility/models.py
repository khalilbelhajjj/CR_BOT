"""Eligibility inputs and results (SPEC 17).

``AccountKPI`` is a pure projection of the ``accounts`` table. The engine takes
these rather than ORM rows so it stays testable without a database and cannot
accidentally lazy-load a relationship in the middle of a decision.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from uuid import UUID

from cros.core.domain.enums import AccountHealth, Remedy, Verdict

if TYPE_CHECKING:  # pragma: no cover - import cycle: remedy.py reads these models
    from cros.campaign.eligibility.remedy import RemedyAssessment


@dataclass(frozen=True, slots=True)
class AccountKPI:
    """What is known about one publishing account.

    Every metric is optional because every one of them can genuinely be
    unknown. ``None`` means "not established", never zero - an account whose
    follower count failed to refresh has not lost its followers.
    """

    account_id: UUID
    platform: str
    health: AccountHealth = AccountHealth.UNKNOWN
    followers: int | None = None
    #: Every niche the channel posts in, or ``None`` when nobody has
    #: established what it posts. A brief matches on *any* of them: a
    #: clipper's page is routinely gaming and crypto and finance, and a
    #: brief asking for finance does not mind the rest.
    niches: tuple[str, ...] | None = None
    country: str | None = None
    language: str | None = None
    account_age_days: int | None = None
    engagement_rate: Decimal | None = None
    max_posts_per_day: int | None = None
    handle: str | None = None

    def label(self) -> str:
        return f"{self.platform}:{self.handle or self.account_id}"


@dataclass(frozen=True, slots=True)
class AccountRejection:
    """Why one account did not qualify."""

    account_id: UUID
    label: str
    code: str
    detail: str

    def payload(self) -> dict[str, str]:
        return {
            "account_id": str(self.account_id),
            "account": self.label,
            "code": self.code,
            "detail": self.detail,
        }


@dataclass(frozen=True, slots=True)
class EligibilityResult:
    verdict: Verdict
    reason: str
    eligible: tuple[AccountKPI, ...] = ()
    rejections: tuple[AccountRejection, ...] = ()
    #: What the operator would have to change. ``None`` on the approving path,
    #: where there is nothing to fix. See
    #: :mod:`cros.campaign.eligibility.remedy`.
    remedy: RemedyAssessment | None = None

    @property
    def approved(self) -> bool:
        return self.verdict is Verdict.APPROVE

    @property
    def eligible_ids(self) -> tuple[UUID, ...]:
        return tuple(a.account_id for a in self.eligible)

    @property
    def remedy_code(self) -> Remedy | None:
        """The remedy as the single value stored on the campaign row.

        The full assessment goes to the audit event; this is the part the
        control plane reads back to decide which buttons a parked campaign
        gets, so it has to survive as one queryable column.
        """
        return None if self.remedy is None else self.remedy.remedy

    def payload(self) -> dict[str, Any]:
        """Shape written to the ``ELIGIBILITY_CHECKED`` audit event.

        The rejections are carried, not just the count. "0 eligible accounts"
        with no reasons is an outcome nobody can act on; with reasons it tells
        the operator whether to fix a data gap or drop the campaign.
        """
        return {
            "verdict": self.verdict.value,
            "eligible_count": len(self.eligible),
            "eligible": [str(a.account_id) for a in self.eligible],
            "rejections": [r.payload() for r in self.rejections],
            "remedy": None if self.remedy is None else self.remedy.payload(),
        }
