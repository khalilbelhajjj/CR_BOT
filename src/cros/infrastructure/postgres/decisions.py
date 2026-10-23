"""Assemble a :class:`~cros.core.scoring.models.ScoreCard` from the database.

``core.scoring.engine`` is pure and reads six projections; something has to go
and get them. That something used to be ``scripts/score_dryrun.py`` alone, which
was fine while the only consumer was a dry run - and stopped being fine the
moment the board started drawing the same three numbers, because two assemblies
of the same inputs is the defect this codebase has met before: two surfaces, two
queries, one of them quietly stale. **This is the one assembly.** The dry run and
the board both call it, so a card printed on a terminal and a card drawn on the
dashboard are the same card.

**Read-only.** Nothing here writes, transitions, dispatches, fetches or calls a
model. The one thing it needs from outside the pure layer is the economic
``CampaignScore``, and the caller passes that in - the board already has it
(stored or estimated) and recomputing it here would price every campaign twice.

**Batched by construction.** :class:`DecisionContext` is built once for a page
and holds the two things that are per-database rather than per-campaign: the
account inventory eligibility is checked against, and the ethical reviews. A
version of this that queried per row would be sixty account inventories to draw
one screen.
"""

from __future__ import annotations

import collections
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Final

from sqlalchemy import select
from sqlalchemy.orm import Session

from cros.campaign.eligibility import check as check_accounts
from cros.campaign.eligibility.models import AccountKPI, EligibilityResult
from cros.campaign.external_rules.detector import detect
from cros.campaign.external_rules.merge import merge
from cros.core.domain.enums import Verdict
from cros.core.domain.rules_spec import RulesSpec
from cros.core.economics.models import CampaignScore
from cros.core.risk import RISK_CLEARANCE_SCOPE, RISK_PREFIX
from cros.core.scoring.engine import ScoreInputs, score_campaign
from cros.core.scoring.models import (
    EffectiveRules,
    EligibilitySnapshot,
    EthicsSnapshot,
    ExternalRuleset,
    ScoreCard,
)
from cros.infrastructure.postgres.accounts import account_kpi
from cros.infrastructure.postgres.external_rulesets import external_ruleset_store
from cros.infrastructure.postgres.models import Account, Campaign, EthicalReview, GateClearance

#: Markers that say a brief is still the whole scraped page rather than its
#: content. ``readable_text`` shipped 2026-09-27; every brief captured before it
#: carries these, and that is what ``spec_from_clean_text`` reports to CONFIDENCE.
#: Two or more is the threshold, because a brief may legitimately contain one of
#: these phrases in its own text.
FURNITURE: Final[tuple[str, ...]] = (
    "Privacy Policy",
    "Terms of Service",
    "How to Become a Clipper",
    "Sign Up Free",
    "Cookie Policy",
    "All Blog Posts",
)

#: ``EthicalVerdict.AUTHORITATIVE`` as the stored ``categories`` blob spells it.
#: A row outside this set is a deferral the provider caused - *evidence of a bad
#: minute, not a verdict about a brief* - and reading it as a verdict is the bug
#: that made "Re-run gates" do nothing for a day.
AUTHORITATIVE: Final[tuple[str, ...]] = ("ok", "skipped_deterministic_reject")

#: The clearance a person files after reading a brief's unparsed clauses.
_CLAUSES_RELEASE: Final[str] = f"{RISK_PREFIX}unparsed_clauses"


def ethics_of(rows: list[EthicalReview]) -> EthicsSnapshot:
    """The most recent reusable verdict, or an empty snapshot.

    Mirrors ``EthicalReviewStore.latest``. The ``Verdict`` is **coerced, not
    passed through**: the column is a plain string, ``Verdict`` is a ``StrEnum``,
    and ``row.verdict is Verdict.REJECT`` is False for the string ``"REJECT"`` -
    identity, not equality. The first dry run reported 0 REJECT against three
    campaigns sitting in ``REJECTED_ETHICAL``, which is how this was found.
    """
    for row in sorted(rows, key=lambda r: r.reviewed_at, reverse=True):
        categories = row.categories or {}
        if categories.get("llm_status") not in AUTHORITATIVE:
            continue
        matched = categories.get("matched") or categories.get("categories") or []
        cleared = categories.get("cleared") or []
        return EthicsSnapshot(
            verdict=Verdict(row.verdict),
            authoritative=True,
            categories=tuple(str(c) for c in matched),
            cleared=tuple(str(c) for c in cleared),
        )
    return EthicsSnapshot()


def eligibility_of(result: EligibilityResult) -> EligibilitySnapshot:
    """Project the engine's result onto what the score reads.

    Counts rather than accounts, and the mapping lives out here because
    ``cros.core`` may not import ``cros.campaign`` - SPEC 23, enforced by
    ``tests/architecture/test_dependency_direction.py``, which is what caught the
    first draft of the scoring layer importing ``EligibilityResult``.
    """
    remedy = result.remedy
    return EligibilitySnapshot(
        verdict=result.verdict,
        reason=result.reason,
        eligible_accounts=len(result.eligible),
        rejected_accounts=len(result.rejections),
        remedy=None if remedy is None else remedy.remedy,
        remedy_actionable=remedy is None or remedy.is_actionable,
    )


