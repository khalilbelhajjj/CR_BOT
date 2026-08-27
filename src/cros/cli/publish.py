"""Publish an approved clip - by machine where that is allowed, by hand otherwise.

    python -m cros.cli.publish --pending                     # what is waiting
    python -m cros.cli.publish --prepare <clip-id> --account <account-id>
    python -m cros.cli.publish --publish <post-id>           # upload it, for real
    python -m cros.cli.publish --package <post-id>           # a fresh link for one
    python -m cros.cli.publish --confirm <post-id> --url https://...
    python -m cros.cli.publish --failed <post-id> --reason "..."

``--prepare`` records the attempt and moves the clip to ``PUBLISH_PENDING``. It
publishes nothing and does not pretend to; what happens next depends on what
the platform allows.

``--publish`` is the automatic path, and it exists because the adapter it calls
had been shipped, wired and declared ``OFFICIAL_API`` to the risk gate - a claim
that CROS can publish without a human - while **nothing in the system ever
called it**. YouTube allows this; TikTok and Instagram do not, and there the
command refuses by name rather than doing something else quietly.

``--package`` is the manual path: the file link, the caption to paste and
numbered steps. ``--confirm`` then needs the URL and will not take a
confirmation without one - it is the only handle CROS has on a post it did not
make, and M7 measures from it, a dispute is argued from it, and a takedown is
checked against it.

**Privacy is not decided here.** ``CROS_YOUTUBE_PRIVACY_STATUS`` decides it and
defaults to ``private``, which earns nothing on purpose: a private video gets no
views so no campaign pays for it, and an accidentally public one cannot be
un-seen.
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
from cros.infrastructure.providers.wiring import (
    configure_providers_from_settings,
    configure_publishing_from_settings,
)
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
        if args.publish:
            return _publish(args)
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

    # Unclipped and all of them, which is the difference between this and the
    # card: a phone answers a button with one message and drops what will not
    # fit, and this is the surface that message points at when it does.
    clauses = result.get("unenforced_clauses")
    if isinstance(clauses, list) and clauses:
        print(f"\n{len(clauses)} thing(s) this brief requires that CROS does not do.")
        print("Some are only possible in the minute after you post:")
        for clause in clauses:
            print(f"  - {' '.join(str(clause).split())}")

    print(
        f"\nWhen it is up:\n  python -m cros.cli.publish --confirm {result['post_id']} --url <url>"
    )


def _prepare(args: argparse.Namespace) -> int:
    if not args.account:
        print("error: --prepare needs --account <account-id>", file=sys.stderr)
        return 2

    _wire()
    result = publish_tasks.prepare_publication(uuid.UUID(args.prepare), uuid.UUID(args.account))

    print(f"Post {result['post_id']} prepared.")
    _print_package(result)
    return 0


def _publish(args: argparse.Namespace) -> int:
    """Upload it, for real, on a platform that allows it.

    Refused where the platform does not, by name. A command that quietly did
    something other than what it says would be bad anywhere; on a publication
    path it is the worst kind of surprise.
    """
    _wire()
    result = publish_tasks.publish_now_guarded(uuid.UUID(args.publish), actor=Actor.human("cli"))
    print(f"Published: {result['url'] or result['external_post_id']}")
    print(f"  post {result['post_id']} is now {result['state']}.")
    _print_audience(result.get("visibility"))
    return 0


def _print_audience(visibility: object) -> None:
    """What the platform did with it, not what was configured.

    This used to print the configured value and a paragraph about what that
    setting defaults to. That is a statement about a file. The platform's own
    answer is on hand, and it can differ: an unaudited API client's uploads are
    locked to private whatever the request said, and the first post CROS ever
    made was private for three days while nothing said so.
    """
    if visibility is None:
        print(
            "\n  The platform did not say who can see it. Look, and record what you\n"
            "  find:  python -m cros.cli.measure --observe <post-id> --visibility ..."
        )
        return
    if visibility == "public":
        print("\n  Public, as asked.")
        return
    print(
        f"\n  {str(visibility).upper()} - what the platform did with it, not what was asked\n"
        "  for. It earns nothing until you change it there, and it stays out of the\n"
        "  view history until a reading says otherwise."
    )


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
    # **And the model, which is what proposes tags beyond the brief's own.**
    # ``configure_publishing_from_settings`` wires publishers;
    # ``configure_providers_from_settings`` additionally builds the tag
    # suggester. Without it every post carried the required hashtags and
    # nothing else, and ``posts.suggested_tags`` was NULL - which the column's
    # own comment defines as "no model was configured", correctly, and for a
    # reason nobody would have found. Third command in this session with the
    # same shape: capability shipped, process that runs it wires nothing.
    configure_providers_from_settings()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m cros.cli.publish",
        description="Prepare an approved clip for a human to post, and record what happened.",
    )
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--pending", action="store_true", help="posts waiting for a human")
    action.add_argument("--package", metavar="POST_ID", help="a fresh link for a prepared post")
    action.add_argument("--prepare", metavar="CLIP_ID", help="prepare a clip for posting")
    action.add_argument(
        "--publish",
        metavar="POST_ID",
        help="upload it now, where the platform allows it",
    )
    action.add_argument("--confirm", metavar="POST_ID", help="record that it is live")
    action.add_argument("--failed", metavar="POST_ID", help="record that it was not posted")

    parser.add_argument("--account", help="which linked channel to post as")
    parser.add_argument("--url", help="where the post ended up (required by --confirm)")
    parser.add_argument("--external-id", help="the platform's own id for the post, if known")
    parser.add_argument("--reason", help="why it failed (required by --failed)")
    return parser


if __name__ == "__main__":
    raise SystemExit(main())
