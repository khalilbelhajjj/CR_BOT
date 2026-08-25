"""What is parked for a human, and the one release only a human can grant.

    python -m cros.cli.review --list                        # everything parked
    python -m cros.cli.review --show <campaign-id>          # why this one is
    python -m cros.cli.review --clear <campaign-id> --reason "..."
    python -m cros.cli.review --clear <id> --reason "..." --only crypto_assets

``REVIEW_REQUIRED`` is one state holding campaigns parked for unrelated
reasons - an unpriceable payout, a missing channel, a legal clause nobody could
read, an ethical pattern that matched. ``--list`` says which, because "twelve
campaigns need you" is not an actionable sentence and "three of them are
waiting on a word in a hashtag" is.

``--clear`` is the release the state did not have. It is deliberately narrow:

* It releases **deterministic findings**, never the model's own reading. A
  pattern that matched a word is something a person can check; a judgement a
  model made is not released by a sentence.
* It never releases a ``REJECT``. That lives in ``ethical_policy.yaml``, and a
  per-campaign exception would make the file advisory.
* It moves the campaign **back into the gate, not past it**. Every gate runs
  again, the model is asked again about the brief as written, and anything else
  wrong with the campaign parks it a second time.
* The reason is **mandatory**, here and everywhere else. In six months it is
  the entire record of why somebody overrode the ethical layer.

The same release is one tap away on Telegram, where the operator usually is.
This exists for the same reason ``cli.clips --approve`` does: a terminal is
where you are when something is wrong, and the decision should not require a
phone to be reachable.
"""

from __future__ import annotations

import argparse
import sys
import uuid
from collections.abc import Sequence

from sqlalchemy import select

from cros.core.domain.enums import CampaignState
from cros.core.domain.events import Actor
from cros.core.errors import CrosError
from cros.infrastructure.postgres.models import Campaign
from cros.infrastructure.postgres.session import session_scope
from cros.infrastructure.providers.wiring import configure_providers_from_settings
from cros.infrastructure.workers.campaign_tasks import (
    _require_gate,
    clear_ethical_flag,
    clearable_findings,
)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)

    try:
        if args.list:
            return _list()
        if args.show:
            return _show(args.show)
        return _clear(args.clear, reason=args.reason, only=args.only)
    except CrosError as exc:
        # ``__str__`` already renders the context, remediation included.
        print(f"error: {exc}", file=sys.stderr)
        return 1


# =============================================================================
# Reading
# =============================================================================


def _list() -> int:
    with session_scope() as session:
        rows = (
            session.execute(
                select(Campaign)
                .where(Campaign.state == CampaignState.REVIEW_REQUIRED)
                .order_by(Campaign.discovered_at)
            )
            .scalars()
            .all()
        )
        parked = [(row.id, row.title, row.state_reason or "") for row in rows]

    if not parked:
        print("Nothing is parked for review.")
        return 0

    print(f"{len(parked)} parked at REVIEW_REQUIRED:\n")
    for campaign_id, title, reason in parked:
        print(f"  {campaign_id}  {title[:56]}")
        if reason:
            print(f"      {reason[:100]}")
    print("\nWhat can be released:  python -m cros.cli.review --show <id>")
    return 0


def _show(campaign_id: uuid.UUID) -> int:
    with session_scope() as session:
        campaign = session.get(Campaign, campaign_id)
        if campaign is None:
            raise CrosError(
                "campaign not found", entity_type="campaign", entity_id=str(campaign_id)
            )
        title, state, reason = campaign.title, campaign.state, campaign.state_reason or ""

    print(f"{campaign_id}\n  {title}\n  state: {state}")
    if reason:
        print(f"  why:   {reason}")

    if state != CampaignState.REVIEW_REQUIRED:
        print("\nNot parked, so there is nothing to release.")
        return 0

    findings = _releasable(campaign_id)
    if not findings:
        print(
            "\nNo deterministic ethical finding is releasable here.\n"
            "  This campaign is parked for something else - re-run the gates,\n"
            "  re-parse the brief, or discard it."
        )
        return 0

    print("\nReleasable findings (deterministic, REVIEW_REQUIRED only):")
    for finding in findings:
        print(f"  - {finding}")
    print(f'\n  python -m cros.cli.review --clear {campaign_id} --reason "what you checked"')
    return 0


# =============================================================================
# Releasing
# =============================================================================


def _clear(campaign_id: uuid.UUID, *, reason: str, only: Sequence[str] | None) -> int:
    _wire()
    result = clear_ethical_flag(
        campaign_id,
        reason=reason,
        actor=Actor.human("cli"),
        categories=list(only) if only else None,
    )
    released = ", ".join(result["cleared"])
    print(f"Released for this brief only: {released}")
    print(f"  {campaign_id} is back at {result['state']}.")
    print(
        "\nEvery gate runs again from here, including the model. Advance it with:\n"
        "  python -m cros.cli.score --campaign "
        f"{campaign_id}   (after the gates pass)\n"
        "  or let the worker do it from the Telegram card."
    )
    return 0


def _releasable(campaign_id: uuid.UUID) -> tuple[str, ...]:
    """What could be released, or nothing if the gate is not configured.

    A machine with no model key can still be asked what is parked and why, so
    the missing gate is reported as a line rather than raised: the answer to
    "what can I release" on such a machine is honestly "nothing yet".
    """
    _wire()
    try:
        policy = _require_gate().policy
    except CrosError:
        print("\n  (no ethical gate is configured on this machine, so nothing is releasable)")
        return ()
    with session_scope() as session:
        return clearable_findings(session, campaign_id, policy=policy)


def _wire() -> None:
    """The gate this command reads the policy off, wired from settings.

    Failure is silent and deliberate: ``configure_providers_from_settings``
    returns False on a machine with no model key, and the two commands that do
    not need one - ``--list`` and most of ``--show`` - still work there.
    """
    configure_providers_from_settings()


# =============================================================================
# Arguments
# =============================================================================


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cros.cli.review",
        description="What is parked at REVIEW_REQUIRED, and releasing a deterministic flag.",
    )
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--list", action="store_true", help="every campaign parked for review")
    target.add_argument(
        "--show", type=uuid.UUID, metavar="ID", help="one campaign, and its findings"
    )
    target.add_argument("--clear", type=uuid.UUID, metavar="ID", help="release its findings")
    parser.add_argument(
        "--reason",
        default="",
        help="what you checked. Mandatory with --clear; it is the only record of why.",
    )
    parser.add_argument(
        "--only",
        nargs="+",
        metavar="CATEGORY",
        help="release just these findings, rather than all of the releasable ones",
    )
    return parser


if __name__ == "__main__":  # pragma: no cover - exercised as a subprocess
    raise SystemExit(main())
