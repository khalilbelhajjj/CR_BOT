"""Score every campaign on file and print the distribution. Writes nothing.

    python scripts/score_dryrun.py                 # distributions + 10 cards
    python scripts/score_dryrun.py --cards 25      # more cards
    python scripts/score_dryrun.py --id <uuid>     # one campaign, in full
    python scripts/score_dryrun.py --json out.json # every card, as JSON

**Read-only by construction.** It opens one session, reads campaigns, specs,
scores, ethical reviews and accounts, and calls pure functions. No transition,
no dispatch, no fetch, no model call. The economic score comes from
``estimate_score``, which is the same pure path the board already uses to price
a campaign the scoring gate never reached - 180 of 185 rows on this machine.

The point of a dry run is to find out what a rule costs before paying for it.
The rule here is the operator's: *a campaign with excellent economics must
never be APPROVE while a mandatory condition is unknown.* This says how many
campaigns that catches.
"""

from __future__ import annotations

import argparse
import collections
import json
import sys
import uuid
from datetime import UTC, datetime

from sqlalchemy import select

from cros.campaign.eligibility import check as check_accounts
from cros.campaign.eligibility.models import EligibilityResult
from cros.campaign.external_rules.detector import detect
from cros.core.domain.enums import Verdict
from cros.core.scoring.engine import ScoreInputs, score_campaign
from cros.core.scoring.models import (
    EffectiveRules,
    EligibilitySnapshot,
    EthicsSnapshot,
    ScoreCard,
)
from cros.infrastructure.postgres.accounts import account_kpi
from cros.infrastructure.postgres.campaign_rules import campaign_rules_store
from cros.infrastructure.postgres.models import Account, Campaign, EthicalReview
from cros.infrastructure.postgres.session import session_scope

#: Markers that say a brief is still the whole page rather than its content.
#: ``readable_text`` shipped 2026-09-27; everything scraped before it carries
#: these, and that is what ``spec_from_clean_text`` reports.
_FURNITURE = (
    "Privacy Policy",
    "Terms of Service",
    "How to Become a Clipper",
    "Sign Up Free",
    "Cookie Policy",
    "All Blog Posts",
)

_AUTHORITATIVE = ("ok", "skipped_deterministic_reject")


def _ethics_of(rows: list[EthicalReview]) -> EthicsSnapshot:
    """The most recent reusable verdict, or an empty snapshot.

    Mirrors ``EthicalReviewStore.latest``: a row whose ``llm_status`` is not in
    ``EthicalVerdict.AUTHORITATIVE`` is a deferral the provider caused, and
    reading it as a verdict is the bug that made "Re-run gates" do nothing for
    a day.
    """
    for row in sorted(rows, key=lambda r: r.reviewed_at, reverse=True):
        categories = row.categories or {}
        if categories.get("llm_status") not in _AUTHORITATIVE:
            continue
        matched = categories.get("matched") or categories.get("categories") or []
        cleared = categories.get("cleared") or []
        return EthicsSnapshot(
            # Coerced, not passed through. The column is a plain string and
            # ``Verdict`` is a ``StrEnum``, so ``row.verdict is Verdict.REJECT``
            # is False for the string "REJECT" - identity, not equality. The
            # first dry run reported 0 REJECT against three campaigns sitting
            # in ``REJECTED_ETHICAL``, which is how this was found.
            verdict=Verdict(row.verdict),
            authoritative=True,
            categories=tuple(str(c) for c in matched),
            cleared=tuple(str(c) for c in cleared),
        )
    return EthicsSnapshot()


