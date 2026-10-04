"""Score every campaign on file and print the distribution. Writes nothing.

    python scripts/score_dryrun.py                 # distributions + 10 cards
    python scripts/score_dryrun.py --cards 25      # more cards
    python scripts/score_dryrun.py --id <uuid>     # one campaign, in full
    python scripts/score_dryrun.py --json out.json # every card, as JSON

**Read-only by construction.** It opens one session, reads campaigns, specs,
scores, ethical reviews and accounts, and calls pure functions. No transition,
no dispatch, no fetch, no model call.

**The economic input is the stored score where the gate wrote one, and an
estimate otherwise** - the board's own rule, not a second one. This script used
to estimate unconditionally, which was invisible while nothing else scored and
became a disagreement the moment the dashboard did: measured 2026-10-04,
``AiXFunded RULES`` read 79/85 here and 75/73 on the board, for no reason except
that five of the 185 campaigns have a stored score and only one surface was
consulting it. An audited artefact beats arithmetic on the spec as it stands, so
the terminal now follows the screen.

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

from cros.core.scoring.models import ScoreCard
from cros.infrastructure.postgres.campaign_rules import campaign_rules_store
from cros.infrastructure.postgres.decisions import card_for, context_for
from cros.infrastructure.postgres.models import Campaign
from cros.infrastructure.postgres.scores import score_store
from cros.infrastructure.postgres.session import session_scope


def _cards(limit: int | None, only: uuid.UUID | None) -> list[tuple[Campaign, ScoreCard]]:
    """Every campaign with a spec, scored.

    The assembly itself lives in ``infrastructure.postgres.decisions`` and is
    shared with the board. It used to live here, which was fine while a dry run
    was the only consumer and stopped being fine the moment the dashboard drew
    the same three numbers: two assemblies of one set of inputs is how a terminal
    and a screen start disagreeing about whether a campaign is approvable.

    The economic score follows ``BoardStore.row``: the gate's row when there is
    one, an estimate when there is not. Estimating unconditionally is what made
    this script and the board disagree on the five campaigns that have a stored
    score.
    """
    from cros.core.policies import load_economic_policy
    from cros.infrastructure.workers.campaign_tasks import estimate_score

    now = datetime.now(UTC)
    policy = load_economic_policy()
    out: list[tuple[Campaign, ScoreCard]] = []

    with session_scope() as session:
        query = select(Campaign)
        if only is not None:
            query = query.where(Campaign.id == only)
        campaigns = list(session.execute(query).scalars().all())
        if limit is not None:
            campaigns = campaigns[:limit]

        context = context_for(session, [c.id for c in campaigns], now=now)
        for campaign in campaigns:
            rules_row = campaign_rules_store.current(session, campaign.id)
            if rules_row is None:
                continue
            spec = campaign_rules_store.spec_of(rules_row)
            score_row = score_store.current(session, campaign.id)
            score = (
                estimate_score(session, campaign.id, now=now, policy=policy)
                if score_row is None
                else score_store.score_of(score_row)
            )
            out.append((campaign, card_for(campaign, spec, score, context)))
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
