"""Storing written consent, and the crawl plans that run under it.

Two tables, one store, and the split between them is the point: see
``cros.campaign.discovery.consent`` for why a grant is correspondence and
``listing_source.py`` for why a plan is not.

**Reading is what this is for.** Every automated request in the discovery path
asks "may we" first, and the answer has to come from the same place every time -
so the source is constructed from these rows at the start of a sweep and holds
them for its duration. It does not re-read per URL: a grant revoked halfway
through a sweep stops the *next* sweep, which is the honest granularity for a
record a human edits by hand.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from cros.campaign.discovery.consent import FetchGrant
from cros.campaign.discovery.listing_source import CrawlPlan
from cros.core.errors import CrosError
from cros.infrastructure.postgres.models import CrawlPlanRow, FetchGrantRow


class ConsentStore:
    """Grants and plans, read as the values the discovery code decides with."""

    # --- Grants -------------------------------------------------------------

    def record_grant(
        self,
        session: Session,
        *,
        domain: str,
        granted_by: str,
        granted_on: date,
        evidence: str,
        scope_prefixes: tuple[str, ...],
        requests_per_minute: int,
        user_agent: str,
        expires_on: date | None = None,
        overrides_robots: bool = False,
        notes: dict[str, str] | None = None,
    ) -> FetchGrantRow:
        """Write down what a platform agreed to. Does not commit.

        Validated as a :class:`FetchGrant` *before* anything is written, so a
        grant with no evidence or an impossible rate is refused at the point
        somebody records it rather than discovered by a sweep that quietly
        fetched nothing.

        Re-recording a domain replaces the terms and clears any revocation,
        because that is what "they wrote back with new terms" means. What it
        does not do is invent a history: the previous terms are gone from this
        row, and the correspondence they were transcribed from is the record.
        """
        grant = FetchGrant(
            domain=domain.strip().lower(),
            granted_by=granted_by,
            granted_on=granted_on,
            evidence=evidence,
            scope_prefixes=scope_prefixes,
            requests_per_minute=requests_per_minute,
            user_agent=user_agent,
            expires_on=expires_on,
            overrides_robots=overrides_robots,
            notes=notes or {},
        )

        row = session.execute(
            select(FetchGrantRow).where(FetchGrantRow.domain == grant.domain)
        ).scalar_one_or_none()
        if row is None:
            row = FetchGrantRow(domain=grant.domain)
            session.add(row)

        row.granted_by = grant.granted_by
        row.granted_on = grant.granted_on
        row.evidence = grant.evidence
        row.scope_prefixes = list(grant.scope_prefixes)
        row.requests_per_minute = grant.requests_per_minute
        row.user_agent = grant.user_agent
        row.expires_on = grant.expires_on
        row.overrides_robots = grant.overrides_robots
        row.notes = dict(grant.notes)
        row.revoked_at = None
        row.revoked_reason = None
        session.flush()
        return row

    def revoke_grant(
        self, session: Session, *, domain: str, at: datetime, reason: str
    ) -> FetchGrantRow:
        """Withdraw consent, with the reason. Does not commit.

        The row stays. A deleted grant would leave campaigns on file whose
        provenance points at a permission nobody can find, which is exactly the
        question this table exists to answer.
        """
        if not reason.strip():
            raise CrosError(
                "a revocation must say why",
                domain=domain,
                remediation=(
                    "consent being withdrawn and consent being cleaned up are different "
                    "events, and only the reason tells them apart later"
                ),
            )
        row = session.execute(
            select(FetchGrantRow).where(FetchGrantRow.domain == domain.strip().lower())
        ).scalar_one_or_none()
        if row is None:
            raise CrosError("no consent is recorded for this domain", domain=domain)
        row.revoked_at = at
        row.revoked_reason = reason.strip()
        session.flush()
        return row

    def grants(self, session: Session) -> tuple[FetchGrant, ...]:
        """Every recorded grant, revoked ones included.

        Revoked grants are returned rather than filtered out, because the code
        that decides refuses them *with the reason* - and "consent for this host
        was withdrawn on the 3rd" is a far better answer for an operator than
        "nobody has ever recorded consent for this host".
        """
        rows = session.execute(select(FetchGrantRow).order_by(FetchGrantRow.domain)).scalars().all()
        return tuple(_grant_of(row) for row in rows)

    # --- Plans --------------------------------------------------------------

    def record_plan(
        self,
        session: Session,
        *,
        domain: str,
        listing_url: str,
        campaign_path_pattern: str,
        max_campaigns: int = 25,
    ) -> CrawlPlanRow:
        """Add or replace one listing to sweep. Does not commit.

        Validated as a :class:`CrawlPlan` first, which is where a pattern that
        is not a regular expression is caught - at the keyboard of whoever typed
        it, rather than in a worker at three in the morning.
        """
        plan = CrawlPlan(
            listing_url=listing_url,
            campaign_path_pattern=campaign_path_pattern,
            max_campaigns=max_campaigns,
        )
        row = session.execute(
            select(CrawlPlanRow).where(CrawlPlanRow.listing_url == plan.listing_url)
        ).scalar_one_or_none()
        if row is None:
            row = CrawlPlanRow(id=uuid.uuid4(), listing_url=plan.listing_url)
            session.add(row)

        row.domain = domain.strip().lower()
        row.campaign_path_pattern = plan.campaign_path_pattern
        row.max_campaigns = plan.max_campaigns
        row.active = True
        session.flush()
        return row

    def deactivate_plan(self, session: Session, *, listing_url: str) -> CrawlPlanRow:
        """Stop sweeping one listing without forgetting it existed."""
        row = session.execute(
            select(CrawlPlanRow).where(CrawlPlanRow.listing_url == listing_url)
        ).scalar_one_or_none()
        if row is None:
            raise CrosError("no crawl plan for this listing", listing_url=listing_url)
        row.active = False
        session.flush()
        return row

    def plans(self, session: Session, *, active_only: bool = True) -> tuple[CrawlPlan, ...]:
        statement = select(CrawlPlanRow).order_by(CrawlPlanRow.domain, CrawlPlanRow.listing_url)
        if active_only:
            statement = statement.where(CrawlPlanRow.active.is_(True))
        rows = session.execute(statement).scalars().all()
        return tuple(
            CrawlPlan(
                listing_url=row.listing_url,
                campaign_path_pattern=row.campaign_path_pattern,
                max_campaigns=row.max_campaigns,
            )
            for row in rows
        )

    def plan_rows(self, session: Session) -> tuple[CrawlPlanRow, ...]:
        """The rows themselves, for a card that shows which are switched off."""
        return tuple(
            session.execute(
                select(CrawlPlanRow).order_by(CrawlPlanRow.domain, CrawlPlanRow.listing_url)
            )
            .scalars()
            .all()
        )


def _grant_of(row: FetchGrantRow) -> FetchGrant:
    return FetchGrant(
        domain=row.domain,
        granted_by=row.granted_by,
        granted_on=row.granted_on,
        evidence=row.evidence,
        scope_prefixes=tuple(row.scope_prefixes or ()),
        requests_per_minute=row.requests_per_minute,
        user_agent=row.user_agent,
        expires_on=row.expires_on,
        revoked_at=row.revoked_at,
        revoked_reason=row.revoked_reason,
        overrides_robots=row.overrides_robots,
        notes={str(key): str(value) for key, value in (row.notes or {}).items()},
    )


consent_store = ConsentStore()