@dataclass(frozen=True, slots=True)
class DecisionContext:
    """The per-database half of a score, fetched once for a whole page.

    Built by :func:`context_for`. Holding it explicitly rather than letting
    :func:`card_for` fetch what it needs is what keeps the cost visible: three
    queries for a screen, and the type says so.
    """

    now: datetime
    #: Every account as the pure projection every gate reads one through.
    accounts: tuple[AccountKPI, ...] = ()
    ethics: dict[uuid.UUID, list[EthicalReview]] = field(default_factory=dict)
    #: ``campaign_id -> source_id -> ExternalRuleset``, the acquired state only.
    #: A campaign absent from this mapping has nothing on file, which is the
    #: ordinary case and means every ruleset is still as the detector found it.
    rulesets: dict[uuid.UUID, dict[str, ExternalRuleset]] = field(default_factory=dict)
    #: ``(campaign_id, content_hash)`` for every brief whose unparsed clauses a
    #: person has read and released (``risk:unparsed_clauses``). Keyed on the
    #: hash because the release is about *that* text: an edited brief has
    #: clauses nobody has read yet.
    clauses_released: frozenset[tuple[uuid.UUID, str]] = frozenset()


def context_for(
    session: Session, campaign_ids: list[uuid.UUID], *, now: datetime
) -> DecisionContext:
    """Three queries: the account inventory, the ethical reviews, the overlay.

    The reviews are fetched for the named campaigns rather than wholesale. The
    dry run reads all 185 and can afford to; a board page is sixty and must not
    pull the whole review history to draw them.
    """
    accounts = tuple(
        account_kpi(row, now) for row in session.execute(select(Account)).scalars().all()
    )
    reviews: dict[uuid.UUID, list[EthicalReview]] = collections.defaultdict(list)
    if campaign_ids:
        rows = session.execute(
            select(EthicalReview).where(EthicalReview.campaign_id.in_(tuple(campaign_ids)))
        ).scalars()
        for row in rows:
            reviews[row.campaign_id].append(row)
    released: set[tuple[uuid.UUID, str]] = set()
    if campaign_ids:
        clearances = session.execute(
            select(GateClearance).where(
                GateClearance.campaign_id.in_(tuple(campaign_ids)),
                GateClearance.policy_version == RISK_CLEARANCE_SCOPE,
            )
        ).scalars()
        for clearance in clearances:
            if _CLAUSES_RELEASE in ((clearance.categories or {}).get("cleared") or ()):
                released.add((clearance.campaign_id, clearance.content_hash))
    return DecisionContext(
        now=now,
        accounts=accounts,
        ethics=dict(reviews),
        rulesets=external_ruleset_store.overlay(session, campaign_ids),
        clauses_released=frozenset(released),
    )


def card_for(
    campaign: Campaign,
    spec: RulesSpec,
    score: CampaignScore | None,
    context: DecisionContext,
) -> ScoreCard:
    """One campaign's SCORE, CONFIDENCE, COVERAGE, blockers and conditions.

    ``spec`` is required rather than optional: a campaign nobody has read has
    nothing to score, and returning a card full of anchors for it would put a
    number on the screen that means "we have not looked" while reading as a
    judgement. The caller skips those - the rate cell already says *nobody has
    read this brief yet* on the line above.

    The rulesets are the **merge** of what the detector finds in the brief right
    now with the acquired state on file, never one or the other: the detector
    alone would forget that a document has been read, and the table alone would
    report no corpus for a campaign nothing has synced yet. See
    ``external_rules.merge``.
    """
    brief = campaign.raw_brief or ""
    detected = detect(campaign_id=str(campaign.id), brief=brief, extra=campaign.extra or {})
    rulesets = merge(detected, context.rulesets.get(campaign.id, {}))
    return score_campaign(
        ScoreInputs(
            campaign_id=campaign.id,
            rules=EffectiveRules(spec=spec, rulesets=rulesets),
            score=score,
            eligibility=eligibility_of(check_accounts(spec, context.accounts)),
            ethics=ethics_of(context.ethics.get(campaign.id, [])),
            risk=None,
            # **A person's release counts here** (operator decision, 2026-10-23).
            # The risk gate already honoured ``risk:unparsed_clauses``; the card
            # did not, so a campaign whose clauses had been read and released
            # still printed SPEC_INCOMPLETE and could never be approvable. The
            # release is the record of a human having read them - which is the
            # one thing "approve never on unread rules" asks for.
            unparsed_clauses=(
                0
                if (campaign.id, campaign.content_hash) in context.clauses_released
                else len(spec.unparsed_clauses)
            ),
            spec_from_clean_text=sum(1 for marker in FURNITURE if marker in brief) < 2,
        )
    )


__all__ = [
    "AUTHORITATIVE",
    "FURNITURE",
    "DecisionContext",
    "card_for",
    "context_for",
    "eligibility_of",
    "ethics_of",
]
