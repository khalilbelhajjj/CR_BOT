"""Move platform credentials out of the plaintext file and into the database.

    python -m cros.cli.credentials --status
    python -m cros.cli.credentials --import --account <account-id>
    python -m cros.cli.credentials --revoke <account-id>

``CredentialCipher`` and ``account_credentials`` were written at M0 and wired to
nothing for a year: every real token lived in plaintext in ``.env``, so the
encryption-at-rest control existed in the repository and protected exactly
nothing. This is how an install stops being that.

**What ``--import`` does, in one sentence:** it reads the Google grant out of
the environment, encrypts it under ``CROS_CREDENTIAL_ENCRYPTION_KEY``, and
writes it against one account. Afterwards the plaintext values in ``.env`` can
be blanked and publishing goes on working, which is the whole point - and
``--status`` is how to check that before deleting anything, rather than after.

**It does not blank ``.env`` itself.** Editing the file the containers are
reading, from a process that is not one of them, is how a stack ends up half
configured; and a destructive edit to a secrets file should be a person's
keystroke. The command prints exactly which lines to clear.
"""

from __future__ import annotations

import argparse
import sys
import uuid
from collections.abc import Sequence

from cros.core.domain.enums import CredentialState
from cros.core.errors import ConfigurationError, CrosError
from cros.infrastructure.postgres.credentials import credential_store
from cros.infrastructure.postgres.models import Account
from cros.infrastructure.postgres.session import session_scope
from cros.infrastructure.providers.grants import (
    GOOGLE_PROVIDER,
    INSTAGRAM_PROVIDER,
    TIKTOK_PROVIDER,
    google_grant,
)

#: The `.env` lines `--import` makes redundant, named so the operator does not
#: have to work out which of them the grant came from.
_PLAINTEXT_KEYS = (
    "CROS_YOUTUBE_CLIENT_SECRET",
    "CROS_YOUTUBE_REFRESH_TOKEN",
    "CROS_DRIVE_CLIENT_SECRET",
    "CROS_DRIVE_REFRESH_TOKEN",
)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m cros.cli.credentials",
        description="Store platform credentials encrypted, instead of in .env.",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="what is on file, under which key, and where each grant is being read from",
    )
    parser.add_argument(
        "--import",
        dest="do_import",
        action="store_true",
        help="encrypt the environment's Google grant against an account",
    )
    parser.add_argument("--account", help="account id to store the grant against")
    parser.add_argument(
        "--purpose",
        choices=("youtube", "drive"),
        default="youtube",
        help="which environment block seeds the import (default: youtube)",
    )
    parser.add_argument(
        "--revoke",
        metavar="ACCOUNT_ID",
        help="mark an account's credential REVOKED, keeping the row as a record",
    )
    parser.add_argument(
        "--link",
        metavar="ACCOUNT_ID",
        help=(
            "store an Instagram or TikTok credential against one account. This is "
            "what makes a second account on a platform possible: .env holds one "
            "grant per platform by construction, and a credential belongs to an "
            "account"
        ),
    )
    parser.add_argument(
        "--provider",
        choices=("instagram", "tiktok"),
        help="which credential --link is storing",
    )
    parser.add_argument("--token", help="instagram: the long-lived access token")
    parser.add_argument("--user-id", dest="user_id", help="instagram: the account it posts as")
    parser.add_argument("--client-key", dest="client_key", help="tiktok: the app's client key")
    parser.add_argument(
        "--client-secret", dest="client_secret", help="tiktok: the app's client secret"
    )
    parser.add_argument(
        "--refresh-token",
        dest="refresh_token",
        help="tiktok: the refresh token. It ROTATES, which is why it is stored here",
    )
    args = parser.parse_args(argv)

    if args.do_import:
        return _do_import(args.account, args.purpose)
    if args.link:
        return _do_link(args)
    if args.revoke:
        return _do_revoke(args.revoke)
    return _do_status()


def _do_link(args: argparse.Namespace) -> int:
    """Store one account's Instagram or TikTok credential, encrypted.

    Separate from ``--import``, which lifts a *Google* grant out of the
    environment. There is nothing to lift here: a second Instagram account's
    token never passes through ``.env``, because ``.env`` has one line for the
    platform and this is the second account on it.
    """
    if not args.provider:
        print("--link needs --provider instagram|tiktok.", file=sys.stderr)
        return 2

    try:
        account_id = uuid.UUID(args.link)
    except ValueError:
        print(f"{args.link!r} is not an account id.", file=sys.stderr)
        print("  python -m cros.cli.accounts --list", file=sys.stderr)
        return 2

    if args.provider == "instagram":
        if not (args.token and args.user_id):
            print("instagram needs --token and --user-id.", file=sys.stderr)
            print(
                "  The user id is the Instagram professional account the token posts as; "
                "a token cannot say which account it opens and CROS will not guess.",
                file=sys.stderr,
            )
            return 2
        provider = INSTAGRAM_PROVIDER
        payload: dict[str, object] = {"access_token": args.token, "user_id": args.user_id}
    else:
        if not (args.client_key and args.client_secret and args.refresh_token):
            print(
                "tiktok needs --client-key, --client-secret and --refresh-token.",
                file=sys.stderr,
            )
            return 2
        provider = TIKTOK_PROVIDER
        payload = {
            "client_key": args.client_key,
            "client_secret": args.client_secret,
            "refresh_token": args.refresh_token,
        }

    with session_scope() as session:
        account = session.get(Account, account_id)
        if account is None:
            print(f"No account {account_id}.", file=sys.stderr)
            print("  python -m cros.cli.accounts --list", file=sys.stderr)
            return 1
        if account.platform != args.provider:
            # Refused rather than stored: a TikTok token on an Instagram account
            # would wire a publisher that posts somewhere nobody named.
            print(
                f"That account is on {account.platform}, not {args.provider}.",
                file=sys.stderr,
            )
            return 2
        credential_store.put(session, account_id, provider, payload)
        handle = account.handle

    print(f"Stored a {args.provider} credential for {handle}.")
    print()
    print("It takes effect the next time the worker and the control plane start.")
    if args.provider == "tiktok":
        print(
            "TikTok rotates this refresh token on every refresh; CROS writes the new "
            "value back here, which is why it belongs in a row and not in .env."
        )
    return 0


