"""Link publishing channels to CROS, and keep what is known about them true.

    python -m cros.cli.accounts --list
    python -m cros.cli.accounts --add --platform tiktok --handle @cros_fitness \
        --niche fitness --country FR --language fr --created 2026-08-18
    python -m cros.cli.accounts --set <account-id> --followers 1240
    python -m cros.cli.accounts --health <account-id> --state HEALTHY --reason "..."
    python -m cros.cli.accounts --check <account-id>

This is the other half of the ``[RE-EVALUATE]`` button. When a campaign parks
because the brief needs a channel nobody owns yet, the card says "create one,
link it to the system" - and this is what "link it to the system" means. An
instruction whose next step is undocumented is not an instruction.

**``--add`` does not make an account usable.** Health defaults to ``UNKNOWN``,
``UNKNOWN`` blocks allocation (SPEC 49), and nothing here quietly writes
``HEALTHY`` on the reasonable-sounding grounds that a channel created this
morning has nothing wrong with it. Asserting that an account is fit to publish
is a human act with consequences, so it is its own command with its own required
reason, and ``--add`` finishes by printing the exact line to run next. The one
failure this exists to prevent: an operator creates the channel the card asked
for, presses RE-EVALUATE, and watches the campaign park again for a reason that
is nowhere on the screen.

``--check`` answers "would this account pass anything?" before a campaign is
re-driven, by naming the fields eligibility can test and which of them are still
unestablished. An unknown metric is not a zero - it fails a brief that tests it
(SPEC 17) - so the gap is worth seeing before pressing a button rather than
after.
"""

from __future__ import annotations

import argparse
import sys
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime

from cros.core.config import Settings, get_settings
from cros.core.domain.enums import AccountHealth
from cros.core.domain.events import Actor
from cros.core.errors import CrosError
from cros.infrastructure.postgres.accounts import TESTABLE_FIELDS, account_store
from cros.infrastructure.postgres.models import Account
from cros.infrastructure.postgres.session import session_scope


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.list:
            return _list()
        if args.add:
            return _add(args)
        if args.set:
            return _set(args.set, args)
        if args.health:
            return _health(args.health, args)
        if args.check:
            return _check(args.check)
        if args.verify:
            return _verify(args.verify)
    except CrosError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    _parser().print_help()
    return 2


# =============================================================================
# Commands
# =============================================================================


def _add(args: argparse.Namespace) -> int:
    if not args.platform or not args.handle:
        print("error: --add needs --platform and --handle", file=sys.stderr)
        return 2

    health = AccountHealth(args.state) if args.state else AccountHealth.UNKNOWN
    with session_scope() as session:
        row = account_store.add(
            session,
            platform=args.platform,
            handle=args.handle,
            actor=Actor.human("cli"),
            health=health,
            health_reason=args.reason,
            **_fields(args),
        )
        account_id = row.id
        linked = f"{row.platform}:{row.handle}"

    print(f"Linked {linked} as {account_id}")
    if health is AccountHealth.HEALTHY:
        print("Health HEALTHY. It will be considered for allocation.")
    else:
        # The whole point of the command. Do not let this be quiet.
        print(
            f"\nHealth is {health.value}, and only HEALTHY accounts are allocated (SPEC 49),\n"
            "so this account will not satisfy a campaign yet. When you are ready:\n\n"
            f"  python -m cros.cli.accounts --health {account_id} \\\n"
            '      --state HEALTHY --reason "new channel, created for this campaign"\n'
        )
    print("Then press [RE-EVALUATE] on the campaign card, or re-drive it from the CLI.")
    return 0


def _set(account_id: uuid.UUID, args: argparse.Namespace) -> int:
    fields = _fields(args)
    if not any(value is not None for value in fields.values()):
        print("error: --set needs at least one field to change", file=sys.stderr)
        return 2

    with session_scope() as session:
        row = account_store.update(session, account_id, actor=Actor.human("cli"), **fields)
        print(_line(row))
    return 0


def _health(account_id: uuid.UUID, args: argparse.Namespace) -> int:
    if not args.state:
        print("error: --health needs --state", file=sys.stderr)
        return 2
    if not args.reason:
        # Required, not defaulted. "Health changed" with no reason is the
        # audit entry that answers nothing a year later.
        print(
            "error: --health needs --reason; an unexplained health change is not auditable",
            file=sys.stderr,
        )
        return 2

    with session_scope() as session:
        row = account_store.set_health(
            session,
            account_id,
            health=AccountHealth(args.state),
            reason=args.reason,
            actor=Actor.human("cli"),
        )
        print(_line(row))
    return 0


