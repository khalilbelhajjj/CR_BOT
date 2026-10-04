"""What a document reader would be allowed to request, and what it would refuse.

    python scripts/ruleset_mandates.py              # the whole table, by verdict
    python scripts/ruleset_mandates.py --hosts      # also group ALLOWED by host
    python scripts/ruleset_mandates.py --probe URL  # ask about one URL

**Incapable of fetching anything, and that is structural rather than a promise.**
This file imports no HTTP client, no `PageReader`, no `GuardedReader` and no
fetcher of any kind - there is nothing here to make a request with, so no flag
and no mistake can turn it into one. The pattern is the one `NEXT_SESSION.md`
sets for the publisher spike: *the first version must be incapable of publishing
by accident.*

It exists because the per-URL mandate is a **consent design** and a design is
worth reading against real data before anybody authorises a request. The
numbers it prints are the shape of the decision: how many of the 194 anchored
rulesets a mandate would permit, how many are a person's errand, and - the one
that matters - that a sibling URL on a mandated host is refused.

The read it would eventually perform is still not authorised. That is a sentence
somebody has to say, not a flag this script is missing.
"""

from __future__ import annotations

import argparse
import collections
import sys

from sqlalchemy import select

from cros.campaign.external_rules.mandate import (
    Mandate,
    mandate_key,
    mandates_from,
    may_read,
)
from cros.infrastructure.postgres.external_rulesets import external_ruleset_store
from cros.infrastructure.postgres.models import CampaignExternalRuleset
from cros.infrastructure.postgres.session import session_scope


def _index() -> tuple[dict[str, Mandate], list[tuple[str | None, str | None]]]:
    """The mandate index, and (url, host) for every row.

    Plain tuples rather than ORM rows: nothing below needs the ORM, and a row
    that lazy-loads inside a print loop is a query nobody can see.
    """
    with session_scope() as session:
        rows = list(session.execute(select(CampaignExternalRuleset)).scalars().all())
        pairs = [(str(row.campaign_id), external_ruleset_store.ruleset_of(row)) for row in rows]
        anchors = [(row.url, row.host) for row in rows]
    return mandates_from(pairs), anchors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hosts", action="store_true", help="group the allowed reads by host")
    parser.add_argument("--probe", type=str, default=None, help="ask about one URL and stop")
    args = parser.parse_args(argv)

    mandates, anchors = _index()

    if args.probe:
        decision = may_read(args.probe, mandates=mandates)
        print(f"\n{args.probe}")
        print(f"  key      {mandate_key(args.probe)}")
        print(f"  verdict  {decision.verdict.value}")
        print(f"  because  {decision.reason}")
        if decision.mandate is not None:
            print(f"  row      {decision.mandate.campaign_id} / {decision.mandate.source_id}")
        return 0

    print(f"\n{len(anchors)} ruleset row(s) on file, {len(mandates)} distinct mandated URL(s).")
    print(
        f"{sum(1 for url, _ in anchors if not url)} row(s) have a label and no href - "
        "a person has to find those, and no reader can help."
    )

    verdicts: collections.Counter[str] = collections.Counter()
    hosts: collections.Counter[str] = collections.Counter()
    for url, host in anchors:
        if not url:
            continue
        decision = may_read(url, mandates=mandates)
        verdicts[decision.verdict.value] += 1
        if decision.allowed:
            hosts[host or "-"] += 1

    print("\nWhat a reader would be told, per anchored row")
    for verdict, count in verdicts.most_common():
        print(f"  {count:4}  {verdict}")

    if args.hosts and hosts:
        print("\nThe allowed reads, by host")
        for host, count in hosts.most_common():
            print(f"  {count:4}  {host}")

    # The refusal that is the whole point, demonstrated against a real mandated
    # URL rather than a fixture: one campaign naming one document does not open
    # the host it happens to live on.
    sample_host = next((host for url, host in anchors if url and host), None)
    if sample_host is not None:
        sibling = f"https://{sample_host}/this-was-never-named"
        decision = may_read(sibling, mandates=mandates)
        print(f"\nA sibling URL on {sample_host}, which no campaign named:")
        print(f"  {sibling}")
        print(f"  -> {decision.verdict.value}")

    print(
        "\nNothing was requested. This script holds no HTTP client, so it cannot "
        "request anything.\nA mandated read is still unauthorised."
    )
    return 0


if __name__ == "__main__":  # pragma: no cover - a script
    sys.exit(main())
