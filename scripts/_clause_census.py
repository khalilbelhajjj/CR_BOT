"""Re-read every current brief and count the passages the audit would list.

    python scripts/_clause_census.py            # distribution + the worst card
    python scripts/_clause_census.py --id <uuid>

Read-only. It re-parses from ``campaigns.raw_brief`` in memory and writes
nothing: the question is what the *clause list* would look like, not what is on
the rows, so nothing here transitions or stores a spec.
"""

from __future__ import annotations

import argparse
import collections
import uuid

from sqlalchemy import select

from cros.campaign.parsing.rule_parser import RuleBriefParser
from cros.core.ports.campaign_source import RawCampaign
from cros.infrastructure.postgres.models import Campaign
from cros.infrastructure.postgres.session import session_scope


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--id", type=uuid.UUID)
    args = ap.parse_args()

    parser = RuleBriefParser()
    counts: collections.Counter[int] = collections.Counter()
    clauses: collections.Counter[str] = collections.Counter()
    worst: tuple[int, str, tuple[str, ...]] = (0, "", ())
    total = 0

    with session_scope() as session:
        q = select(Campaign).where(Campaign.raw_brief.isnot(None))
        if args.id:
            q = select(Campaign).where(Campaign.id == args.id)
        for campaign in session.execute(q).scalars():
            if not (campaign.raw_brief or "").strip():
                continue
            raw = RawCampaign(
                source=campaign.source,
                external_id=campaign.external_id,
                url=campaign.url,
                title=campaign.title,
                raw_brief=campaign.raw_brief,
                discovered_at=campaign.created_at,
                advertiser=campaign.advertiser,
                metadata=campaign.extra or {},
            )
            unread = parser.parse(raw).result.rules.unparsed_clauses
            total += 1
            counts[len(unread)] += 1
            clauses.update(unread)
            if len(unread) > worst[0]:
                worst = (len(unread), str(campaign.id), unread)

    print(f"{total} brief(s) re-read.\n")
    print("clauses per brief")
    for n in sorted(counts):
        print(f"  {n:>3}  {counts[n]:>4}  {'#' * min(counts[n], 60)}")
    listed = sum(n * c for n, c in counts.items())
    print(f"\ntotal clauses listed: {listed}")
    print(f"briefs with none:     {counts[0]}")
    print("\nmost common clause")
    for value, n in clauses.most_common(12):
        print(f"  {n:>3}  {value}")
    print(f"\nworst brief: {worst[1]} with {worst[0]}")
    for value in worst[2]:
        print(f"  - {value}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
