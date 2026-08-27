"""Run one sweep, or ask what one would do (Known gaps #2).

    python -m cros.cli.sweep --dry-run    # what the next tick would touch
    python -m cros.cli.sweep --once       # do it, here, now
    python -m cros.cli.sweep --report     # what every tick already did

The sweeper normally runs on beat, every ``CROS_SWEEPER_INTERVAL_MINUTES``.
This command exists for the two moments a schedule is the wrong shape: turning
it on for the first time, when "what is it going to do at 04:00" is a question
worth answering before going to bed, and afterwards, when something is stuck
and the answer is either "it is over budget" or "it is not stuck at all".

``--dry-run`` decides everything and does nothing - the decision is pure, so
what it prints is what a tick would act on. It also ignores
``CROS_SWEEPER_ENABLED``: being able to see what a sweeper *would* do is the
main reason to look before turning one on.

``--once`` wires the providers first, because a sweep runs the pipeline in
*this* process rather than handing it to the worker. See :func:`_once`.

``--report`` is the other direction: not what a tick *would* do but what every
tick already did, per campaign, in the same ranking. It is the only place the
sweeper's claim that one campaign is worth the next hour meets what came back.

The preview lists what would be swept **in the order it would be swept**, which
since phase 7 is the campaign ranking rather than age. The reason printed beside
each line names the verdict it was ordered by, so "why is it doing that one
first?" is answerable without reading a score.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

from cros.core.clock import SystemClock
from cros.core.config import Settings, get_settings
from cros.core.errors import CrosError
from cros.infrastructure.providers.wiring import configure_providers_from_settings
from cros.infrastructure.workers.sweep_tasks import plan, sweep, work_done

#: Lines per kind in a preview. Enough to see the shape, few enough to read.
_MAX_LINES = 12


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    settings = get_settings()

    try:
        if args.dry_run:
            return _plan(settings)
        if args.report:
            return _report(args.days)
        return _once(settings)
    except CrosError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def _plan(settings: Settings) -> int:
    decisions = plan(settings=settings, clock=SystemClock())
    total = sum(len(items) for items in decisions.values())
    if not total:
        print("Nothing is sitting in a state a machine advances.")
        return 0

    for kind, items in decisions.items():
        if not items:
            continue
        picked = [item for item in items if item.sweep]
        print(f"{kind}: {len(picked)} of {len(items)} would be swept, best first")
        # The ones it *would* touch first, then a sample of the refusals. A
        # backlog produces hundreds of "over the batch size", and a preview
        # nobody scrolls to the end of is a preview nobody reads.
        shown = [*picked, *(item for item in items if not item.sweep)][:_MAX_LINES]
        for item in shown:
            mark = "->" if item.sweep else "  "
            print(f"  {mark} {item.candidate.entity_id}  {item.candidate.state}")
            print(f"       {item.reason}")
        if len(items) > len(shown):
            print(f"     ... and {len(items) - len(shown)} more")
    print("\nNothing was touched. Run with --once to act on this.")
    return 0


def _once(settings: Settings) -> int:
    """One tick, in this process - which is why the providers are wired here.

    **Found by running it.** A sweep walks the campaign pipeline inline, and
    the pipeline's second step needs a brief parser. The worker has one because
    ``worker_process_init`` wires it; this command is a different process and
    had nothing, so every tick moved a campaign one step and then stopped on
    "No brief parser is configured" - and, worse, recorded a sweep *attempt*
    against the campaign's budget on the way past. Three runs of a command that
    could never have worked would have spent a campaign's three attempts.

    Same family as the nine unregistered tasks and the source registry no
    worker ever populated: the code is right, the process it runs in is not the
    one that set it up. ``--dry-run`` deliberately does not wire anything - it
    decides and touches nothing, and needs no provider to do it.
    """
    # Not fatal when it fails: a machine with no model key can still sweep the
    # steps that need no model, which is most of the clip and asset machines.
    configure_providers_from_settings(settings)
    result = sweep(settings=settings, clock=SystemClock())
    if not result["enabled"]:
        print(
            "The sweeper is off (CROS_SWEEPER_ENABLED=false), so this tick did "
            "nothing.\n  --dry-run shows what it would do if it were on."
        )
        return 0

    totals = result["totals"]
    print(
        f"swept {totals['swept']}, moved {totals['moved']}, "
        f"failed {totals['failed']}, skipped {totals['skipped']}"
    )
    for kind, counts in result["kinds"].items():
        print(f"  {kind}: {counts}")
    return 0


def _report(days: int) -> int:
    """What the automation actually did, per campaign, in the order it chose.

    Phase 8's readable half. The sweeper's ordering is a claim about which
    campaign is worth the next hour; this is the only place that claim meets
    what happened. A campaign at the top of this list with many attempts and no
    movement is the single sentence the feature exists to produce.
    """
    report = work_done(days=days)
    if not report.work:
        print(f"The sweeper has picked nothing up in {days} day(s).")
        return 0

    print(
        f"In {days} day(s) the sweeper made {report.attempts} attempt(s) across "
        f"{len(report.work)} campaign(s): {report.moved} moved something, "
        f"{report.stalls} stalled.\n"
        "An attempt with no stall recorded beside it counts as having moved something -"
        f"\nthe sweeper writes a stall on every walk that changes nothing.\n"
    )
    for item in report.work:
        earned = "not measured" if item.earned is None else f"earned {item.earned}"
        print(f"  {item.title[:44]:44}  {item.verdict:16}  {earned}")
        print(
            f"      {item.attempts} attempt(s) over {item.entities} "
            f"entit{'y' if item.entities == 1 else 'ies'}: "
            f"{item.moved} moved, {item.stalls} stalled"
        )
        if item.last_stall:
            print(f"      last stall: {item.last_stall}")

    if not report.anything_measured:
        print(
            "\nNothing here has earned anything *that anybody has recorded*. That is not"
            "\nthe same as earning nothing: no payout has been entered against any of"
            "\nthese campaigns, so the column is blank rather than zero."
        )
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cros.cli.sweep",
        description="What the scheduled sweep would advance, and running one.",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="decide and print; touch nothing")
    mode.add_argument("--once", action="store_true", help="run one tick now")
    mode.add_argument(
        "--report", action="store_true", help="what the sweeper has spent its ticks on"
    )
    parser.add_argument(
        "--days", type=int, default=7, help="for --report: how far back to look (default 7)"
    )
    return parser


if __name__ == "__main__":  # pragma: no cover - exercised as a subprocess
    raise SystemExit(main())
