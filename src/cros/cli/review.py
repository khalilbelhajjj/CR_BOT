"""Every decision a campaign is waiting on a human for, from a terminal.

    python -m cros.cli.review --list                        # everything waiting
    python -m cros.cli.review --show <campaign-id>          # why this one is
    python -m cros.cli.review --rerun <campaign-id> --reason "..."
    python -m cros.cli.review --clear <campaign-id> --reason "..."
    python -m cros.cli.review --clear <id> --reason "..." --only crypto_assets
    python -m cros.cli.review --approve <campaign-id>       # at RECOMMENDED
    python -m cros.cli.review --joined <campaign-id>        # you signed up
    python -m cros.cli.review --reject <campaign-id>        # terminal

The decisions belong on the dashboard's board, where the operator usually is,
and they are all there. This exists for the same reason ``cli.clips --approve`` does: a
terminal is where you are when something is wrong, and no decision should
require a phone to be reachable.

``--approve``, ``--joined`` and ``--reject`` do not restate any rule. They name
an action from the shipped vocabulary and the transition comes from its own
``ActionSpec`` - the same row a button would have used, with the same target
state, the same audit event and the same recorded reason. Approving carries its
follow-up with it: CROS never joins a campaign, whatever API exists, so an
approval buys a *request* to a human and both transitions are written in one
transaction.

``REVIEW_REQUIRED`` is one state holding campaigns parked for unrelated
reasons - an unpriceable payout, a missing channel, a legal clause nobody could
read, an ethical pattern that matched. ``--list`` says which, because "twelve
campaigns need you" is not an actionable sentence and "three of them are
waiting on a word in a hashtag" is.

``--rerun`` is the ordinary exit, and the commonest: a brief whose parser
could not represent every clause stops here, a human reads the ones it listed,
and decides they do not change what the campaign is worth. Nothing is
overridden - every gate runs again on the same spec and may park it again.

``--clear`` is the other one, the release the state did not have. It names
findings of three kinds, and each is refused unless the gate that produced it
says that kind may be released:

* a **policy category** the denylist matched - ``crypto_assets`` on a brief
  whose only mention of crypto is the brief forbidding the tag;
* ``model_judgement``, the model deferring rather than refusing - "I cannot
  rule this out from the brief alone", which is often the honest answer and is
  a question only somebody who looks at the material can close;
* ``risk:<code>``, a risk factor, and only one is releasable at all:
  ``unparsed_clauses``, whose whole content is that nobody has read something.

Four properties hold across all of them:

* It never releases a ``REJECT``. That lives in ``ethical_policy.yaml``, and a
  per-campaign exception would make the file advisory.
* It never releases a verdict the model did not give. A timeout is not a
  judgement, and overriding one would approve a brief nothing assessed.
* It moves the campaign **back to the first gate, not past the gates**. All of
  them run again, and anything else wrong parks it a second time.
* The reason is **mandatory**. In six months it is the entire record of why
  somebody overrode a gate.

A release is scoped to the brief's hash and the policy version, so editing the
brief or tightening the policy revokes it with nobody having to remember.

The same release is one press away on the board, where the operator usually is.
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

from cros.core.control import ControlAction
from cros.core.domain.enums import CampaignState
from cros.core.domain.events import Actor
from cros.core.domain.rules_spec import RulesSpec
from cros.core.errors import CrosError
from cros.core.ethical import MODEL_JUDGEMENT
from cros.core.risk import RISK_PREFIX
from cros.infrastructure.postgres.campaign_rules import campaign_rules_store
from cros.infrastructure.postgres.models import Campaign
from cros.infrastructure.postgres.session import session_scope
from cros.infrastructure.providers.wiring import configure_providers_from_settings
from cros.infrastructure.workers import pipeline
from cros.infrastructure.workers.campaign_tasks import (
    _require_gate,
    apply_campaign_action,
    clear_findings,
    clearable_findings,
    refetch_brief,
    refetch_parked,
    reparse_brief,
    rerun_gates,
)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)

    try:
        if args.list:
            return _list()
        if args.show:
            return _show(args.show)
        if args.rerun:
            return _rerun(args.rerun, reason=args.reason)
        if args.reparse:
            return _reparse(args.reparse, reason=args.reason)
        if args.refetch:
            return _refetch(args.refetch, reason=args.reason, write=args.write)
        if args.refetch_all:
            return _refetch_pass(
                reason=args.reason, write=args.write, limit=args.limit, host=args.host
            )
        for campaign_id, action in (
            (args.approve, ControlAction.APPROVE),
            (args.joined, ControlAction.JOINED),
            (args.reject, ControlAction.REJECT),
        ):
            if campaign_id:
                return _decide(campaign_id, action)
        return _clear(args.clear, reason=args.reason, only=args.only)
    except CrosError as exc:
        # ``__str__`` already renders the context, remediation included.
        print(f"error: {exc}", file=sys.stderr)
        return 1


# =============================================================================
# Reading
# =============================================================================


#: The states where nothing moves until a person says something. Listed rather
#: than derived from ``pipeline.stops_at``, which also stops at terminal states
#: and at ACTIVE - and an operator asking "what is waiting on me" does not mean
#: "what has finished".
_WAITING_ON_A_HUMAN = (
    CampaignState.REVIEW_REQUIRED,
    CampaignState.RECOMMENDED,
    CampaignState.MANUAL_JOIN_REQUIRED,
)


def _list() -> int:
    with session_scope() as session:
        rows = (
            session.execute(
                select(Campaign)
                .where(Campaign.state.in_(_WAITING_ON_A_HUMAN))
                .order_by(Campaign.discovered_at)
            )
            .scalars()
            .all()
        )
        parked = [(row.id, row.state, row.title, row.state_reason or "") for row in rows]

    if not parked:
        print("Nothing is waiting on you.")
        return 0

    print(f"{len(parked)} waiting on you:\n")
    for campaign_id, state, title, reason in parked:
        print(f"  {campaign_id}  [{state}]  {title[:44]}")
        if reason:
            print(f"      {reason[:100]}")
    print("\nWhy one of them is:  python -m cros.cli.review --show <id>")
    return 0


def _show(campaign_id: uuid.UUID) -> int:
    with session_scope() as session:
        campaign = session.get(Campaign, campaign_id)
        if campaign is None:
            raise CrosError(
                "campaign not found", entity_type="campaign", entity_id=str(campaign_id)
            )
        title, state, reason = campaign.title, campaign.state, campaign.state_reason or ""
        rules_row = campaign_rules_store.current(session, campaign_id)
        spec = None if rules_row is None else campaign_rules_store.spec_of(rules_row)

    print(f"{campaign_id}\n  {title}\n  state: {state}")
    if reason:
        print(f"  why:   {reason}")

    if spec is not None:
        _print_spec_gaps(spec)

    if state != CampaignState.REVIEW_REQUIRED:
        print("\nNot parked, so there is nothing to release.")
        return 0

    findings = _releasable(campaign_id)
    if not findings:
        print(
            "\nNothing here is releasable - this campaign is parked for something\n"
            "no sentence can change. If what it says above is acceptable anyway:\n"
            f'  python -m cros.cli.review --rerun {campaign_id} --reason "what you read"'
        )
        return 0

    print("\nReleasable findings:")
    for finding in findings:
        print(f"  - {finding}    {_explain(finding)}")
    print(f'\n  python -m cros.cli.review --clear {campaign_id} --reason "what you checked"')
    return 0


def _print_spec_gaps(spec: RulesSpec) -> None:
    """The brief's own sentences that the schema has no field for.

    The reason line above says how many there are. A count is not something a
    person can weigh, and this command exists to be where the weighing happens:
    ``--rerun`` means "I read these and they do not change what the campaign is
    worth", which was until now a claim about text nothing had shown anybody.

    Unclipped: these are quoted for a decision and a terminal is where the room
    is. The warnings follow because they are the other half of the same answer -
    a clause the parser did map but was unsure of is not what parked the
    campaign, and is exactly what somebody releasing it wants to have seen.
    """
    if spec.unparsed_clauses:
        print(f"\n{len(spec.unparsed_clauses)} clause(s) not mapped onto the spec.")
        print("Nothing in CROS enforces these. They are the brief's own words:")
        for clause in spec.unparsed_clauses:
            print(f"  - {' '.join(clause.split())}")

    if spec.parser_warnings:
        print(f"\n{len(spec.parser_warnings)} thing(s) the parser mapped and was unsure of:")
        for warning in spec.parser_warnings:
            print(f"  - {' '.join(warning.split())}")


# =============================================================================
# Releasing
# =============================================================================


def _rerun(campaign_id: uuid.UUID, *, reason: str) -> int:
    _wire()
    result = rerun_gates(campaign_id, reason=reason, actor=Actor.human("cli"))
    print(f"{campaign_id} is back at {result['state']}; every gate runs again.")
    _advance(campaign_id)
    return 0


def _reparse(campaign_id: uuid.UUID, *, reason: str) -> int:
    """Send the brief back to the parser and walk it from there.

    The card does not offer this - it holds the two decisions and nothing else -
    so this is how a spec gets read again. It is also the pass every campaign
    parsed before 2026-09-25 needs: the parse cache is keyed on the parser
    version, both of which moved that day.

    **Idempotent at DEDUPED, which is what makes the backlog pass resumable.**
    A walk that stops inside the parse - ollama unreachable for one campaign, a
    step refused - leaves the campaign at ``DEDUPED``, which is precisely where
    this action was taking it. ``reparse_brief`` refuses it there, correctly:
    its transition is ``REVIEW_REQUIRED -> DEDUPED`` and there is no such edge
    to take. But the refusal read as "this campaign cannot be re-parsed", so
    ``scripts/reparse_backlog.sh``, whose list is ``REVIEW_REQUIRED`` only,
    could not retry its own casualties: one stall dropped a campaign out of
    every future run of the pass and left it to the sweeper's four-row window.
    The transition has already happened; resuming the walk is the whole of what
    is left to do.

    A campaign that reached ``DEDUPED`` *moments* ago may be one something else
    is walking right now, and this would walk it a second time - five more
    calls to the local model, and the loser of the race stopping on a
    transition whose ``expected_from`` no longer holds. Nothing is corrupted by
    it, but it is ten minutes wasted, which is why the pass only picks up a
    ``DEDUPED`` campaign that has sat there long enough to be abandoned rather
    than in flight.
    """
    _wire()
    if pipeline.current_state(campaign_id) == CampaignState.DEDUPED.value:
        # No transition, so no reason is recorded: nothing here is a decision a
        # human made that the interrupted walk's own reason did not already say.
        print(f"{campaign_id} is already at DEDUPED; the walk a stall left there is resumed.")
        return _advance(campaign_id)

    result = reparse_brief(campaign_id, reason=reason, actor=Actor.human("cli"))
    print(f"{campaign_id} is back at {result['state']}; the brief is read again.")
    _advance(campaign_id)
    return 0


def _refetch(campaign_id: uuid.UUID, *, reason: str, write: bool) -> int:
    """Read the campaign's page again, and say what that would change.

    Dry unless ``--write`` is given, because this replaces the record of what a
    platform said. What it fixes is the gap ``--reparse`` cannot reach: the
    parser runs off the stored brief, so an extraction fix never reaches a
    campaign already on file.
    """
    _wire()
    result = refetch_brief(campaign_id, reason=reason, actor=Actor.human("cli"), write=write)
    outcome = result["outcome"]

    if outcome in ("would_change", "refetched"):
        # The material count is named even when it is zero. "0 materials" is a
        # fact about the page - this campaign links no folder - and leaving the
        # line out would make it indistinguishable from a version of this
        # command that never looked.
        found = int(result.get("materials", 0))
        materials = f"{found} reference material link(s)"
        if outcome == "would_change":
            print(
                f"{campaign_id} would change: {result['was_chars']} -> {result['now_chars']} "
                f"characters ({result['removed_chars']} removed), {materials}. "
                f"Nothing was written - pass --write to store it."
            )
            return 0
        print(
            f"{campaign_id} re-read: {result['was_chars']} -> {result['now_chars']} "
            f"characters ({result['removed_chars']} removed), {materials}, "
            f"now at {result['reparse']}."
        )
        _advance(campaign_id)
        return 0
    if outcome == "unchanged":
        print(f"{campaign_id}: the page reads exactly as the brief on file ({result['chars']}).")
        return 0
    if outcome == "collides_with":
        # Not an error: two pages that read alike once their furniture is gone is
        # a real thing about the platform, and the operator is the one to rule on
        # it. Named rather than hidden behind a constraint violation.
        print(
            f"{campaign_id}: the re-read brief is identical to campaign "
            f"{result['detail']}, whose content hash it would take. Nothing written.",
            file=sys.stderr,
        )
        return 1

    detail = result.get("detail") or result.get("chars")
    print(f"{campaign_id}: {outcome} ({detail}). Nothing written.", file=sys.stderr)
    return 1


def _refetch_pass(*, reason: str, write: bool, limit: int, host: str) -> int:
    """Every parked campaign's page, read again in one process.

    One process is the requirement rather than a convenience: the rate a grant
    promises is kept by a budget living on one reader, so a shell loop calling
    ``--refetch`` per campaign would start a fresh budget each time and keep no
    promise at all. See :func:`refetch_parked`.
    """
    _wire()
    summary = refetch_parked(
        reason=reason,
        actor=Actor.human("cli"),
        write=write,
        limit=limit,
        host=host,
    )
    outcomes = summary["outcomes"]
    print(f"{summary['considered']} parked campaign(s) with a page:")
    for outcome in sorted(outcomes):
        print(f"  {outcome:16} {outcomes[outcome]}")
    if summary["removed_chars"]:
        verb = "removed" if write else "would remove"
        print(f"  {verb} {summary['removed_chars']} characters in total")
    if summary.get("materials"):
        verb = "captured" if write else "would capture"
        print(f"  {verb} {summary['materials']} reference material link(s)")
    if not write:
        print("Nothing was written - pass --write to store it.")
    return 0


def _advance(campaign_id: uuid.UUID) -> int:
    """Walk it from where the release left it, and say where it stopped.

    Run here rather than queued: somebody at a terminal asked for this and is
    waiting to see what happened, and the walk carries its own errors rather
    than raising them.
    """
    walk = pipeline.advance(campaign_id)
    print(f"  {walk.summary()}")
    return 0


def _clear(campaign_id: uuid.UUID, *, reason: str, only: Sequence[str] | None) -> int:
    _wire()
    result = clear_findings(
        campaign_id,
        reason=reason,
        actor=Actor.human("cli"),
        categories=list(only) if only else None,
    )
    released = ", ".join(result["cleared"])
    print(f"Released for this brief only: {released}")
    print(f"  {campaign_id} is back at {result['state']}; every gate runs again.")
    return _advance(campaign_id)


def _decide(campaign_id: uuid.UUID, action: ControlAction) -> int:
    """Take one declared decision, and say where the campaign ended up."""
    _wire()
    result = apply_campaign_action(campaign_id, action, actor=Actor.human("cli"))
    print(f"{result['action']}: {campaign_id} is now {result['state']}.")
    if result["state"] == CampaignState.MANUAL_JOIN_REQUIRED.value:
        print(
            "\n  CROS does not join campaigns, whatever API exists (SPEC 3.1).\n"
            "  Sign up yourself, then:\n"
            f"    python -m cros.cli.review --joined {campaign_id}"
        )
    return 0


def _explain(finding: str) -> str:
    """One clause saying what kind of thing this is, so a list of ids reads.

    An operator deciding at 2am should not have to know that a bare id is a
    policy category while ``risk:`` is a factor and ``model_judgement`` is the
    model declining to conclude - the three are released for very different
    reasons and the line has room to say so.
    """
    if finding.startswith(RISK_PREFIX):
        return "- a risk factor: something nobody had read"
    if finding == MODEL_JUDGEMENT:
        return "- the model deferred rather than refused"
    return "- a policy pattern matched the brief"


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
        description="Every decision a campaign is waiting on a human for.",
    )
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--list", action="store_true", help="every campaign parked for review")
    target.add_argument(
        "--show", type=uuid.UUID, metavar="ID", help="one campaign, and its findings"
    )
    target.add_argument(
        "--rerun",
        type=uuid.UUID,
        metavar="ID",
        help="run every gate again, releasing nothing",
    )
    target.add_argument(
        "--reparse",
        type=uuid.UUID,
        metavar="ID",
        help="read the brief again from scratch, before any gate",
    )
    target.add_argument(
        "--refetch",
        type=uuid.UUID,
        metavar="ID",
        help=(
            "read the campaign's page again and replace the brief on file with it; "
            "dry unless --write"
        ),
    )
    target.add_argument(
        "--refetch-all",
        action="store_true",
        help=(
            "read every parked campaign's page again, in one process so the "
            "promised rate is kept across the pass; dry unless --write"
        ),
    )
    target.add_argument("--clear", type=uuid.UUID, metavar="ID", help="release its findings")
    target.add_argument(
        "--approve", type=uuid.UUID, metavar="ID", help="approve a RECOMMENDED campaign"
    )
    target.add_argument(
        "--joined", type=uuid.UUID, metavar="ID", help="you signed up; the campaign is live"
    )
    target.add_argument(
        "--reject", type=uuid.UUID, metavar="ID", help="refuse a RECOMMENDED campaign (terminal)"
    )
    parser.add_argument(
        "--reason",
        default="",
        help=(
            "what you checked. Mandatory with --rerun, --reparse, --refetch and "
            "--clear; "
            "it is the only record of why."
        ),
    )
    parser.add_argument(
        "--host",
        default="",
        help="with --refetch-all, only campaigns whose page is on this host",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="with --refetch-all, stop after this many campaigns. 0 is all of them.",
    )
    parser.add_argument(
        "--write",
        action="store_true",
        help=(
            "with --refetch, actually store the re-read brief. Without it nothing "
            "is written and the change is only described."
        ),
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
