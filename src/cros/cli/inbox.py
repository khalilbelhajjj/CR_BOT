"""Read campaign briefs out of the mailbox (SPEC 16.1).

    python -m cros.cli.inbox --check    # connect, count unread, ingest nothing
    python -m cros.cli.inbox --poll     # ingest what is there
    python -m cros.cli.inbox --dry-run  # show what would be ingested, and its trust

``--dry-run`` reads the mailbox and writes nothing - not to the database, and
not to the mailbox either: no message is flagged, so a dry run leaves the inbox
exactly as it found it. It is how to see what an allowlist change would do
before it does it.

Polling a mailbox is the one authorised kind of polling in CROS. It is the
operator's own inbox, reached with the operator's own credentials, over the
protocol it is meant to be read with - which is the opposite of the situation
that makes platform discovery manual (SPEC 6).
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

from cros.campaign.discovery import EmailIngestSource, TrustLevel
from cros.core.config import get_settings
from cros.core.errors import CrosError
from cros.infrastructure.email import ImapMailbox
from cros.infrastructure.workers.discovery_tasks import (
    configure_discovery,
    poll_source_guarded,
)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        source = _source()
        if args.check:
            return _check(source)
        if args.dry_run:
            return _dry_run(source)
        return _poll(source)
    except CrosError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m cros.cli.inbox",
        description="Ingest campaign briefs that arrived by email.",
    )
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--check", action="store_true", help="connect and count, ingest nothing")
    action.add_argument("--poll", action="store_true", help="ingest what is in the mailbox")
    action.add_argument(
        "--dry-run", action="store_true", help="show what would be ingested, writing nothing"
    )
    return parser


def _source() -> EmailIngestSource:
    settings = get_settings()
    host, port, username, password, folder = settings.require_mailbox()
    allowed = sorted(settings.email_allowed_senders)
    if not allowed:
        print(
            "warning: CROS_EMAIL_ALLOWED_SENDERS is empty, so every brief will "
            "arrive quarantined.",
            file=sys.stderr,
        )
    return EmailIngestSource(
        mailbox=ImapMailbox(
            host=host, port=port, username=username, password=password, folder=folder
        ),
        allowed_senders=allowed,
    )


def _check(source: EmailIngestSource) -> int:
    """Connect and count. Nothing is read into a campaign and nothing is flagged."""
    settings = get_settings()
    mailbox = ImapMailbox(
        host=settings.imap_host,
        port=settings.imap_port,
        username=settings.imap_username,
        password=settings.imap_password.get_secret_value(),
        folder=settings.imap_folder,
    )
    unread = list(mailbox.unread())
    print(f"Connected to {settings.imap_host} as {settings.imap_username}")
    print(f"Folder     {settings.imap_folder}")
    print(f"Unread     {len(unread)}")
    print(f"Allowlist  {sorted(settings.email_allowed_senders) or '(empty - all quarantined)'}")
    return 0


def _dry_run(source: EmailIngestSource) -> int:
    campaigns = source.fetch()
    if not campaigns:
        print("Nothing unread.")
        return 0
    print(f"{len(campaigns)} message(s) would be ingested:\n")
    for campaign in campaigns:
        trust = campaign.metadata.get("trust", "unknown")
        marker = "OK " if trust == TrustLevel.VERIFIED else "?? "
        print(f"{marker}{campaign.title}")
        print(f"    from {campaign.metadata.get('from')}  [{trust}]")
        print(f"    {campaign.metadata.get('trust_reason')}")
        print(f"    {len(campaign.raw_brief)} chars, {campaign.metadata.get('body_format')}")
    return 0


def _poll(source: EmailIngestSource) -> int:
    configure_discovery(source)
    result = poll_source_guarded()
    print(
        f"Ingested {len(result['ingested'])}, "
        f"{result['duplicates']} already known, "
        f"{result['failures']} unusable."
    )
    for campaign_id in result["ingested"]:
        print(f"  {campaign_id}")
    if result["ingested"]:
        print("\nAdvance them with: python -m cros.cli.score --all --dry-run")
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised as a subprocess
    raise SystemExit(main())
