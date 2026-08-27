"""Record what happened after a post went live (SPEC 27, SPEC 28, M7).

    python -m cros.cli.measure --live                          # posts to measure
    python -m cros.cli.measure --observe <post-id> --views 12000 --credited 9000
    python -m cros.cli.measure --submit <post-id> --claim 12000
    python -m cros.cli.measure --accepted <submission-id> --reason "..."
    python -m cros.cli.measure --rejected <submission-id> --reason "..."
    python -m cros.cli.measure --paid <payout-id> --amount 12.34
    python -m cros.cli.measure --unpaid <payout-id> --reason "..."
    python -m cros.cli.measure --dispute <payout-id> --reason "..."
    python -m cros.cli.measure --reconcile <campaign-id>

Every number here can be typed in by a person, and on every platform but
YouTube it has to be (open questions 2 and 4). That is not a workaround: an
operator who can paste a post URL can read the view count beside it, and a
number a human read off a dashboard is a better fact than a number nobody has.
YouTube is read automatically, on a schedule, by ``collect_metrics``.

``--live`` also says when a post cannot be reached. A post the platform will
show nobody is not a quiet post - it is not a published one, its counter
measures your own replays, and a claim submitted against it is a claim the
campaign will reject.

``--reconcile`` changes nothing. It compares what the brief owes with what
arrived and prints where they disagree; opening a dispute is a separate verb,
because accusing a counterparty is a decision a person makes.
"""

from __future__ import annotations

import argparse
import sys
import uuid
from collections.abc import Sequence
from decimal import Decimal, InvalidOperation

from cros.core.domain.enums import EvidenceSource, PayoutState, PostState, PostVisibility
from cros.core.domain.events import Actor
from cros.core.errors import CrosError
from cros.core.measurement.reconciliation import Reconciliation, Severity
from cros.core.ports.usage import Money
from cros.infrastructure.postgres.metrics import metric_store
from cros.infrastructure.postgres.payouts import payout_store
from cros.infrastructure.postgres.posts import post_store
from cros.infrastructure.postgres.session import session_scope
from cros.infrastructure.workers import measurement_tasks

_ACTOR = Actor.human("cli")


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.live:
            return _live()
        if args.observe:
            return _observe(args)
        if args.submit:
            return _submit(args)
        if args.accepted or args.rejected:
            return _outcome(args)
        if args.paid:
            return _paid(args)
        if args.unpaid:
            return _unpaid(args)
        if args.dispute:
            return _dispute(args)
        if args.removed:
            return _removed(args)
        if args.reconcile:
            return _reconcile(args)
    except CrosError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 2


# =============================================================================
# What is waiting to be measured
# =============================================================================


def _live() -> int:
    with session_scope() as session:
        rows = post_store.in_state(session, PostState.LIVE, limit=100)
        if not rows:
            print("No live posts. Publish something first: python -m cros.cli.publish")
            return 0

        print(f"{len(rows)} live post(s):")
        unreachable = 0
        for row in rows:
            when = row.published_at.date().isoformat() if row.published_at else "?"
            print(f"  {row.id}  {row.platform:<10} published {when}  {row.url or '(no url)'}")
            seen = metric_store.latest_visibility(session, row.id)
            if seen is not None and not seen.reachable:
                unreachable += 1
                print(
                    f"      {seen.value.lower()} on {row.platform} - nobody but you can "
                    "watch it, so its view count is not evidence and no claim on it "
                    "will be credited"
                )

        if unreachable:
            # Said once, at the bottom, rather than repeated under each post:
            # the remedy is the same for all of them and it is not a CROS
            # command. CROS can read the audience; it cannot set it.
            print(
                f"\n{unreachable} of these cannot be reached. Change that on the "
                "platform itself, then measure again -\nthe next reading brings "
                "the post back into the history by itself."
            )

        pending = payout_store.in_state(session, PayoutState.EXPECTED, limit=100)
        if pending:
            print(f"\n{len(pending)} payout(s) expected and not yet received:")
            for payout in pending:
                expected = payout_store.expected_of(payout)
                print(f"  {payout.id}  expects {expected.display() if expected else '?'}")

    print("\nRecord what you see:  --observe <post-id> --views N [--credited N]")
    return 0


# =============================================================================
# Observations
# =============================================================================


