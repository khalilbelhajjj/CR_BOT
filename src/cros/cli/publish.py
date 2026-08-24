"""Publish an approved clip, with a human doing the posting (SPEC 26, M6).

    python -m cros.cli.publish --pending                     # what is waiting
    python -m cros.cli.publish --package <post-id>           # a fresh link for one
    python -m cros.cli.publish --prepare <clip-id> --account <account-id>
    python -m cros.cli.publish --confirm <post-id> --url https://...
    python -m cros.cli.publish --failed <post-id> --reason "..."

``--prepare`` is the whole of assisted mode: it produces the file link, the
caption to paste and numbered steps, and moves the clip to ``PUBLISH_PENDING``.
Nothing is published by it, and nothing pretends to be.

``--confirm`` needs the URL and will not take a confirmation without one. It is
the only handle CROS has on a post it did not make: M7 measures from it, a
dispute is argued from it, and a takedown is checked against it.

Automatic publication is not here because no authorised path to it exists yet -
neither TikTok nor YouTube developer access has been granted (open questions 2
and 4). When it is, the adapter goes behind the same ``Publisher`` port this
already calls, and this command does not change.
"""

from __future__ import annotations

import argparse
import sys
import uuid
from collections.abc import Sequence

from cros.core.domain.enums import PostState
from cros.core.domain.events import Actor
from cros.core.errors import CrosError
from cros.infrastructure.postgres.posts import post_store
from cros.infrastructure.postgres.session import session_scope
from cros.infrastructure.providers.wiring import configure_publishing_from_settings
from cros.infrastructure.workers import publish_tasks


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.pending:
            return _pending()
        if args.package:
            return _package(args)
        if args.prepare:
            return _prepare(args)
        if args.confirm:
            return _confirm(args)
        if args.failed:
            return _failed(args)
    except CrosError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 2


def _pending() -> int:
    with session_scope() as session:
        rows = post_store.in_state(session, PostState.PENDING)
        if not rows:
            print("Nothing is waiting to be posted.")
            return 0
        print(f"{len(rows)} post(s) prepared and waiting for a human:")
        for row in rows:
            print(f"  {row.id}  {row.platform:<10} clip {row.clip_id}")
        print("\nThe file and the caption:  --package <post-id>")
        print("Confirm one with:          --confirm <post-id> --url <url>")
    return 0


def _package(args: argparse.Namespace) -> int:
    """A fresh link and the caption for a post already waiting to go up.

    The link in a package expires. Without this, the only way back to a live one
    was ``--prepare`` again with the clip and account ids, which reads like a
    second attempt even though it is idempotent - and asking an operator to
    re-run the command that creates things in order to *read* something is how
    they eventually run it with the wrong account.
    """
    _wire()
    result = publish_tasks.publication_package(uuid.UUID(args.package))
    _print_package(result)
    return 0


def _print_package(result: dict[str, object]) -> None:
    print(f"Post {result['post_id']} on {result['platform']} ({result['mode']}).\n")
    print(f"Video:   {result['media_url']}\n")
    print("Caption (paste exactly):")
    print(f"  {result['caption'] or '(the brief stated none - write one)'}\n")
    instructions = result["instructions"]
    if isinstance(instructions, list):
        for line in instructions:
            print(f"  {line}")
    print(
        f"\nWhen it is up:\n"
        f"  python -m cros.cli.publish --confirm {result['post_id']} --url <url>"
    )


def _prepare(args: argparse.Namespace) -> int:
    if not args.account:
        print("error: --prepare needs --account <account-id>", file=sys.stderr)
        return 2

    _wire()
    result = publish_tasks.prepare_publication(
        uuid.UUID(args.prepare), uuid.UUID(args.account)
    )

    print(f"Post {result['post_id']} prepared.")
    _print_package(result)
    return 0


def _confirm(args: argparse.Namespace) -> int:
    if not args.url:
        print("error: --confirm needs --url; it is what M7 measures", file=sys.stderr)
        return 2

    result = publish_tasks.confirm_published(
        uuid.UUID(args.confirm),
        url=args.url,
        actor=Actor.human("cli"),
        external_post_id=args.external_id,
    )
    print(f"Post {result['post_id']} is LIVE. Clip {result['clip_id']} is PUBLISHED.")
    return 0


def _failed(args: argparse.Namespace) -> int:
    if not args.reason:
        print(
            "error: --failed needs --reason; nothing else records what stopped it",
            file=sys.stderr,
        )
        return 2

    result = publish_tasks.record_failure(
        uuid.UUID(args.failed), reason=args.reason, actor=Actor.human("cli")
    )
    print(f"Post {result['post_id']} FAILED. Clip {result['clip_id']} is PUBLISH_FAILED.")
    print("Another attempt is a new post against a different account.")
    return 0


def _wire() -> None:
    """The same wiring every other entry point uses.

    Not a private copy of it: the composition root registers one publisher per
    platform *and* declares the capability to the risk gate, and a CLI that did
    only the first half would publish from a process whose campaigns are
    assessed against a capability it never declared.
    """
    configure_publishing_from_settings()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m cros.cli.publish",
        description="Prepare an approved clip for a human to post, and record what happened.",
    )
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--pending", action="store_true", help="posts waiting for a human")
    action.add_argument("--package", metavar="POST_ID", help="a fresh link for a prepared post")
    action.add_argument("--prepare", metavar="CLIP_ID", help="prepare a clip for posting")
    action.add_argument("--confirm", metavar="POST_ID", help="record that it is live")
    action.add_argument("--failed", metavar="POST_ID", help="record that it was not posted")

    parser.add_argument("--account", help="which linked channel to post as")
    parser.add_argument("--url", help="where the post ended up (required by --confirm)")
    parser.add_argument("--external-id", help="the platform's own id for the post, if known")
    parser.add_argument("--reason", help="why it failed (required by --failed)")
    return parser


if __name__ == "__main__":
    raise SystemExit(main())