def _do_status() -> int:
    from sqlalchemy import select

    with session_scope() as session:
        accounts = list(session.execute(select(Account)).scalars())
        fingerprints = credential_store.fingerprints(session)

        print("Accounts and their stored credentials")
        print("-" * 62)
        stored_any = False
        for account in accounts:
            try:
                grant = credential_store.get(session, account.id, GOOGLE_PROVIDER)
            except CrosError as exc:
                print(f"  {account.platform:10} {account.handle:24} UNDECRYPTABLE: {exc}")
                stored_any = True
                continue
            if grant is None:
                print(f"  {account.platform:10} {account.handle:24} (nothing on file)")
                continue
            stored_any = True
            print(
                f"  {account.platform:10} {account.handle:24} "
                f"{grant.state.value:8} key {grant.key_fingerprint}"
            )

        if not accounts:
            print("  (no accounts linked; python -m cros.cli.accounts --add)")

        print()
        if fingerprints:
            print("Rows per encryption key:")
            for fingerprint, count in sorted(fingerprints.items()):
                print(f"  {fingerprint}  {count} row(s)")
        print()

        # Where a grant would actually be read from, right now. This is the
        # question that matters before blanking anything in .env, and it is
        # answered by asking the same function the wiring asks.
        effective = google_grant(session, purpose="youtube")

    if effective is None:
        print("No Google grant is available from either place.")
        print("  Authorise one:  python -m cros.cli.youtube --authorize")
        return 0

    print(f"A Google grant is being read from: {effective.source}")
    if effective.source == "database":
        print()
        print("The environment copies are now redundant. Blank these in .env:")
        for key in _PLAINTEXT_KEYS:
            print(f"  {key}=")
        print()
        print("Then restart:  docker compose up -d")
    else:
        if stored_any:
            print("  ...but a row exists. It is not ACTIVE, or it is on a different key.")
        print("  Move it into the database:")
        print("    python -m cros.cli.credentials --import --account <id>")
    return 0


def _do_import(account_id: str | None, purpose: str) -> int:
    if not account_id:
        print("--import needs --account <account-id>.", file=sys.stderr)
        print("A credential belongs to a channel, not to a process - that is the", file=sys.stderr)
        print("whole reason for moving it. List them:", file=sys.stderr)
        print("  python -m cros.cli.accounts --list", file=sys.stderr)
        return 2

    try:
        parsed = uuid.UUID(account_id)
    except ValueError:
        print(f"Not an account id: {account_id!r}", file=sys.stderr)
        return 2

    # Read the environment only: importing what is already in the database
    # would be a no-op that looks like a success.
    grant = google_grant(None, purpose=purpose)
    if grant is None:
        print(
            f"No {purpose} grant in the environment to import.",
            file=sys.stderr,
        )
        print(f"  Authorise one:  python -m cros.cli.{purpose} --authorize", file=sys.stderr)
        return 1

    try:
        with session_scope() as session:
            account = session.get(Account, parsed)
            if account is None:
                print(f"No account {parsed}.", file=sys.stderr)
                return 1
            credential_store.put(
                session,
                parsed,
                GOOGLE_PROVIDER,
                {
                    "client_id": grant.client_id,
                    "client_secret": grant.client_secret,
                    "refresh_token": grant.refresh_token,
                },
                state=CredentialState.ACTIVE,
                scopes={"purpose": purpose},
            )
            handle = account.handle
            platform = account.platform
    except ConfigurationError as exc:
        # Almost always the missing Fernet key, and the remediation is on the
        # error rather than invented here.
        print(f"Cannot encrypt: {exc}", file=sys.stderr)
        return 1

    print(f"Stored, encrypted, against {platform} {handle}.")
    print()
    print("Check it is what gets read, before you delete anything:")
    print("  python -m cros.cli.credentials --status")
    return 0


def _do_revoke(account_id: str) -> int:
    try:
        parsed = uuid.UUID(account_id)
    except ValueError:
        print(f"Not an account id: {account_id!r}", file=sys.stderr)
        return 2

    with session_scope() as session:
        credential_store.mark(session, parsed, GOOGLE_PROVIDER, CredentialState.REVOKED)

    print(f"Marked REVOKED for {parsed}.")
    print("The row is kept: whether you revoked it or the platform did is worth")
    print("being able to answer later.")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
