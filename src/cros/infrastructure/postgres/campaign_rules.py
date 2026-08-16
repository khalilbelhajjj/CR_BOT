"""Storage and cache for parsed ``RulesSpec`` snapshots (SPEC 16.2).

Specs are versioned, never updated in place. A decision taken last month has to
stay explainable against the spec it was actually taken on, and a row that
changes under you is not evidence of anything.

``is_current`` marks the one the pipeline should use now. Exactly one row per
campaign carries it; ``save`` clears the flag on the others in the same
transaction, so there is no instant at which two specs both claim to be
current.

The cache lookup is on ``(campaign_id, parser_version, content_hash)`` - the
unique constraint that already exists on the table. This is what stops a
campaign rediscovered thirty times from being parsed, and billed, thirty times
(V7 corrections #4 and #8).
"""

from __future__ import annotations

import uuid

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from cros.core.domain.rules_spec import RulesSpec
from cros.core.ports.brief_parser import ParseResult
from cros.infrastructure.postgres.models import CampaignRules


class CampaignRulesStore:
    def find(
        self,
        session: Session,
        *,
        campaign_id: uuid.UUID,
        parser_version: str,
        content_hash: str,
    ) -> CampaignRules | None:
        """An existing parse of this exact brief by this exact parser."""
        return session.execute(
            select(CampaignRules).where(
                CampaignRules.campaign_id == campaign_id,
                CampaignRules.parser_version == parser_version,
                CampaignRules.content_hash == content_hash,
            )
        ).scalar_one_or_none()

    def current(self, session: Session, campaign_id: uuid.UUID) -> CampaignRules | None:
        return session.execute(
            select(CampaignRules).where(
                CampaignRules.campaign_id == campaign_id,
                CampaignRules.is_current.is_(True),
            )
        ).scalar_one_or_none()

    def save(
        self,
        session: Session,
        *,
        campaign_id: uuid.UUID,
        result: ParseResult,
    ) -> CampaignRules:
        """Store a new spec and make it the current one."""
        session.execute(
            update(CampaignRules)
            .where(
                CampaignRules.campaign_id == campaign_id,
                CampaignRules.is_current.is_(True),
            )
            .values(is_current=False)
        )

        rules = result.rules
        row = CampaignRules(
            campaign_id=campaign_id,
            rules_spec=rules.model_dump(mode="json"),
            parser_version=result.parser_version,
            model_id=result.model_id,
            content_hash=result.content_hash,
            rights_grant=(
                rules.rights_grant.model_dump(mode="json") if rules.rights_grant else None
            ),
            is_current=True,
        )
        session.add(row)
        return row

    @staticmethod
    def spec_of(row: CampaignRules) -> RulesSpec:
        """Rehydrate the stored spec.

        Validated on the way out rather than trusted: a row written by an older
        schema version should fail loudly here, not produce a spec with quietly
        missing constraints.
        """
        return RulesSpec.model_validate(row.rules_spec)


campaign_rules_store = CampaignRulesStore()