def _observe(args: argparse.Namespace) -> int:
    if (
        args.views is None
        and args.credited is None
        and args.likes is None
        and args.visibility is None
    ):
        print(
            "error: --observe needs at least one number (--views, --credited, --likes...)\n"
            "or --visibility. An empty observation is not a measurement of a quiet post.",
            file=sys.stderr,
        )
        return 2

    result = measurement_tasks.record_observation(
        uuid.UUID(args.observe),
        actor=_ACTOR,
        evidence_source=EvidenceSource(args.source),
        views=args.views,
        likes=args.likes,
        comments=args.comments,
        shares=args.shares,
        saves=args.saves,
        credited_views=args.credited,
        visibility=PostVisibility(args.visibility.upper()) if args.visibility else None,
    )
    print(f"Recorded observation {result['metric_id']} on post {result['post_id']}.")
    if args.credited is None:
        print(
            "\nNo credited views recorded. That is the campaign platform's own number,\n"
            "and it is what a payout is priced from - not the public view count."
        )
    return 0


def _removed(args: argparse.Namespace) -> int:
    if not args.reason:
        print("error: --removed needs --reason", file=sys.stderr)
        return 2

    result = measurement_tasks.record_removal(
        uuid.UUID(args.removed), reason=args.reason, actor=_ACTOR
    )
    print(f"Post {result['post_id']} is REMOVED.")
    print(
        f"Account {result['account_id']} is now QUARANTINE and will not be allocated work.\n"
        "Release it by hand when you know why:  python -m cros.cli.accounts --health "
        f'{result["account_id"]} --state HEALTHY --reason "..."'
    )
    return 0


# =============================================================================
# Submissions
# =============================================================================


def _submit(args: argparse.Namespace) -> int:
    with session_scope() as session:
        seen = metric_store.latest_visibility(session, uuid.UUID(args.submit))
    if seen is not None and not seen.reachable:
        # A refusal rather than a warning, because the whole transaction is a
        # claim made to a counterparty who is about to open the link and find
        # nothing. It names the reading it is refusing on, since the operator
        # may have fixed this on the platform a minute ago and CROS would not
        # know until the next sweep.
        print(
            f"error: the last reading says this post is {seen.value.lower()} - a "
            "reviewer opening\nthe link would see nothing, and a claim on it is "
            "a claim they will reject.\n\n"
            "If you have already made it public, record that first:\n"
            f"  python -m cros.cli.measure --observe {args.submit} --views N",
            file=sys.stderr,
        )
        return 1

    result = measurement_tasks.submit_post(
        uuid.UUID(args.submit),
        actor=_ACTOR,
        submitted_views=args.claim,
        external_id=args.external_id,
    )
    print(f"Submission {result['submission_id']} recorded as {result['state']}.")
    print(
        f"\nWhen the campaign answers:\n"
        f'  python -m cros.cli.measure --accepted {result["submission_id"]} --reason "..."\n'
        f'  python -m cros.cli.measure --rejected {result["submission_id"]} --reason "..."'
    )
    return 0


def _outcome(args: argparse.Namespace) -> int:
    accepted = bool(args.accepted)
    submission_id = args.accepted or args.rejected
    if not args.reason:
        print(
            "error: an outcome needs --reason. A bare ACCEPTED or REJECTED records\n"
            "nothing about why the campaign said it.",
            file=sys.stderr,
        )
        return 2

    result = measurement_tasks.record_submission_outcome(
        uuid.UUID(submission_id),
        accepted=accepted,
        reason=args.reason,
        actor=_ACTOR,
        credited_views=args.credited,
    )
    print(f"Submission {result['submission_id']} is {result['state']}.")

    if result["payout_id"]:
        print(f"Payout {result['payout_id']} is EXPECTED - what the brief's terms price it at.")
        print(f"  When the money lands:  --paid {result['payout_id']} --amount <amount>")
    elif accepted:
        print(
            f"\nNo payout expectation was created: {result['unpriceable_because']}.\n"
            "Reconciliation will report this post as unverifiable rather than invent a\n"
            "figure to compare a payment against."
        )
    return 0


# =============================================================================
# Money
# =============================================================================


def _paid(args: argparse.Namespace) -> int:
    if not args.amount:
        print("error: --paid needs --amount", file=sys.stderr)
        return 2
    try:
        amount = Decimal(args.amount)
    except InvalidOperation:
        print(f"error: --amount must be a decimal, got {args.amount!r}", file=sys.stderr)
        return 2

    result = measurement_tasks.record_payment(
        uuid.UUID(args.paid),
        amount=Money(amount, args.currency),
        actor=_ACTOR,
        evidence_source=EvidenceSource(args.source),
        external_id=args.external_id,
    )
    print(f"Payout {result['payout_id']} is {result['state']}.")
    if result["state"] == PayoutState.PARTIAL.value:
        print(
            f"  Expected {result['expected_amount']} {result['currency']}, "
            f"received {result['amount']}.\n"
            f'  Dispute it with:  --dispute {result["payout_id"]} --reason "..."'
        )
    return 0


