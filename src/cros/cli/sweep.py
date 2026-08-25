"""Run one sweep, or ask what one would do (Known gaps #2).

    python -m cros.cli.sweep --dry-run    # what the next tick would touch
    python -m cros.cli.sweep --once       # do it, here, now

The sweeper normally runs on beat, every ``CROS_SWEEPER_INTERVAL_MINUTES``.
This command exists for the two moments a schedule is the wrong shape: turning
it on for the first time, when "what is it going to do at 04:00" is a question
worth answering before going to bed, and afterwards, when something is stuck
and the answer is either "it is over budget" or "it is not stuck at all".

``--dry-run`` decides everything and does nothing - the decision is pure, so
what it prints is what a tick would act on. It also ignores
``CROS_SWEEPER_ENABLED``: being able to see what a sweeper *would* do is the
main reason to look before turning one on.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

from cros.core.clock import SystemClock
from cros.core.config import Settings, get_settings
from cros.core.errors import CrosError
from cros.infrastructure.workers.sweep_tasks import plan, sweep

#: Lines per kind in a preview. Enough to see the shape, few enough to read.
_MAX_LINES = 12


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    settings = get_settings()

    try:
        if args.dry_run:
            return _plan(settings)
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
        print(f"{kind}: {len(picked)} of {len(items)} would be swept")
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


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cros.cli.sweep",
        description="What the scheduled sweep would advance, and running one.",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--dry-run", action="store_true", help="decide and print; touch nothing"
    )
    mode.add_argument("--once", action="store_true", help="run one tick now")
    return parser


if __name__ == "__main__":  # pragma: no cover - exercised as a subprocess
    raise SystemExit(main())
