"""Turn indexed moments into clips, and see what came out (SPEC 24).

    python -m cros.cli.clips --templates                        # what can be made
    python -m cros.cli.clips --add-template name --spec t.json  # add or revise one
    python -m cros.cli.clips --from-moment <id> --template name # create a clip
    python -m cros.cli.clips --from-moments <id,id,id> --template name  # edit one
    python -m cros.cli.clips --edit <campaign-id> --template name  # let the model cut
    python -m cros.cli.clips --edit <campaign-id> --template name --batch 8  # a lot
    python -m cros.cli.clips --advance <clip-id>                # render, then check
    python -m cros.cli.clips --plan <clip-id>                   # plan only, write nothing
    python -m cros.cli.clips --list                             # what is where
    python -m cros.cli.clips --show <clip-id>                   # one clip and its QC
    python -m cros.cli.clips --approve <clip-id>                # a person watched it
    python -m cros.cli.clips --reject <clip-id> --reason "..."  # terminal

``--plan`` is a genuine preview, for the same reason ``cli.assets --preview`` is:
the planner is pure, so the plan it prints is the plan a render would execute.
It is what a template change should be checked against before anything is
encoded - and it is free, where a render is minutes of CPU.

The walk stops at ``VIDEO_REVIEW_REQUIRED``. That is not a gap: a machine cannot
watch a video, and the whole point of QC being narrow is that a human still
decides. ``--approve`` and ``--reject`` are the two ways out of that state, and
they are the whole reason M4 can be finished: a pipeline that renders clips
nobody can accept has not produced anything usable.

A Telegram clip card is a better place for this decision than a terminal, and
it is deliberately not here - M5's vocabulary is campaign-only, and re-opening
it is its own piece of work. The decision itself lives in
``workers.clip_tasks``, so a card added later calls the same two functions
rather than growing a second copy of the rules.

**Approving does not publish.** It moves the clip to ``HUMAN_APPROVED`` and
stops there, because ``HUMAN_APPROVED -> PUBLISH_PENDING`` has to be told which
channel to post as, and that is a decision rather than a step. The command that
asks for it is ``cros.cli.publish``.
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Final

from cros.core.config import get_settings
from cros.core.domain.enums import ClipState
from cros.core.domain.events import Actor
from cros.core.errors import CrosError
from cros.core.render import TemplateSpec
from cros.infrastructure.postgres.clips import clip_store
from cros.infrastructure.postgres.models import Clip
from cros.infrastructure.postgres.moments import moment_store
from cros.infrastructure.postgres.session import session_scope
from cros.infrastructure.postgres.templates import template_store
from cros.infrastructure.providers.wiring import (
    configure_providers_from_settings,
)
from cros.infrastructure.workers.clip_tasks import (
    approve_clip_guarded,
    create_assembly,
    create_clip,
    preview_plan,
    reject_clip,
)
from cros.infrastructure.workers.edit_tasks import (
    edit_batch,
    edit_campaign,
)
from cros.infrastructure.workers.pipeline import advance_clip


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)

    try:
        if args.templates:
            return _templates()
        if args.add_template:
            return _add_template(args.add_template, args.spec)
        if args.list:
            return _list()
        if args.show:
            return _show(args.show)
        # Deciding needs no renderer: the file already exists and nothing is
        # re-encoded. Kept above _wire() so a review still works on a machine
        # with no FFmpeg on it.
        if args.approve:
            return _approve(args.approve, args.reason)
        if args.reject:
            return _reject(args.reject, args.reason)

        _wire()
        if args.plan:
            return _plan(args.plan)
        if args.advance:
            return _advance(args.advance)
        if args.edit and args.batch:
            return _batch(args.edit, args.template, args.seconds, args.batch)
        if args.edit:
            return _edit(args.edit, args.template, args.seconds, args.angle, args.complete)
        if args.montage:
            return _montage(args.montage, args.template, args.seconds, args.parent)
        if args.from_moments:
            return _from_moments(args.from_moments, args.template, args.parent, args.piece_seconds)
        return _from_moment(args.from_moment, args.template, args.parent)
    except CrosError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m cros.cli.clips",
        description="Cut indexed moments into clips and check what came out.",
    )
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--templates", action="store_true", help="list render templates")
    action.add_argument("--add-template", metavar="NAME", help="add or revise a template")
    action.add_argument("--from-moment", type=uuid.UUID, help="create a clip from a moment")
    action.add_argument(
        "--edit",
        type=uuid.UUID,
        metavar="CAMPAIGN",
        help="read every transcript this campaign has and let the model choose the cuts",
    )
    action.add_argument(
        "--montage",
        type=uuid.UUID,
        metavar="ASSET",
        help="cut one short from an asset's best moments, highest scoring first",
    )
    action.add_argument(
        "--from-moments",
        metavar="IDS",
        help="edit one clip from several moments, comma-separated, in playing order",
    )
    action.add_argument("--advance", type=uuid.UUID, help="render and check one clip")
    action.add_argument("--plan", type=uuid.UUID, help="plan one clip, rendering nothing")
    action.add_argument("--list", action="store_true", help="recent clips and their states")
    action.add_argument("--show", type=uuid.UUID, help="one clip, with its plan and QC")
    action.add_argument("--approve", type=uuid.UUID, help="a person watched it and accepts it")
    action.add_argument(
        "--reject", type=uuid.UUID, help="a person watched it and refuses it; terminal"
    )

    parser.add_argument("--spec", type=Path, help="JSON template spec, for --add-template")
    parser.add_argument(
        "--reason",
        help="why - required for --reject, optional for --approve",
    )
    parser.add_argument("--template", help="template name, for --from-moment")
    parser.add_argument(
        "--batch",
        type=int,
        metavar="N",
        help=(
            "for --edit: find up to N distinct shorts in the footage and cut every "
            "one. Volume is the strategy - most posts do a few hundred views and one "
            "does forty thousand - and the angle pass is what stops N runs returning "
            "the same clip N times."
        ),
    )
    parser.add_argument(
        "--complete",
        action="store_true",
        help=(
            "for --edit: cut the whole offer rather than one point - one beat from "
            "as many sources as the length allows, ordered so somebody who knows "
            "nothing understands it by the end"
        ),
    )
    parser.add_argument(
        "--angle",
        help=(
            "what this clip is about, for --edit. The same footage supports several "
            "shorts and the call is deterministic, so without an angle every run "
            "returns the same edit."
        ),
    )
    parser.add_argument(
        "--seconds",
        type=int,
        help="ceiling for --edit; the model uses less when the material says so",
    )
    parser.add_argument(
        "--piece-seconds",
        type=int,
        help=(
            "how long to take from each moment, for --from-moments. A moment is "
            "20-60s because the detector looks for a whole passage; a piece of an "
            "edit is a few seconds because several have to fit in one post."
        ),
    )
    parser.add_argument(
        "--parent",
        type=uuid.UUID,
        help="the rejected clip this one replaces; makes a variant rather than a duplicate",
    )
    return parser


# =============================================================================
# Templates
# =============================================================================


def _templates() -> int:
    with session_scope() as session:
        rows = template_store.all(session)
        if not rows:
            print("No templates. Add one with --add-template NAME --spec spec.json")
            return 0
        print(f"{'NAME':28} {'VER':>3}  {'TYPE':20} {'FRAME':>11}  ACTIVE")
        for row in rows:
            spec = template_store.spec_of(row)
            frame = f"{spec.width}x{spec.height}"
            print(
                f"{row.name:28} {row.version:>3}  {row.content_type:20} {frame:>11}  "
                f"{'yes' if row.is_active else 'no'}"
            )
            changes = spec.modifications()
            if changes:
                print(f"{'':28} {'':>3}  modifies: {', '.join(changes)}")
    return 0


def _without_comments(document: dict[str, Any]) -> dict[str, Any]:
    """A template document with its comments dropped: keys starting with ``_``.

    JSON has no comments and a template is the one file in this system a person
    is expected to read before editing - what every setting is for, and which of
    them were chosen against a rendered frame rather than guessed. Keeping that
    beside the values is worth a rule.

    **It does not weaken ``extra="forbid"``**, which is load-bearing: a
    misspelled key still fails, because the rule is "a leading underscore is a
    comment", not "unknown keys are ignored". ``_capttions`` is a comment;
    ``capttions`` is a refusal.
    """
    return {key: value for key, value in document.items() if not key.startswith("_")}


def _add_template(name: str, spec_path: Path | None) -> int:
    if spec_path is None:
        print("error: --add-template needs --spec pointing at a JSON file", file=sys.stderr)
        return 1
    try:
        document = json.loads(spec_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"error: cannot read {spec_path}: {exc}", file=sys.stderr)
        return 1

    # Validated here rather than at first render: a template with a misspelled
    # key is a watermark that silently is not there.
    spec = TemplateSpec(**_without_comments(document))
    with session_scope() as session:
        row = template_store.create(session, name=name, spec=spec)
        print(
            f"Added {row.name} v{row.version}: {spec.content_type.value} at "
            f"{spec.width}x{spec.height} ({spec.aspect_ratio})"
        )
        changes = spec.modifications()
        print(f"Modifies: {', '.join(changes) if changes else 'nothing'}")
    return 0


# =============================================================================
# Clips
# =============================================================================


def _from_moment(
    moment_id: uuid.UUID | None, template: str | None, parent: uuid.UUID | None
) -> int:
    if moment_id is None or not template:
        print("error: --from-moment needs --template NAME", file=sys.stderr)
        return 1
    clip_id = create_clip(moment_id, template_name=template, parent_clip_id=parent)
    print(f"Clip {clip_id}")
    return _advance(clip_id)


def _batch(campaign_id: uuid.UUID, template: str | None, seconds: int | None, count: int) -> int:
    """Cut everything the footage holds, and say what each one is.

    Renders as it goes rather than at the end: a batch of eight is minutes of
    encoding, and an operator watching it should see clips appear rather than a
    silent terminal.
    """
    if not template:
        print("error: --batch needs --template NAME", file=sys.stderr)
        return 1
    if count < 1:
        print("error: --batch needs a positive number", file=sys.stderr)
        return 1

    result = edit_batch(campaign_id, template_name=template, count=count, target_max_s=seconds)

    print(f"{len(result['angles'])} distinct shorts found in this footage:")
    print()
    for index, angle in enumerate(result["angles"], start=1):
        print(f"{index}. {angle['subject']}")
        if angle["rationale"]:
            print(f"   {angle['rationale']}")
    print()

    for clip in result["clips"]:
        print(f"  {clip['clip_id']}  {clip['duration_s']}s  {clip['premise']}")
    for refusal in result["refused"]:
        print(f"  refused: {refusal['angle']}")
        print(f"           {refusal['error']}")

    print()
    print(f"{len(result['clips'])} clip(s) made. Render them with --advance <clip-id>.")
    return 0


def _edit(
    campaign_id: uuid.UUID,
    template: str | None,
    seconds: int | None,
    angle: str | None,
    coverage: bool,
) -> int:
    """Let the model read the footage and decide what the clip is.

    Prints its reasoning before rendering anything. That order is the point:
    the decision is the part worth disagreeing with, and it costs one model
    call to read where a render costs minutes and produces something nobody
    can argue with except by watching it.
    """
    if not template:
        print("error: --edit needs --template NAME", file=sys.stderr)
        return 1

    result = edit_campaign(campaign_id, template_name=template, target_max_s=seconds, angle=angle)
    print(f"Clip {result['clip_id']}")
    print(f"{result['duration_s']}s in {result['pieces']} cuts")
    print()
    print(result["premise"])
    print()
    for index, cut in enumerate(result["cuts"], start=1):
        print(f"{index}. [{cut['role']}] {cut['seconds']}")
        print(f"   why: {cut['why']}")
        print(f'   "{_clip_text(cut["text"])}"')
    if result["caption"]:
        print()
        print("Caption:")
        print(result["caption"])
    print()
    return _advance(uuid.UUID(result["clip_id"]))


def _clip_text(text: str, limit: int = 160) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


#: How many moments a montage joins. Five six-second cuts make the thirty
#: seconds the content policy targets, and a short with more cuts than that
#: reads as a trailer rather than as footage.
_MONTAGE_PIECES: Final[int] = 5


def _montage(
    asset_id: uuid.UUID,
    template: str | None,
    piece_seconds: int | None,
    parent: uuid.UUID | None,
) -> int:
    """One short cut from an asset's best moments, without asking a model.

    **The counterpart to ``--edit`` for footage nobody speaks over.** ``--edit``
    hands every transcript to a model and asks which passages make a short;
    that is the right instrument for somebody talking and no instrument at all
    for gameplay, where the transcript is one line reading "Reloading!". Here
    the moments are already ranked - by
    :mod:`cros.core.content.action`, on how far above the asset's own median
    each passage sits and how sharply it opens - so choosing is taking the top
    of a list rather than a judgement, and no model is called or paid for.

    **Ordered by time, not by score.** The ranking decides *which* moments are
    in the short; playing them in the order they happened is what keeps a
    montage feeling like footage rather than a highlight reel run backwards.
    """
    if not template:
        print("error: --montage needs --template NAME", file=sys.stderr)
        return 1

    with session_scope() as session:
        moments = moment_store.for_asset(session, asset_id, limit=_MONTAGE_PIECES)
    if len(moments) < 2:
        print(
            f"error: {asset_id} has {len(moments)} moment(s); an edit needs at least two.\n"
            "       Has it been indexed? python -m cros.cli.assets --show <asset-id>",
            file=sys.stderr,
        )
        return 1

    chosen = sorted(moments, key=lambda moment: moment.start_s)
    clip_id = create_assembly(
        [moment.id for moment in chosen],
        template_name=template,
        piece_seconds=piece_seconds,
        parent_clip_id=parent,
    )
    print(f"{clip_id}  edited from {len(chosen)} moment(s) of {asset_id}")
    for moment in chosen:
        print(f"  {float(moment.start_s):7.1f}-{float(moment.end_s):7.1f}s  score {moment.score}")
    print(f"Render it with:  python -m cros.cli.clips --advance {clip_id}")
    return 0


def _from_moments(
    raw: str,
    template: str | None,
    parent: uuid.UUID | None,
    piece_seconds: int | None,
) -> int:
    """One clip edited from several moments, in the order they are given.

    The order is not sorted or scored here, and that is deliberate: which shot
    opens and which follows is an editorial decision, and the command's job is
    to carry it, not to second-guess it.
    """
    if not template:
        print("error: --from-moments needs --template NAME", file=sys.stderr)
        return 1
    try:
        moment_ids = [uuid.UUID(part.strip()) for part in raw.split(",") if part.strip()]
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    clip_id = create_assembly(
        moment_ids,
        template_name=template,
        piece_seconds=piece_seconds,
        parent_clip_id=parent,
    )
    print(f"Clip {clip_id} - edited from {len(moment_ids)} moments")
    return _advance(clip_id)


def _advance(clip_id: uuid.UUID) -> int:
    walk = advance_clip(clip_id)
    print(f"{clip_id}: {walk.summary()}")
    if walk.finished_in == ClipState.VIDEO_REVIEW_REQUIRED.value:
        print("\nWaiting for a human to watch it. QC checked the file, not the content.")
    return 0 if walk.error is None else 1


def _approve(clip_id: uuid.UUID, reason: str | None) -> int:
    """Accept a clip. The only way out of VIDEO_REVIEW_REQUIRED that goes on."""
    result = approve_clip_guarded(clip_id, reason=reason, actor=Actor.human("cli"))
    print(f"{clip_id}: {result['state']}")
    print(
        "\nApproved. Nothing picks it up on its own, and that is deliberate: "
        "publishing has to be told\nwhich channel to post as, and that is a "
        "decision.\n\n"
        "  python -m cros.cli.accounts --list\n"
        f"  python -m cros.cli.publish --prepare {clip_id} --account <account-id>"
    )
    return 0


def _reject(clip_id: uuid.UUID, reason: str | None) -> int:
    """Refuse a clip, permanently.

    The reason is checked here as well as in the task so the operator gets the
    argument name back rather than a domain error - and it is checked in the
    task too, because the CLI is not the only caller a clip decision will ever
    have.
    """
    if not reason or not reason.strip():
        print(
            "error: --reject needs --reason. It is terminal - the clip can never be "
            "revived - and\nthe reason is the only record of what was wrong with it.",
            file=sys.stderr,
        )
        return 2

    result = reject_clip(clip_id, reason=reason, actor=Actor.human("cli"))
    print(f"{clip_id}: {result['state']}")
    print(
        "\nTerminal. This clip can never be published.\n"
        "To try again, cut a new one: --from-moment <moment-id> --template <name> "
        f"--parent {clip_id}"
    )
    return 0


def _plan(clip_id: uuid.UUID) -> int:
    """Plan without rendering, and print what a render would do."""
    result = preview_plan(clip_id)
    print("PREVIEW - nothing was rendered and the clip was not moved.\n")
    print(result.explain())
    if result.factors:
        print("\nFactors:")
        for factor in result.factors:
            print(f"  [{factor.impact.value}] {factor.label}")
            print(f"      {factor.detail}")
    if result.plan is not None:
        print("\nOperations:")
        for op in result.plan.ops:
            print(f"  {op.kind:16} {op.payload()}")
    return 0


def _list() -> int:
    with session_scope() as session:
        clips = clip_store.recent(session)
        if not clips:
            print("No clips have been made.")
            return 0
        print(f"{'CLIP':38}  {'STATE':22} {'DURATION':>8} {'FRAME':>10} {'SIZE':>12}")
        for clip in clips:
            print(f"{clip.id!s:38}  {clip_store.render(clip)}")
    return 0


def _show(clip_id: uuid.UUID) -> int:
    with session_scope() as session:
        clip = clip_store.get(session, clip_id)
        print(f"Clip       {clip.id}")
        print(f"State      {clip.state}  ({clip.state_reason or 'no reason recorded'})")
        print(f"Type       {clip.content_type}")
        print(f"Asset      {clip.asset_id or '-'}   Moment {clip.moment_id or '-'}")
        print(f"Storage    {clip.storage_key or '-'}")
        print(f"Checksum   {clip.checksum_sha256 or '-'}")
        print(f"Renderer   {clip.renderer_version or '-'}")
        _render_plan(clip)
        _render_qc(clip)
    return 0


def _render_plan(clip: Clip) -> None:
    document = clip.render_plan or {}
    if not document:
        print("\nNo plan. Nothing has tried to render this clip yet.")
        return
    plan = document.get("plan")
    print(f"\nPlan       {'refused' if plan is None else plan['duration_s'] + 's'}")
    if plan is not None:
        frame = f"{plan['width']}x{plan['height']} ({plan['aspect_ratio']})"
        print(f"           {frame} from {plan['start_s']}s")
        print(f"           {', '.join(op['kind'] for op in plan['ops'])}")
    for factor in document.get("factors", []):
        print(f"  [{factor['impact']}] {factor['label']}")


def _render_qc(clip: Clip) -> None:
    report = clip.qc_report or {}
    if not report:
        print("\nNo QC report.")
        return
    print(f"\nQC         {'passed' if report.get('passed') else 'FAILED'}")
    for check in report.get("checks", []):
        print(
            f"  {check['outcome']:8} {check['code']:28} "
            f"expected {check['expected']} / got {check['observed']}"
        )


# =============================================================================
# Wiring
# =============================================================================


def _wire() -> None:
    """Wire everything this command runs against, the worker's way.

    The same storage client the clip is written into and the source is read out
    of, and FFmpeg wherever the settings say it lives - now built by
    ``configure_content_from_settings`` rather than here, so the worker gets
    them too.
    """
    # One call, and it wires the renderer and the editor's model along with
    # everything else - which it did not until 2026-08-27, when this function
    # was the only place in CROS that knew how to build a renderer. A machine
    # with no key still gets a clear refusal from ``_require_llm`` at ``--edit``
    # rather than a surprise at the call.
    configure_providers_from_settings(get_settings())


if __name__ == "__main__":  # pragma: no cover - exercised as a subprocess
    raise SystemExit(main())