def _eligibility_of(result: EligibilityResult) -> EligibilitySnapshot:
    """Project the engine's result onto what the score reads.

    Counts rather than accounts, and the mapping lives out here because
    ``cros.core`` may not import ``cros.campaign`` - SPEC 23, enforced by
    ``tests/architecture/test_dependency_direction.py``, which is what caught
    the first draft of the scoring layer importing ``EligibilityResult``.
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


def _cards(limit: int | None, only: uuid.UUID | None) -> list[tuple[Campaign, ScoreCard]]:
    from cros.core.policies import load_economic_policy
    from cros.infrastructure.workers.campaign_tasks import estimate_score

    now = datetime.now(UTC)
    policy = load_economic_policy()
    out: list[tuple[Campaign, ScoreCard]] = []

    with session_scope() as session:
        accounts = [
            account_kpi(row, now) for row in session.execute(select(Account)).scalars().all()
        ]
        reviews: dict[uuid.UUID, list[EthicalReview]] = collections.defaultdict(list)
        for row in session.execute(select(EthicalReview)).scalars().all():
            reviews[row.campaign_id].append(row)

        query = select(Campaign)
        if only is not None:
            query = query.where(Campaign.id == only)
        campaigns = list(session.execute(query).scalars().all())
        if limit is not None:
            campaigns = campaigns[:limit]

        for campaign in campaigns:
            rules_row = campaign_rules_store.current(session, campaign.id)
            if rules_row is None:
                continue
            spec = campaign_rules_store.spec_of(rules_row)
            brief = campaign.raw_brief or ""
            rulesets = detect(campaign_id=str(campaign.id), brief=brief, extra=campaign.extra or {})
            inputs = ScoreInputs(
                campaign_id=campaign.id,
                rules=EffectiveRules(spec=spec, rulesets=rulesets),
                score=estimate_score(session, campaign.id, now=now, policy=policy),
                eligibility=_eligibility_of(check_accounts(spec, accounts)),
                ethics=_ethics_of(reviews.get(campaign.id, [])),
                risk=None,
                unparsed_clauses=len(spec.unparsed_clauses),
                spec_from_clean_text=sum(1 for m in _FURNITURE if m in brief) < 2,
            )
            out.append((campaign, score_campaign(inputs)))
    return out


def _histogram(values: list[int], width: int = 10) -> str:
    buckets: collections.Counter[int] = collections.Counter(min(v // width, 9) for v in values)
    lines = []
    for bucket in range(9, -1, -1):
        count = buckets.get(bucket, 0)
        low, high = bucket * width, bucket * width + width - 1
        bar = "#" * min(count, 60)
        lines.append(f"  {low:3}-{high:3}  {count:4}  {bar}")
    return "\n".join(lines)


def _render(campaign: Campaign, card: ScoreCard) -> str:
    lines = [
        "=" * 78,
        f"{campaign.title[:70]}",
        f"  {card.campaign_id}   state={campaign.state}   source={campaign.source}",
        "",
        f"  SCORE {card.score}/100     CONFIDENCE {card.confidence}/100"
        f"     RULE COVERAGE {card.coverage}%",
        f"  RECOMMENDATION  {card.recommendation.value}"
        f"      (raw {card.raw}, formula {card.formula_version})",
        "",
        "  Dimensions",
    ]
    for d in card.dimensions:
        flag = " [anchored]" if d.anchored else ""
        lines.append(f"    {d.code} {d.label:22} {d.score:3}/100  x{d.weight:2}{flag}")
        for note in d.notes:
            lines.append(f"         - {note}")
    lines.append("")
    lines.append("  Confidence")
    for p in card.confidence_parts:
        lines.append(f"    [{'x' if p.present else ' '}] {p.weight:3}  {p.label}")
    if card.blockers:
        lines.append("")
        lines.append("  Blockers")
        for b in card.blockers:
            lines.append(f"    {b.kind.value:6} {b.code:30} {b.detail[:90]}")
    if card.rulesets:
        lines.append("")
        lines.append("  External rulesets")
        for r in card.rulesets:
            lines.append(
                f"    {r.label[:28]:30} {r.kind.value:8} {r.state.value:12} via {r.detected_by}"
            )
    unknown = card.unknown_conditions
    if unknown:
        lines.append("")
        lines.append(f"  Unknown mandatory conditions ({len(unknown)})")
        lines.append("    " + ", ".join(c.family for c in unknown))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cards", type=int, default=10, help="how many full cards to print")
    parser.add_argument("--limit", type=int, default=None, help="score only the first N campaigns")
    parser.add_argument("--id", type=str, default=None, help="score one campaign and stop")
    parser.add_argument("--json", type=str, default=None, help="write every card to this file")
    args = parser.parse_args(argv)

    only = uuid.UUID(args.id) if args.id else None
    scored = _cards(args.limit, only)
    if not scored:
        print("No campaign has a spec on file; nothing to score.")
        return 0

    cards = [card for _, card in scored]
    print(f"\nScored {len(cards)} campaign(s). Nothing was written.\n")

    print("SCORE distribution")
    print(_histogram([c.score for c in cards]))
    print("\nCONFIDENCE distribution")
    print(_histogram([c.confidence for c in cards]))

    recommendations = collections.Counter(c.recommendation.value for c in cards)
    print("\nRecommendation")
    for name in ("APPROVE", "REVIEW", "REJECT"):
        print(f"  {name:8} {recommendations.get(name, 0):4}")

    coverage = collections.Counter(c.coverage for c in cards)
    print("\nRule coverage")
    for value, count in sorted(coverage.items()):
        print(f"  {value:3}%  {count:4}")

    blockers: collections.Counter[str] = collections.Counter()
    for card in cards:
        for blocker in card.blockers:
            blockers[blocker.code] += 1
    print("\nBlockers, by code")
    for code, count in blockers.most_common():
        print(f"  {count:4}  {code}")

    print("\nScore statistics")
    values = sorted(c.score for c in cards)
    print(f"  min {values[0]}  median {values[len(values) // 2]}  max {values[-1]}")
    conf = sorted(c.confidence for c in cards)
    print(f"  confidence: min {conf[0]}  median {conf[len(conf) // 2]}  max {conf[-1]}")

    if args.json:
        with open(args.json, "w", encoding="utf-8") as handle:
            json.dump([c.payload() for c in cards], handle, indent=2)
        print(f"\nEvery card written to {args.json}")

    top = sorted(scored, key=lambda pair: pair[1].score, reverse=True)
    shown = top if only is not None else top[: args.cards]
    print(f"\n\nTop {len(shown)} by score\n")
    for campaign, card in shown:
        print(_render(campaign, card))
    return 0


if __name__ == "__main__":  # pragma: no cover - a script
    sys.exit(main())
