"""Write what the detector finds into ``campaign_external_rulesets``.

    python scripts/sync_external_rulesets.py            # measure, write nothing
    python scripts/sync_external_rulesets.py --write    # write
    python scripts/sync_external_rulesets.py --unread    # the reader's queue

**Dry by default**, like ``refetch_brief``: it prints what it would insert and
refresh and exits. ``--write`` is the only thing that touches a row.

**And the board does not need it.** The board merges the detector's output with
whatever is on file on every read, so an empty table means "nothing has been read
yet", which is the truth - every REFERENCED row it would write here is one the
detector re-derives for free. This script exists for two other reasons:

* it gives the external-document reader rows to advance. ``record_state`` needs
  something to update, and a fetcher that had to create its own row would be the
  second writer of a table whose whole point is one answer per document.
* ``--unread`` is the backlog, as a number: how much of the 185 is waiting on a
  fetch rather than on a person.

Nothing here regresses a state or deletes a row - those are the store's two
rules, and they are the reason this is one call to ``sync`` per campaign rather
than a delete-and-reinsert, which would be the obvious implementation and would
silently un-read every document on every pass.
"""

from __future__ import annotations

import argparse
import collections
import sys
from datetime import UTC, datetime

from sqlalchemy import select

from cros.campaign.external_rules.detector import detect
from cros.core.scoring.models import RulesetState
from cros.infrastructure.postgres.external_rulesets import external_ruleset_store
from cros.infrastructure.postgres.models import Campaign
from cros.infrastructure.postgres.session import session_scope


def _sync(*, write: bool) -> int:
    now = datetime.now(UTC)
    kinds: collections.Counter[str] = collections.Counter()
    states: collections.Counter[str] = collections.Counter()
    inserted = refreshed = detected_total = campaigns_with = 0

    with session_scope() as session:
        campaigns = list(session.execute(select(Campaign)).scalars().all())
        for campaign in campaigns:
            detected = detect(
                campaign_id=str(campaign.id),
                brief=campaign.raw_brief or "",
                extra=campaign.extra or {},
            )
            if not detected:
                continue
            campaigns_with += 1
            detected_total += len(detected)
            for ruleset in detected:
                kinds[ruleset.kind.value] += 1
                states[ruleset.state.value] += 1
            if write:
                added, kept = external_ruleset_store.sync(
                    session, campaign_id=campaign.id, detected=detected, now=now
                )
                inserted += added
                refreshed += kept

        if not write:
            # The caller's scope commits on a clean exit, and a measuring pass
            # has nothing to commit. Rolling back explicitly says so rather than
            # relying on there being no dirty object - which would be true today
            # and is exactly the kind of thing a later edit breaks quietly.
            session.rollback()

    print(f"\n{len(campaigns)} campaign(s) read, {campaigns_with} invoke a ruleset.")
    print(f"{detected_total} ruleset(s) detected.\n")
    print("By kind")
    for kind, count in kinds.most_common():
        print(f"  {count:4}  {kind}")
    print("\nBy detected state")
    for state, count in states.most_common():
        print(f"  {count:4}  {state}")
    if write:
        print(f"\nWritten: {inserted} inserted, {refreshed} refreshed.")
    else:
        print("\nNothing was written. Pass --write to write.")
    return 0


def _unread() -> int:
    """What a fetcher could still help with, oldest first."""
    with session_scope() as session:
        rows = external_ruleset_store.unread(session, limit=200)
        if not rows:
            print(
                "\nNothing on file is waiting on a fetch.\n"
                "An empty queue is not coverage: run --write first, or no ruleset "
                "has been stored yet.\n"
            )
            return 0
        print(f"\n{len(rows)} mandatory ruleset(s) a fetch could advance, oldest first\n")
        for row in rows:
            since = row.state_changed_at.date().isoformat()
            print(
                f"  {row.campaign_id}  {row.state:11} {row.kind:7} since {since}  {row.label[:48]}"
            )
        print(f"\n{len({r.campaign_id for r in rows})} distinct campaign(s) blocked on the above.")
        print(
            f"\nA {RulesetState.UNSUPPORTED.value} row is not listed: there is no document "
            "behind a chat invitation and a person has to go and look."
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="actually write rows")
    parser.add_argument("--unread", action="store_true", help="print the reader's queue and stop")
    args = parser.parse_args(argv)
    return _unread() if args.unread else _sync(write=args.write)


if __name__ == "__main__":  # pragma: no cover - a script
    sys.exit(main())