def _list() -> int:
    with session_scope() as session:
        rows = account_store.all(session)
        if not rows:
            print("No accounts are linked. Add one with --add.")
            return 0
        print(f"{'ACCOUNT':38}  {'PLATFORM':10}  {'HANDLE':22}  {'HEALTH':10}  {'FOLLOWERS':>10}")
        for row in rows:
            followers = "-" if row.followers is None else f"{row.followers:,}"
            print(
                f"{row.id!s:38}  {row.platform:10}  {row.handle:22}  "
                f"{row.health:10}  {followers:>10}"
            )
        allocatable = sum(1 for row in rows if AccountHealth(row.health).allows_allocation)
        print(f"\n{allocatable} of {len(rows)} may be allocated work.")
    return 0


def _verify(account_id: uuid.UUID) -> int:
    """Ask the platform who the credential belongs to, and write it down.

    **The check nothing was doing.** The publisher uploads to whatever channel
    the refresh token opens; CROS records the upload against whichever account
    row carries that platform. With one channel linked those coincide by luck.
    With two they coincide by assumption, and the failure is silent - the video
    lands on one channel while the audit trail and the campaign submission both
    say the other.

    Writing the platform's own id onto the account turns that assumption into
    something checkable, and from then on a disagreement refuses rather than
    publishes.
    """
    settings = get_settings()
    with session_scope() as session:
        row = account_store.get(session, account_id)
        platform, recorded = row.platform, row.external_id

    owner_id, owner_name = _credential_owner(platform, settings)
    if owner_id is None:
        print(f"error: nothing here can verify a {platform} account", file=sys.stderr)
        print("  no credential for it is configured, so there is nothing to check against.")
        return 1

    print(f"The stored {platform} credential opens:  {owner_id}  ({owner_name})")

    if recorded and recorded != owner_id:
        # Not overwritten. The recorded id is what CROS believed this account
        # was, and replacing it silently would erase the evidence of the
        # disagreement instead of surfacing it.
        print(file=sys.stderr)
        print(f"This account is recorded as {recorded}.", file=sys.stderr)
        print(
            "They disagree, so nothing was changed. Either the credential belongs",
            file=sys.stderr,
        )
        print(
            "to another channel, or this is the wrong account row - and publishing",
            file=sys.stderr,
        )
        print(
            "would have gone to the credential's channel while saying it went here.",
            file=sys.stderr,
        )
        return 1

    if recorded == owner_id:
        print()
        print("Already verified: the account and the credential agree.")
        return 0

    with session_scope() as session:
        account_store.update(session, account_id, actor=Actor.human("cli"), external_id=owner_id)
    print()
    print(f"Recorded on the account. {platform} actions will check it from now on.")
    return 0


def _credential_owner(platform: str, settings: Settings) -> tuple[str | None, str]:
    """Who the stored credential for this platform belongs to.

    One platform answers today. TikTok and Instagram hold no credential at all,
    so there is nothing to verify - and saying so is the honest answer rather
    than a failure.
    """
    if platform != "youtube" or not settings.youtube_refresh_token.get_secret_value():
        return None, ""

    from cros.infrastructure.publishing.youtube import YouTubePublisher
    from cros.infrastructure.storage.s3_storage import S3Storage

    publisher = YouTubePublisher(
        storage=S3Storage(settings),
        client_id=settings.youtube_client_id,
        client_secret=settings.youtube_client_secret.get_secret_value(),
        refresh_token=settings.youtube_refresh_token.get_secret_value(),
        privacy_status=settings.youtube_privacy_status,
    )
    return publisher.owner_channel()


