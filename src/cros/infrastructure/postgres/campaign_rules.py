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

from cros.core.domain.enums import ContentType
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

    def record_cleared_types(
        self,
        session: Session,
        *,
        campaign_id: uuid.UUID,
        cleared: tuple[ContentType, ...],
    ) -> CampaignRules | None:
        """Store what the LegalGate cleared against the current spec.

        Written on every verdict, not only APPROVE: "the gate ran and cleared
        nothing" is a conclusion worth holding, and it is the one that stops a
        later stage pricing a type the rights forbid. Returns ``None`` when no
        spec is current, which is the caller's cue that there was nothing to
        review in the first place.
        """
        row = self.current(session, campaign_id)
        if row is None:
            return None
        row.cleared_content_types = [t.value for t in cleared]
        return row

    @staticmethod
    def cleared_types_of(row: CampaignRules) -> tuple[ContentType, ...] | None:
        """The cleared set, or ``None`` if the gate has not run on this spec.

        The distinction is the point: ``None`` means "unknown, fall back to the
        brief", and an empty tuple means "nothing is cleared". Collapsing them
        would turn a refusal into an absence of one.

        A stored value that is no longer a ``ContentType`` fails loudly here for
        the same reason ``spec_of`` validates on the way out - a row written by
        an older schema should not quietly narrow or widen a legal conclusion.
        """
        stored = row.cleared_content_types
        if stored is None:
            return None
        return tuple(ContentType(value) for value in stored)

    @staticmethod
    def spec_of(row: CampaignRules) -> RulesSpec:
        """Rehydrate the stored spec.

        Validated on the way out rather than trusted: a row written by an older
        schema version should fail loudly here, not produce a spec with quietly
        missing constraints.
        """
        return RulesSpec.model_validate(row.rules_spec)


campaign_rules_store = CampaignRulesStore()