def _unpaid(args: argparse.Namespace) -> int:
    if not args.reason:
        print("error: --unpaid needs --reason", file=sys.stderr)
        return 2
    result = measurement_tasks.record_missing_payment(
        uuid.UUID(args.unpaid), reason=args.reason, actor=_ACTOR
    )
    print(f"Payout {result['payout_id']} is MISSING.")
    return 0


def _dispute(args: argparse.Namespace) -> int:
    if not args.reason:
        print(
            "error: --dispute needs --reason. The argument is the artefact.",
            file=sys.stderr,
        )
        return 2
    result = measurement_tasks.open_dispute(
        uuid.UUID(args.dispute), reason=args.reason, actor=_ACTOR
    )
    print(f"Payout {result['payout_id']} is DISPUTED.")
    if result["submission_id"]:
        print(f"Submission {result['submission_id']} is DISPUTED with it.")
    return 0


# =============================================================================
# Reconciliation
# =============================================================================


def _reconcile(args: argparse.Namespace) -> int:
    result = measurement_tasks.reconcile_campaign(uuid.UUID(args.reconcile))
    _print_reconciliation(result)
    return 0


def _print_reconciliation(result: Reconciliation) -> None:
    print(f"Campaign {result.campaign_id}, reconciled {result.at.isoformat(timespec='seconds')}\n")
    print(f"  Expected  {result.expected_total.display()}  ({result.priced_posts} priced post(s))")
    print(f"  Received  {result.paid_total.display()}")
    print(f"  Difference {result.difference.display()}")
    if result.unverifiable_posts:
        print(f"  Unverifiable: {result.unverifiable_posts} post(s) nobody can price")

    if not result.findings:
        if result.posts:
            print(
                f"\nNothing to report yet - {result.posts} published post(s) on file, "
                "none of them owing or owed anything."
            )
        else:
            print("\nNothing to report - no published posts on file for this campaign.")
        return

    print()
    for finding in result.findings:
        marker = {
            Severity.OK: "  ok  ",
            Severity.NOTE: " note ",
            Severity.ACTION: "ACTION",
            Severity.UNVERIFIABLE: "  ??  ",
        }[finding.severity]
        print(f"[{marker}] {finding.summary}")
        print(f"          post {finding.post_id}")
        print(f"          {finding.detail}")

    if result.is_settled:
        print("\nSettled: every priced post agrees and nothing is waiting.")


# =============================================================================


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m cros.cli.measure",
        description="Record what a published post got, what was claimed, and what was paid.",
    )
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--live", action="store_true", help="posts waiting to be measured")
    action.add_argument("--observe", metavar="POST_ID", help="record what a post shows now")
    action.add_argument("--removed", metavar="POST_ID", help="the platform took it down")
    action.add_argument("--submit", metavar="POST_ID", help="claimed to the campaign")
    action.add_argument("--accepted", metavar="SUBMISSION_ID", help="the campaign accepted it")
    action.add_argument("--rejected", metavar="SUBMISSION_ID", help="the campaign refused it")
    action.add_argument("--paid", metavar="PAYOUT_ID", help="money arrived")
    action.add_argument("--unpaid", metavar="PAYOUT_ID", help="the window closed with nothing")
    action.add_argument("--dispute", metavar="PAYOUT_ID", help="contest what was paid")
    action.add_argument("--reconcile", metavar="CAMPAIGN_ID", help="owed vs received (read-only)")

    parser.add_argument("--views", type=int, help="public view count")
    parser.add_argument("--credited", type=int, help="views the campaign credits (what pays)")
    parser.add_argument("--likes", type=int)
    parser.add_argument("--comments", type=int)
    parser.add_argument("--shares", type=int)
    parser.add_argument("--saves", type=int)
    parser.add_argument("--claim", type=int, help="views claimed at submission time")
    parser.add_argument("--amount", help="money received, e.g. 12.34")
    parser.add_argument("--currency", default="USD")
    parser.add_argument("--reason", help="why - required by every verb that judges something")
    parser.add_argument("--external-id", help="the counterparty's own reference, if there is one")
    parser.add_argument(
        "--visibility",
        choices=[value.value.lower() for value in PostVisibility],
        help=(
            "who could watch it when you looked; only worth typing on a platform CROS cannot read"
        ),
    )
    parser.add_argument(
        "--source",
        default=EvidenceSource.HUMAN_ENTRY.value,
        choices=[source.value for source in EvidenceSource],
        help="where the number came from; mandatory on the record, defaulted here",
    )
    return parser


if __name__ == "__main__":
    raise SystemExit(main())
