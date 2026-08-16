"""Score campaigns and print the ranked answer (SPEC 18, SPEC 46).

    python -m cros.cli.score --all --dry-run     # price table sanity, writes nothing
    python -m cros.cli.score --all               # score and transition every campaign
    python -m cros.cli.score --campaign <uuid>   # just this one

This exists so M2 is verifiable now rather than on M5's schedule. Scoring is
deterministic and free, so a dry run is a genuine preview: the same inputs
through the same pure function produce the same score the real run would write.

Two things it deliberately does not do. It does not approve anything -
``RECOMMENDED`` waits for a human, which is M5's job. And it does not sweep on a
schedule; nothing in CROS orchestrates itself yet, and a cron job smuggled into
a reporting command would be exactly the kind of thing nobody remembers exists.
"""

from __future__ import annotations

import argparse
import sys
import uuid
from collections.abc import Sequence

from sqlalchemy import select

from cros.core.clock import FrozenClock, SystemClock
from cros.core.domain.enums import CampaignState, ScoreVerdict
from cros.core.economics import CampaignScore, rank_key
from cros.core.errors import CrosError
from cros.infrastructure.postgres.models import Campaign
from cros.infrastructure.postgres.session import session_scope
from cros.infrastructure.workers.campaign_tasks import preview_score, score_campaign

#: One campaign, its title, and what it is worth doing.
_Scored = tuple[uuid.UUID, str, CampaignScore]


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)

    # One instant for the whole run. Without it, a campaign scored at 23:59:59
    # and the next one scored a second later would disagree about how many days
    # remain - and the printed figure would not be the one written to the row.
    clock = FrozenClock(SystemClock().now())

    try:
        targets = [args.campaign] if args.campaign else _campaigns_in_scoring()
    except CrosError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if not targets:
        print("Nothing is waiting to be scored.")
        return 0

    scored: list[_Scored] = []
    unpriceable: list[uuid.UUID] = []

    for campaign_id in targets:
        result = preview_score(campaign_id, clock=clock)
        if result is None:
            unpriceable.append(campaign_id)
            continue
        scored.append((campaign_id, _title(campaign_id), result))

        if not args.dry_run:
            # Scored a second time, by the task that owns the write. The engine
            # is pure and the clock is frozen, so this cannot disagree with what
            # was just printed - and the alternative, letting a reporting
            # command write rows itself, would put two paths into one table.
            score_campaign(campaign_id, clock=clock)

    _report(scored, unpriceable, dry_run=args.dry_run)
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m cros.cli.score",
        description="Score campaigns waiting at SCORING and print the ranked result.",
    )
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--all", action="store_true", help="every campaign in SCORING")
    target.add_argument("--campaign", type=uuid.UUID, help="one campaign, by id")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="score and print without writing a row or moving anything",
    )
    return parser


def _campaigns_in_scoring() -> list[uuid.UUID]:
    with session_scope() as session:
        return list(
            session.execute(
                # Uses ix_campaigns_state_created_at; oldest first, so a backlog
                # is worked through in the order it arrived.
                select(Campaign.id)
                .where(Campaign.state == CampaignState.SCORING.value)
                .order_by(Campaign.created_at)
            )
            .scalars()
            .all()
        )


def _title(campaign_id: uuid.UUID) -> str:
    with session_scope() as session:
        campaign = session.get(Campaign, campaign_id)
        return campaign.title if campaign is not None else str(campaign_id)


def _report(scored: list[_Scored], unpriceable: list[uuid.UUID], *, dry_run: bool) -> None:
    if dry_run:
        print("DRY RUN - nothing was written and no campaign was moved.\n")

    _section(
        "Recommended",
        [row for row in scored if row[2].verdict is ScoreVerdict.VIABLE],
        empty="Nothing is worth doing right now.",
    )
    _section(
        "Needs a human",
        [row for row in scored if row[2].verdict is ScoreVerdict.UNSCOREABLE],
        empty=None,
    )
    _section(
        "Not worth doing",
        [row for row in scored if row[2].verdict is ScoreVerdict.NOT_WORTHWHILE],
        empty=None,
    )

    if unpriceable:
        print("\nNo rules spec on file (cannot be priced at all):")
        for campaign_id in unpriceable:
            print(f"  {campaign_id}")


def _section(heading: str, rows: list[_Scored], *, empty: str | None) -> None:
    if not rows:
        if empty:
            print(f"{heading}: {empty}")
        return

    # The same key the domain ranks by, so the printed order and M5's queue
    # cannot drift into two different notions of "best".
    ordered = sorted(rows, key=lambda row: rank_key(row[2]))

    print(f"\n{heading} ({len(rows)}):")
    for position, (campaign_id, title, score) in enumerate(ordered, start=1):
        print(f"  {position}. {title}  [{campaign_id}]")
        print(f"     {score.explain()}")


if __name__ == "__main__":  # pragma: no cover - exercised as a subprocess
    raise SystemExit(main())