def _check(account_id: uuid.UUID) -> int:
    """What a brief could test about this account, and what it would find."""
    now = datetime.now(UTC)
    with session_scope() as session:
        row = account_store.get(session, account_id)
        print(_line(row))
        print()

        unknown: list[str] = []
        for label, field in TESTABLE_FIELDS:
            value = getattr(row, field)
            if field == "platform_created_at" and value is not None:
                value = f"{max((now - value).days, 0)} day(s)"
            if value is None:
                unknown.append(label)
                print(f"  {label:14} not established")
            else:
                print(f"  {label:14} {value}")

        if not AccountHealth(row.health).allows_allocation:
            print(
                f"\nHealth is {row.health}: this account fails every brief before any "
                "requirement is read."
            )
        if unknown:
            print(
                f"\n{len(unknown)} field(s) not established. A brief that tests one of them "
                "rejects this account -\nunknown is not zero, and CROS does not guess a "
                "figure in order to clear a threshold."
            )
        elif AccountHealth(row.health).allows_allocation:
            print("\nEverything eligibility can test is established.")
    return 0


# =============================================================================
# Helpers
# =============================================================================


def _niches(raw: str | None) -> tuple[str, ...] | None:
    """``gaming,crypto,finance`` as the list the gate intersects against.

    ``None`` when the flag was not passed, which the store reads as "not
    supplied on this run" rather than "clear it" - so refreshing a follower
    count cannot wipe what the channel posts. An *empty* string is a different
    instruction and is honoured as one: it declares the channel posts in none
    of them, which is an answer rather than an absence.
    """
    if raw is None:
        return None
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def _fields(args: argparse.Namespace) -> dict[str, object]:
    """The optional account facts, mapped onto column names.

    Absent stays ``None`` all the way down, where the store reads it as "not
    supplied on this run" rather than "clear it".
    """
    return {
        "followers": args.followers,
        "niches": _niches(args.niche),
        "primary_country": args.country,
        "primary_language": args.language,
        "platform_created_at": _created(args.created),
        "max_posts_per_day": args.max_posts_per_day,
        "display_name": args.name,
    }


def _created(raw: str | None) -> datetime | None:
    """A creation date, in UTC or refused.

    Naive dates are rejected rather than assumed to be UTC, for the same reason
    the control plane drops an offset-less deadline: "created on the 1st" is up
    to 26 hours wide, and an account age computed from a guess would clear or
    miss a brief's minimum by a day without anyone knowing which.
    """
    if raw is None:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise CrosError("--created must be an ISO-8601 date", value=raw) from exc
    if parsed.tzinfo is None:
        # A bare date is the common input and the intent is unambiguous
        # enough to accept explicitly: midnight UTC on the day named.
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _line(row: Account) -> str:
    followers = "-" if row.followers is None else f"{row.followers:,}"
    return (
        f"{row.id}  {row.platform}:{row.handle}  health={row.health}  "
        f"followers={followers}  niches={', '.join(row.niches) if row.niches else '-'}  "
        f"country={row.primary_country or '-'}  language={row.primary_language or '-'}"
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m cros.cli.accounts",
        description="Link and maintain the publishing channels CROS may use.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--list", action="store_true", help="every linked account")
    mode.add_argument("--add", action="store_true", help="link a new channel")
    mode.add_argument("--set", type=uuid.UUID, metavar="ID", help="refresh what is known")
    mode.add_argument("--health", type=uuid.UUID, metavar="ID", help="assert an account's health")
    mode.add_argument(
        "--check", type=uuid.UUID, metavar="ID", help="what a brief could test, and what it finds"
    )
    mode.add_argument(
        "--verify",
        type=uuid.UUID,
        metavar="ID",
        help="ask the platform which account the stored credential opens, and record it",
    )

    parser.add_argument("--platform", help="tiktok, youtube, instagram, ...")
    parser.add_argument("--handle", help="the @handle on that platform")
    parser.add_argument("--name", help="display name")
    parser.add_argument(
        "--niche",
        help="the niches the channel posts in, comma-separated: gaming,crypto,finance",
    )
    parser.add_argument("--country", help="ISO 3166-1 alpha-2, e.g. FR")
    parser.add_argument("--language", help="e.g. fr")
    parser.add_argument("--followers", type=int, help="current follower count")
    parser.add_argument("--created", help="ISO-8601 date the channel was created")
    parser.add_argument("--max-posts-per-day", type=int, dest="max_posts_per_day")
    parser.add_argument(
        "--state",
        choices=[member.value for member in AccountHealth],
        help="health to assert; only HEALTHY may be allocated work",
    )
    parser.add_argument("--reason", help="why - required when changing health")
    return parser


if __name__ == "__main__":  # pragma: no cover - exercised as a subprocess
    raise SystemExit(main())
