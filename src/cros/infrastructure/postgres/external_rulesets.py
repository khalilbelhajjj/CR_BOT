"""Storage for how far we have got with each ruleset a campaign invokes.

The companion to ``cros.campaign.external_rules.detector``, and the split
between them is the whole design: the detector is authoritative about *which*
rulesets exist and re-derives that from the brief on every read; this table is
authoritative about *how far each one has got*, which is work somebody paid for
and cannot be re-derived from anything. ``cros.campaign.external_rules.merge``
is the one place the two halves meet.

**Nothing in this module commits.** The caller's ``session_scope`` owns the
transaction, so a fetch, the row it advanced and the audit event that records it
either all land or none do.

**Two rules, and they are why this is a module rather than two queries at the
call site.** Both are the detector's own rule - *absence is never permission* -
carried into storage:

1. :meth:`ExternalRulesetStore.sync` never regresses a state. The detector only
   ever produces ``REFERENCED`` or ``UNSUPPORTED``; writing either over a
   ``PARSED`` row would un-read a document whose contents are already
   load-bearing in a score.
2. :meth:`ExternalRulesetStore.sync` never deletes. A re-fetch rewrites
   ``raw_brief``, and a brief that no longer names its Google Doc has not
   stopped being governed by it - dropping the row would take RULE COVERAGE
   from 0 to 100 on the strength of a scrape.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Iterable, Sequence
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from cros.core.domain.rules_spec import RulesSpec
from cros.core.scoring.models import COVERING_STATES, ExternalRuleset, RulesetKind, RulesetState
from cros.infrastructure.postgres.models import CampaignExternalRuleset

#: States the detector itself is capable of producing. Anything else on a stored
#: row was acquired by a fetch, and :meth:`ExternalRulesetStore.sync` leaves it
#: alone. Written as the detector's own output rather than as "not
#: ``COVERING_STATES``" because ``UNREACHABLE`` is also not covering and is also
#: not something a detector can conclude.
DETECTABLE_STATES: frozenset[RulesetState] = frozenset(
    {RulesetState.REFERENCED, RulesetState.UNSUPPORTED}
)


class ExternalRulesetStore:
    """Reader and writer over ``campaign_external_rulesets``."""

    def for_campaign(self, session: Session, campaign_id: uuid.UUID) -> dict[str, ExternalRuleset]:
        """The acquired state of every ruleset on file, keyed on ``source_id``."""
        rows = session.execute(
            select(CampaignExternalRuleset).where(
                CampaignExternalRuleset.campaign_id == campaign_id
            )
        ).scalars()
        return {row.source_id: self.ruleset_of(row) for row in rows}

    def overlay(
        self, session: Session, campaign_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, dict[str, ExternalRuleset]]:
        """The same thing for a page of campaigns, in one query.

        One query rather than one per card, for the reason ``BoardStore.row``
        fetches the spec once: a lookup per row is sixty round trips to draw one
        screen. A campaign with nothing on file is **absent from the result**
        rather than mapped to an empty dict - the caller merges against ``{}``
        either way, and an absent key cannot be mistaken for a campaign whose
        rulesets have all been read.
        """
        if not campaign_ids:
            return {}
        out: dict[uuid.UUID, dict[str, ExternalRuleset]] = {}
        rows = session.execute(
            select(CampaignExternalRuleset).where(
                CampaignExternalRuleset.campaign_id.in_(tuple(campaign_ids))
            )
        ).scalars()
        for row in rows:
            out.setdefault(row.campaign_id, {})[row.source_id] = self.ruleset_of(row)
        return out

    def unread(self, session: Session, *, limit: int = 100) -> tuple[CampaignExternalRuleset, ...]:
        """The reader's work queue: mandatory rulesets a fetch could still help.

        ``UNSUPPORTED`` is excluded because there is no document behind a Discord
        invitation - a person goes and looks, and listing it here would make the
        queue read as though a retry were pending. Oldest first: the document
        that has been ``REFERENCED`` longest is the one blocking the longest.
        """
        rows = session.execute(
            select(CampaignExternalRuleset)
            .where(
                CampaignExternalRuleset.mandatory.is_(True),
                CampaignExternalRuleset.state.in_(
                    (RulesetState.REFERENCED.value, RulesetState.FETCHED.value)
                ),
            )
            .order_by(CampaignExternalRuleset.state_changed_at.asc())
            .limit(limit)
        ).scalars()
        return tuple(rows)

    def sync(
        self,
        session: Session,
        *,
        campaign_id: uuid.UUID,
        detected: Iterable[ExternalRuleset],
        now: datetime,
    ) -> tuple[int, int]:
        """Write what the detector found. Returns ``(inserted, refreshed)``.

        Everything the detector owns - label, kind, mandatoriness, link, and the
        rule that produced the row - is overwritten, because a re-fetched brief
        is a better description than a stored one. ``state`` is overwritten
        **only when the stored state is one the detector could have produced**:
        that is rule 1 above, and it is a membership test against
        :data:`DETECTABLE_STATES` rather than ``if not PARSED``, so a sixth state
        cannot inherit the wrong half of the rule by default.

        The one case needing judgement lives here rather than in ``merge``: a
        document whose **kind** changed to ``CHAT`` under a state that was never
        acquired. Its state becomes ``UNSUPPORTED``, because "there is no
        document behind this" is a fact about the kind, and leaving it
        ``REFERENCED`` would park it in :meth:`unread` for ever.

        Nothing is deleted - rule 2. A row the detector no longer finds simply
        stops having its ``last_seen_at`` moved, and that gap is the evidence a
        person reads.
        """
        existing = {
            row.source_id: row
            for row in session.execute(
                select(CampaignExternalRuleset).where(
                    CampaignExternalRuleset.campaign_id == campaign_id
                )
            ).scalars()
        }
        inserted = refreshed = 0

        for ruleset in detected:
            row = existing.get(ruleset.source_id)
            if row is None:
                session.add(
                    CampaignExternalRuleset(
                        campaign_id=campaign_id,
                        source_id=ruleset.source_id,
                        label=ruleset.label,
                        kind=ruleset.kind.value,
                        state=ruleset.state.value,
                        mandatory=ruleset.mandatory,
                        detected_by=ruleset.detected_by,
                        url=ruleset.url,
                        host=ruleset.host,
                        first_seen_at=now,
                        last_seen_at=now,
                        state_changed_at=now,
                    )
                )
                inserted += 1
                continue

            row.label = ruleset.label
            row.kind = ruleset.kind.value
            row.mandatory = ruleset.mandatory
            row.detected_by = ruleset.detected_by
            row.url = ruleset.url
            row.host = ruleset.host
            row.last_seen_at = now

            if RulesetState(row.state) in DETECTABLE_STATES:
                wanted = (
                    RulesetState.UNSUPPORTED if ruleset.kind is RulesetKind.CHAT else ruleset.state
                )
                if row.state != wanted.value:
                    row.state = wanted.value
                    row.state_changed_at = now
            refreshed += 1

        return inserted, refreshed

    def record_state(
        self,
        session: Session,
        *,
        campaign_id: uuid.UUID,
        source_id: str,
        state: RulesetState,
        now: datetime,
        spec_delta: RulesSpec | None = None,
        error: str | None = None,
    ) -> CampaignExternalRuleset | None:
        """What a fetch learned. ``None`` when there is no such row to advance.

        The only way a ruleset reaches a state the detector cannot produce, and
        therefore the only way RULE COVERAGE ever becomes 100 for a campaign that
        references a document.

        ``spec_delta`` is written only for a state that covers, and that
        asymmetry is deliberate: a ``PARSED`` row with no constraints means *we
        read it and it imposed nothing*, which is a real and useful finding, so an
        empty ``RulesSpec`` is stored as a payload rather than as ``NULL``.
        ``NULL`` is reserved for "nobody has read it", and the two must stay
        distinguishable - the same rule every nullable number on
        ``campaign_scores`` follows.
        """
        row = session.execute(
            select(CampaignExternalRuleset).where(
                CampaignExternalRuleset.campaign_id == campaign_id,
                CampaignExternalRuleset.source_id == source_id,
            )
        ).scalar_one_or_none()
        if row is None:
            return None

        if row.state != state.value:
            row.state = state.value
            row.state_changed_at = now
        row.last_error = error
        if state in COVERING_STATES:
            row.spec_delta = None if spec_delta is None else spec_delta.model_dump(mode="json")
        return row

    def record_fetch(
        self,
        session: Session,
        *,
        campaign_id: uuid.UUID,
        source_id: str,
        text: str,
        now: datetime,
    ) -> CampaignExternalRuleset | None:
        """Store the document as text and move the row to ``FETCHED``.

        ``None`` when there is no such row - a fetcher that created its own would
        be a second writer of a table whose point is one answer per document.

        **``FETCHED`` is not covering and this method must never make it so.**
        Having the bytes is not having read them: ``COVERING_STATES`` is
        ``{PARSED}``, so RULE COVERAGE does not move here and the campaign stays
        blocked until something turns this text into constraints. Writing an
        empty ``spec_delta`` alongside would be the shortcut that quietly
        approves 194 campaigns on documents nobody has read.

        The state is set even when the text is identical to what is already
        stored: a re-fetch confirms the document still says what it said, and
        ``fetch_sha256`` is what shows the content did not move.
        """
        row = session.execute(
            select(CampaignExternalRuleset).where(
                CampaignExternalRuleset.campaign_id == campaign_id,
                CampaignExternalRuleset.source_id == source_id,
            )
        ).scalar_one_or_none()
        if row is None:
            return None

        if row.state != RulesetState.FETCHED.value:
            row.state = RulesetState.FETCHED.value
            row.state_changed_at = now
        row.fetched_text = text
        row.fetched_at = now
        row.fetch_sha256 = hashlib.sha256(text.encode("utf-8")).hexdigest()
        row.last_error = None
        return row

    @staticmethod
    def ruleset_of(row: CampaignExternalRuleset) -> ExternalRuleset:
        """Rehydrate one row as the domain's own value.

        ``spec_delta`` is validated on the way out rather than trusted, exactly as
        ``CampaignRulesStore.spec_of`` validates a stored spec: a payload written
        by an older schema should fail loudly here and not produce a ruleset with
        quietly missing constraints.
        """
        return ExternalRuleset(
            source_id=row.source_id,
            label=row.label,
            kind=RulesetKind(row.kind),
            state=RulesetState(row.state),
            mandatory=row.mandatory,
            detected_by=row.detected_by,
            url=row.url,
            host=row.host,
            spec_delta=(
                None if row.spec_delta is None else RulesSpec.model_validate(row.spec_delta)
            ),
        )


external_ruleset_store = ExternalRulesetStore()

__all__ = [
    "DETECTABLE_STATES",
    "ExternalRulesetStore",
    "external_ruleset_store",
]
