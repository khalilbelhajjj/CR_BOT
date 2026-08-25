"""Read campaign briefs out of a Drive folder (SPEC 16.1).

    python -m cros.cli.drive --check    # list the folder, ingest nothing
    python -m cros.cli.drive --poll     # ingest what is readable
    python -m cros.cli.drive --dry-run  # show what would be ingested, and its trust

``--check`` is the one to run first: it exercises the refresh token, names what
is in the folder and says which files CROS will not read, without downloading a
byte or writing a row.

``--dry-run`` downloads the readable files and writes nothing - and because the
grant is read-only, *no* mode here leaves a mark on the folder. That is the
difference from the mailbox, where a poll flags what it consumed: a Drive file
is never touched, and a brief that has already been ingested is recognised
downstream by its content hash instead. Re-running a poll is therefore always
safe, and always free of duplicates.

Polling a folder the operator owns is authorised for the reason polling their
mailbox is: their own storage, their own grant, the vendor's own documented API
(SPEC 6).
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

from cros.campaign.discovery import DriveIngestSource, TrustLevel
from cros.campaign.discovery.drive_source import DriveFile
from cros.core.config import get_settings
from cros.core.errors import CrosError
from cros.infrastructure.drive import GoogleDriveFolder
from cros.infrastructure.workers.discovery_tasks import (
    configure_discovery,
    poll_source_guarded,
)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        folder = _folder()
        source = _source(folder)
        if args.check:
            return _check(folder, source)
        if args.dry_run:
            return _dry_run(source)
        return _poll(source)
    except CrosError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m cros.cli.drive",
        description="Ingest campaign briefs from a Google Drive folder.",
    )
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--check", action="store_true", help="list the folder, ingest nothing")
    action.add_argument("--poll", action="store_true", help="ingest what is in the folder")
    action.add_argument(
        "--dry-run", action="store_true", help="show what would be ingested, writing nothing"
    )
    return parser


def _folder() -> GoogleDriveFolder:
    folder_id, client_id, client_secret, refresh_token = get_settings().require_drive()
    return GoogleDriveFolder(
        folder_id=folder_id,
        client_id=client_id,
        client_secret=client_secret,
        refresh_token=refresh_token,
    )


def _source(folder: GoogleDriveFolder) -> DriveIngestSource:
    settings = get_settings()
    allowed = sorted(settings.drive_allowed_contributors)
    if not allowed:
        print(
            "warning: CROS_DRIVE_ALLOWED_CONTRIBUTORS is empty, so every brief will "
            "arrive quarantined.",
            file=sys.stderr,
        )
    return DriveIngestSource(folder=folder, allowed_contributors=allowed)


def _check(folder: GoogleDriveFolder, source: DriveIngestSource) -> int:
    """List the folder and say what CROS makes of each file, reading no content.

    Deliberately reports the *unreadable* files too. "Nothing was ingested" and
    "everything in the folder is a PDF" look identical from a poll's output, and
    only one of them is a problem the operator can fix.
    """
    settings = get_settings()
    files = list(folder.files())
    print(f"Folder     {settings.drive_folder_id}")
    print(f"Files      {len(files)}")
    print(
        "Allowlist  "
        f"{sorted(settings.drive_allowed_contributors) or '(empty - all quarantined)'}"
    )
    if not files:
        return 0

    print()
    for file in files:
        reason = source.unreadable_reason(file)
        trust, why = source.trust_of(file)
        print(f"{_marker(reason, trust)}{file.name}")
        print(f"    {file.mime_type}  {_owner_of(file)}")
        if reason:
            print(f"    skipped: {reason}")
        else:
            print(f"    {trust}: {why}")
    return 0


def _dry_run(source: DriveIngestSource) -> int:
    campaigns = source.fetch()
    if not campaigns:
        print("Nothing readable in the folder.")
        return 0
    print(f"{len(campaigns)} file(s) would be ingested:\n")
    for campaign in campaigns:
        trust = campaign.metadata.get("trust", "unknown")
        marker = "OK " if trust == TrustLevel.VERIFIED else "?? "
        print(f"{marker}{campaign.title}")
        print(f"    owner {campaign.metadata.get('owner')}  [{trust}]")
        print(f"    {campaign.metadata.get('trust_reason')}")
        print(f"    {len(campaign.raw_brief)} chars, {campaign.metadata.get('mime_type')}")
    return 0


def _poll(source: DriveIngestSource) -> int:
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


def _marker(reason: str | None, trust: str) -> str:
    """Three outcomes, because there are three.

    A file CROS can read is not the same as a file CROS will believe, and
    reporting only the first would put "OK" beside every brief that is about to
    arrive quarantined.
    """
    if reason:
        return "-- "
    return "OK " if trust == TrustLevel.VERIFIED else "?? "


def _owner_of(file: DriveFile) -> str:
    """Who Drive says put the file there, and who last changed it if not them."""
    owner = file.owner or "(no owner - shared drive)"
    if file.last_modifier and file.last_modifier != file.owner:
        return f"{owner}, last changed by {file.last_modifier}"
    return owner


if __name__ == "__main__":  # pragma: no cover - exercised as a subprocess
    raise SystemExit(main())
