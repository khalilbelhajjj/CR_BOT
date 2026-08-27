"""Tell CROS what a campaign's page says, and hear what it means.

    python -m cros.cli.market --show <campaign-id>
    python -m cros.cli.market --record <campaign-id> \\
        --approval-rate 14 --min-views 30000 \\
        --top-views 205 --submissions 4 \\
        --pool 2000 --spent 63

**What this is for.** A brief states the terms; the campaign's listing page says
whether anybody is clearing them, and that decides profitability more than the
rate does. CROS could not read the page - Whop's terms forbid it and their own
support confirmed there is no endpoint - so the numbers arrive the one way they
legitimately can: typed in by the person looking at the page.

The judgement it then makes is the one that cost the operator an evening. Two
campaigns, side by side:

======================  ===============  ===============
                        Boxer AI         AiXFunded
======================  ===============  ===============
Rate                    $1 / 1k          $6 / 1k
Paid at                 30,000 views     2,000 views
Best creator so far     205 views        10,847 views
Verdict                 UNREACHABLE      CLEARED
======================  ===============  ===============

``--min-views`` is asked for rather than read off the campaign's parsed rules,
because the payout floor is routinely on the page and absent from the document.
Boxer AI's 30,000 was, and a threshold nobody typed in is the one number whose
absence makes the whole assessment silent. It is recorded with the rest of the
reading rather than used once and thrown away, so that scoring sees it too.
"""

from __future__ import annotations

import argparse
import sys
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

from sqlalchemy.orm import Session

from cros.core.economics.market import MarketSnapshot, Reachability, assess
from cros.core.errors import CrosError
from cros.core.ports.usage import Money
from cros.infrastructure.postgres.campaign_market import campaign_market_store
from cros.infrastructure.postgres.campaign_rules import campaign_rules_store
from cros.infrastructure.postgres.models import Campaign
from cros.infrastructure.postgres.session import session_scope

#: How a verdict is shown. The words are the point: an operator scanning a list
#: should be able to stop reading at the marker.
_MARKER = {
    Reachability.CLEARED: "OK  ",
    Reachability.MARGINAL: "??  ",
    Reachability.UNREACHABLE: "NO  ",
    Reachability.UNKNOWN: "--  ",
}


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.record:
            return _record(args.record, args)
        return _show(args.show)
    except CrosError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except (ValueError, InvalidOperation) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


def _record(campaign_id: uuid.UUID, args: argparse.Namespace) -> int:
    snapshot = MarketSnapshot(
        approval_rate=_fraction(args.approval_rate),
        pool_total=_money(args.pool, args.currency),
        pool_spent=_money(args.spent, args.currency),
        submissions=args.submissions,
        top_submission_views=args.top_views,
        total_views=args.total_views,
        minimum_views=args.min_views,
    )
    if snapshot.is_empty:
        print(
            "error: nothing was given. A snapshot with no numbers in it is not a "
            "reading of the page.",
            file=sys.stderr,
        )
        return 2

    with session_scope() as session:
        _require_campaign(session, campaign_id)
        campaign_market_store.record(
            session,
            campaign_id,
            snapshot,
            observed_at=datetime.now(UTC),
            note=args.note,
        )

    print("Recorded.")
    print()
    return _show(campaign_id, minimum_views=args.min_views)


def _show(campaign_id: uuid.UUID | None, *, minimum_views: int | None = None) -> int:
    if campaign_id is None:
        print("error: --show needs a campaign id", file=sys.stderr)
        return 2

    with session_scope() as session:
        title = _require_campaign(session, campaign_id).title
        snapshot = campaign_market_store.latest(session, campaign_id)
        rules_row = campaign_rules_store.current(session, campaign_id)
        payout = campaign_rules_store.spec_of(rules_row).payout if rules_row else None

    print(title)
    if snapshot is None:
        print("\nNobody has recorded what this campaign's page says.")
        print("  python -m cros.cli.market --record <id> --top-views N --min-views N")
        return 0

    floor = _hardest_floor(minimum_views, snapshot.minimum_views, _floor_from(payout))
    rate = payout.rate if payout and payout.rate is not None else None
    verdict = assess(snapshot, minimum_views=floor, rate_per_thousand=rate)

    print(f"\n{_MARKER[verdict.reachability]}{verdict.reachability.value}")
    for reason in verdict.reasons:
        print(f"    {reason}")

    if not verdict.worth_attempting:
        print(
            "\nCROS would not spend a clip on this. The threshold is not the rate - "
            "it is\nwhat the field is achieving against it."
        )
    return 0


def _require_campaign(session: Session, campaign_id: uuid.UUID) -> Campaign:
    campaign = session.get(Campaign, campaign_id)
    if campaign is None:
        raise CrosError("campaign not found", entity_type="campaign", entity_id=str(campaign_id))
    return campaign


def _hardest_floor(*floors: int | None) -> int | None:
    """The floor a clip actually has to clear: the highest anybody stated.

    Scoring compares against break-even as well, which this command cannot see.
    So a campaign cleared here can still be refused there - never the reverse.
    """
    known = [floor for floor in floors if floor is not None]
    return max(known) if known else None


def _floor_from(payout: object) -> int | None:
    """The brief's own payout floor, when it stated one."""
    minimum = getattr(payout, "minimum_views", None)
    return int(minimum) if minimum else None


def _fraction(percent: float | None) -> Decimal | None:
    """``14`` on the page becomes ``0.14`` in the record.

    Taken as a percentage because that is how every campaign page writes it,
    and converting at the boundary means nobody has to remember which form the
    column holds.
    """
    if percent is None:
        return None
    value = Decimal(str(percent)) / Decimal(100)
    if not 0 <= value <= 1:
        raise ValueError(f"an approval rate is a percentage between 0 and 100, got {percent}")
    return value


def _money(amount: float | None, currency: str) -> Money | None:
    return None if amount is None else Money(amount=Decimal(str(amount)), currency=currency)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m cros.cli.market",
        description="Record what a campaign's page says, and read what it means.",
    )
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--show", type=uuid.UUID, metavar="ID", help="the latest reading")
    action.add_argument(
        "--record", type=uuid.UUID, metavar="ID", help="write down what the page says now"
    )

    parser.add_argument(
        "--approval-rate",
        type=float,
        metavar="PERCENT",
        help="what the page says gets approved, as a percentage: 14 for 14%%",
    )
    parser.add_argument(
        "--top-views",
        type=int,
        metavar="N",
        help="views on the best submission shown. The most informative number on the page",
    )
    parser.add_argument(
        "--min-views",
        type=int,
        metavar="N",
        help="the payout floor, when the page states one the brief did not",
    )
    parser.add_argument("--submissions", type=int, metavar="N", help="how many creators submitted")
    parser.add_argument("--total-views", type=int, metavar="N", help="views across the campaign")
    parser.add_argument("--pool", type=float, metavar="AMOUNT", help="the reward pool")
    parser.add_argument("--spent", type=float, metavar="AMOUNT", help="how much of it is gone")
    parser.add_argument("--currency", default="USD", help="currency of --pool and --spent")
    parser.add_argument("--note", help="anything else worth remembering about the page")
    return parser


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
