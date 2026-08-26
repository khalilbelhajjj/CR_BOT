"""Grant CROS read access to Drive, and read campaign briefs out of a folder.

    python -m cros.cli.drive --authorize  # one-time: consent, and print the token
    python -m cros.cli.drive --check      # list the folder, ingest nothing
    python -m cros.cli.drive --poll       # ingest what is readable
    python -m cros.cli.drive --dry-run    # show what would be ingested, and its trust

``--authorize`` is the one that comes first, and it is the only one that is not
about the briefs folder. The grant it produces is what *every* Drive read uses:
the folder poll below, and equally ``cros.cli.assets --drive`` and the bot's
``/drive``, which take source footage out of a link somebody shared. Those need
no folder at all, which is why the grant and the folder are configured
separately.

The scope asked for is ``drive.readonly`` and nothing else. CROS can read what
the signed-in account can already read, and can never write, rename or delete
anything - a campaign's source folder is somebody else's property, and the
grant is narrow enough that no mistake in this codebase can damage it.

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
from cros.core.errors import ConfigurationError, CrosError
from cros.infrastructure.drive import GoogleDriveFolder
from cros.infrastructure.drive.google_drive import SCOPE
from cros.infrastructure.drive.links import parse_drive_link
from cros.infrastructure.google.consent import announce, grant
from cros.infrastructure.workers.discovery_tasks import (
    configure_discovery,
    poll_source_guarded,
)
from cros.infrastructure.workers.tasks import ingest_campaign


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        # Before ``_folder()``, which needs the grant this is here to produce.
        if args.authorize:
            return _authorize()
        # Also before it, and for the reason ``--authorize`` is: a brief named
        # by link says which document to read, so demanding a folder to poll
        # would be demanding a setting this command has no use for.
        if args.brief:
            return _brief(args.brief)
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
    action.add_argument(
        "--authorize", action="store_true", help="consent in a browser, print the refresh token"
    )
    action.add_argument(
        "--brief", metavar="LINK", help="ingest one brief from a Drive document link"
    )
    action.add_argument("--check", action="store_true", help="list the folder, ingest nothing")
    action.add_argument("--poll", action="store_true", help="ingest what is in the folder")
    action.add_argument(
        "--dry-run", action="store_true", help="show what would be ingested, writing nothing"
    )
    return parser


def _authorize() -> int:
    """Consent once, in a browser, and print what to paste into ``.env``.

    Deliberately does not touch the briefs folder: an operator whose only use
    for Drive is pulling footage out of a shared link should not have to
    nominate a folder they will never poll.
    """
    settings = get_settings()
    client_id = settings.drive_client_id
    client_secret = settings.drive_client_secret.get_secret_value()
    if not (client_id and client_secret):
        raise ConfigurationError(
            "The Drive OAuth client is not configured",
            remediation=(
                "in Google Cloud, enable the Google Drive API and create an OAuth "
                "client of type 'Desktop app', then set CROS_DRIVE_CLIENT_ID and "
                "CROS_DRIVE_CLIENT_SECRET; the YouTube client works here too if it "
                "is in the same project"
            ),
        )

    refresh = grant(
        client_id=client_id,
        client_secret=client_secret,
        scopes=(SCOPE,),
        sign_in_as=(
            "Sign in as the account that can already open the files you want CROS "
            "to read. Access is read-only: nothing can be written or deleted."
        ),
    )
    announce("CROS_DRIVE_REFRESH_TOKEN", refresh)
    return 0


def _brief(link: str) -> int:
    """Read one Drive document and ingest it as a campaign.

    **The folder was never where most briefs are.** A content-reward platform
    puts its rules in one Doc and links it from the campaign page; the operator
    reading that page has a URL. Before this, the only ways in were a folder
    they had curated by hand, a mailbox, or pasting the text into Telegram -
    and the first of those meant filing a shortcut before anything could be
    read. This is the brief-shaped twin of ``cli.assets --drive``, which
    already took *footage* from a link for exactly the same reason.

    The same rules apply as in a poll - type, size cap, trust - because the
    same source object decides them. What differs is that a refusal is raised
    rather than logged and skipped: the operator named this file, so silence
    would be the wrong answer.
    """
    parsed = parse_drive_link(link)
    if parsed.is_folder:
        raise CrosError(
            "That link points at a folder, not a document",
            remediation=(
                "a brief is one document; to poll a folder of briefs set "
                "CROS_DRIVE_FOLDER_ID and use --poll, and to take footage out of a "
                "folder use: python -m cros.cli.assets --drive <link>"
            ),
        )

    client_id, client_secret, refresh_token = get_settings().require_drive_grant()
    folder = GoogleDriveFolder(
        # No folder is involved: the link says which document to read. See
        # ``GoogleDriveFolder.files``, which is the only method that minds.
        folder_id="",
        client_id=client_id,
        client_secret=client_secret,
        refresh_token=refresh_token,
    )
    source = _source(folder)

    file = folder.file_by_id(parsed.id)
    campaign = source.campaign_of(file)
    result = ingest_campaign(
        source=campaign.source,
        external_id=campaign.external_id,
        title=campaign.title,
        raw_brief=campaign.raw_brief,
        url=campaign.url,
        advertiser=campaign.advertiser,
        extra=dict(campaign.metadata),
    )

    trust = campaign.metadata.get("trust", "")
    print(f"{_marker(None, trust)}{campaign.title}")
    print(f"    {file.mime_type}  {_owner_of(file)}")
    print(f"    {len(campaign.raw_brief)} chars, {trust}")
    if result["created"]:
        print(f"\nIngested {result['campaign_id']}")
    else:
        # Not a failure and worth saying plainly: the brief is claimed on the
        # hash of its own text, so re-reading an unchanged document finds the
        # campaign that is already there rather than making a second one.
        print(f"\nAlready known: {result['campaign_id']} carries this exact text.")
    return 0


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
    trust_folder = settings.drive_trust_folder_contents
    if not allowed and not trust_folder:
        print(
            "warning: CROS_DRIVE_ALLOWED_CONTRIBUTORS is empty, so every brief will "
            "arrive quarantined.",
            file=sys.stderr,
        )
    return DriveIngestSource(
        folder=folder,
        allowed_contributors=allowed,
        trust_folder_contents=trust_folder,
    )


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
    if settings.drive_trust_folder_contents:
        # Printing the allowlist here would be worse than printing nothing: it
        # is still configured, it is no longer consulted, and an operator
        # reading it would draw exactly the wrong conclusion about why a file
        # came back verified.
        print("Trust      everything in this folder (CROS_DRIVE_TRUST_FOLDER_CONTENTS)")
    else:
        print(
            f"Allowlist  "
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
        if file.via_shortcut:
            # Where the owner column stops being self-explanatory: the file is
            # not in the folder, a pointer to it is, and the owner shown is the
            # owner of a document somewhere else in somebody else's Drive.
            print(f"    reached through the shortcut {file.via_shortcut!r}")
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
