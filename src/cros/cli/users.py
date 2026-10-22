"""Who may sign in to the dashboard.

    python -m cros.cli.users --add you@example.com --name Khalil --role admin
    python -m cros.cli.users --add friend@example.com --name Sami     # a member
    python -m cros.cli.users --list
    python -m cros.cli.users --password friend@example.com           # new password
    python -m cros.cli.users --disable friend@example.com
    python -m cros.cli.users --enable friend@example.com

On a server, inside the stack, with a terminal so the password can be typed:

    docker compose exec api python -m cros.cli.users --add ...

**The password is typed, never passed as an argument.** An argument lands in
the shell history and in the process list; ``getpass`` lands nowhere.
``--password`` and ``--disable`` also end every login that person has open.

A command rather than a page, for the first account above all: before there
is an admin, there is nobody a page could let in to create one.
"""

from __future__ import annotations

import argparse
import getpass
import sys
from collections.abc import Sequence

from cros.core.errors import CrosError
from cros.infrastructure.postgres import users
from cros.infrastructure.postgres.session import session_scope


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.list:
            return _list()
        if args.add:
            return _add(args.add, args.name or "", args.role)
        if args.password:
            with session_scope() as session:
                users.set_password(session, email=args.password, password=_typed_twice())
            print(f"Password changed for {args.password}; their open logins are ended.")
            return 0
        with session_scope() as session:
            users.set_disabled(
                session, email=args.disable or args.enable, disabled=bool(args.disable)
            )
        print(f"{args.disable or args.enable} {'disabled' if args.disable else 'enabled'}.")
        return 0
    except CrosError as exc:
        print(f"error: {exc.message}", file=sys.stderr)
        return 1


def _typed_twice() -> str:
    first = getpass.getpass("Password: ")
    if getpass.getpass("Again: ") != first:
        raise CrosError("The two passwords differ.")
    return first


def _add(email: str, name: str, role: str) -> int:
    password = _typed_twice()
    with session_scope() as session:
        user = users.add(session, email=email, display_name=name, role=role, password=password)
    print(f"{user.email} ({user.display_name}) can now sign in as {user.role}.")
    return 0


def _list() -> int:
    with session_scope() as session:
        rows = users.listing(session)
    if not rows:
        print("No accounts yet. Create the first with --add <email> --role admin.")
        return 0
    for user, last_login, disabled in rows:
        seen = last_login.strftime("%Y-%m-%d %H:%M UTC") if last_login else "never"
        state = "  DISABLED" if disabled else ""
        print(f"{user.role:<7} {user.email:<36} {user.display_name:<20} last in: {seen}{state}")
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cros.cli.users", description="Who may sign in to the dashboard."
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--add", metavar="EMAIL", help="create an account (password is typed)")
    mode.add_argument("--list", action="store_true", help="every account")
    mode.add_argument("--password", metavar="EMAIL", help="set a new password, end their logins")
    mode.add_argument("--disable", metavar="EMAIL", help="refuse sign-in, end their logins")
    mode.add_argument("--enable", metavar="EMAIL", help="allow sign-in again")
    parser.add_argument("--name", help="for --add: the name shown on the dashboard")
    parser.add_argument(
        "--role", choices=users.ROLES, default=users.MEMBER, help="for --add (default: member)"
    )
    return parser


if __name__ == "__main__":  # pragma: no cover - exercised as a subprocess
    raise SystemExit(main())
