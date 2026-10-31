"""Get media into CROS and see what came out (SPEC 22, SPEC 23).

    python -m cros.cli.assets --file clip.mp4 --campaign <uuid>   # ingest a local file
    python -m cros.cli.assets --url https://example.com/talk.mp4  # ingest a link
    python -m cros.cli.assets --drive <drive-link>                # a Drive file or folder
    python -m cros.cli.assets --list                              # what is where
    python -m cros.cli.assets --show <asset-id>                   # one asset and its moments
    python -m cros.cli.assets --advance <asset-id>                # carry it as far as it goes
    python -m cros.cli.assets --retry <asset-id>                  # a failed asset, bytes intact
    python -m cros.cli.assets --discard <asset-id> --reason "..."  # close a dead failed row
    python -m cros.cli.assets --preview <asset-id>                # re-detect, write nothing

This is the operator's way into M3 for the same reason ``cli.score`` was the way
into M2: the content pipeline is verifiable now rather than on M6's schedule.
The dashboard's Montage page now drives the same steps; this command is the
fallback, and the only way past transcription while that runs on the host.

``--preview`` is a genuine preview, not an approximation of one. The detector is
pure, so the same transcript through the same policy produces exactly the
moments a real run would store. It is what a policy change should be checked
against before anything is re-detected: edit ``content_policy.yaml``, bump
``detector_version``, preview against a real asset, and only then re-run.

Ingestion needs providers wired, and this command wires the real ones: MinIO for
storage, the SSRF-checked HTTPS fetcher for links, and local faster-whisper for
transcription. The model loads on the first asset that needs it and not before,
so ``--list`` and ``--show`` stay instant.

With faster-whisper absent, ``--advance`` still walks an asset to ``STORED`` and
stops there naming what to install. The asset is *not* failed: a missing model
says nothing about the media, and re-driving the same asset once the model is
installed is the whole point of stopping rather than failing.
"""

from __future__ import annotations

import argparse
import sys
import uuid
from collections.abc import Sequence
from pathlib import Path

from cros.core.config import get_settings
from cros.core.content import DetectionResult
from cros.core.domain.enums import AssetState
from cros.core.errors import CrosError
from cros.infrastructure.postgres.assets import asset_store
from cros.infrastructure.postgres.models import Asset
from cros.infrastructure.postgres.moments import moment_store
from cros.infrastructure.postgres.session import session_scope
from cros.infrastructure.postgres.transcripts import transcript_store
from cros.infrastructure.providers.wiring import configure_content_from_settings
from cros.infrastructure.workers.asset_tasks import (
    discard_asset,
    ingest_asset_guarded,
    ingest_from_drive,
    media_type_for,
    preview_moments,
    redetect_empty,
    register_asset,
    retry_asset,
)
from cros.infrastructure.workers.pipeline import advance_asset


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)

    try:
        if args.list:
            return _list()
        if args.show:
            return _show(args.show)
        if args.preview:
            return _preview(args.preview)
        if args.reclaim:
            return _reclaim(args.reclaim)
        if args.subtitled:
            return _set_subtitled(args.subtitled, carries=True)
        if args.not_subtitled:
            return _set_subtitled(args.not_subtitled, carries=False)

        _wire()
        if args.redetect:
            result = redetect_empty(args.redetect)
            print(f"{result['asset_id']}: {result['moments']} moment(s) recorded; still INDEXED")
            return 0
        if args.retry:
            return _retry(args.retry)
        if args.discard:
            return _discard(args.discard, args.reason)
        if args.advance:
            return _advance(args.advance)
        if args.drive:
            return _from_drive(args)
        return _ingest(args)
    except CrosError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m cros.cli.assets",
        description="Ingest source media, index it, and show what was found.",
    )
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--file", type=Path, help="ingest a local media file")
    action.add_argument("--url", help="ingest an https media URL")
    action.add_argument(
        "--drive",
        metavar="LINK",
        help="ingest from a Drive link - one file, or every video in a folder",
    )
    action.add_argument("--list", action="store_true", help="recent assets and their states")
    action.add_argument("--show", type=uuid.UUID, help="one asset, with its moments")
    action.add_argument("--advance", type=uuid.UUID, help="walk one asset as far as it can go")
    action.add_argument(
        "--retry",
        type=uuid.UUID,
        metavar="ASSET_ID",
        help="put a failed asset back to STORED and walk it, if its media is still stored",
    )
    action.add_argument(
        "--discard",
        type=uuid.UUID,
        metavar="ASSET_ID",
        help="close a failed asset whose media is gone; needs --reason",
    )
    action.add_argument(
        "--preview", type=uuid.UUID, help="re-run the detector on one asset, writing nothing"
    )
    action.add_argument(
        "--redetect",
        type=uuid.UUID,
        metavar="ASSET_ID",
        help="detect again on an INDEXED asset whose index is empty; it stays INDEXED",
    )
    action.add_argument(
        "--reclaim",
        nargs="?",
        const="ALL",
        metavar="ASSET_ID",
        help=(
            "delete the source video of every asset whose clips have finished and "
            "one of which is live; give an id to do just that one. The row and its "
            "checksum are kept, so the same footage is never paid for twice"
        ),
    )
    action.add_argument(
        "--subtitled",
        type=uuid.UUID,
        metavar="ASSET_ID",
        help=(
            "record that this footage already has subtitles burned into it, so "
            "templates leave their own captions off; --not-subtitled undoes it"
        ),
    )
    action.add_argument(
        "--not-subtitled",
        type=uuid.UUID,
        metavar="ASSET_ID",
        help="record that this footage carries no subtitles of its own",
    )

    parser.add_argument("--campaign", type=uuid.UUID, help="the campaign this asset is for")
    parser.add_argument("--reason", help="why, for --discard; recorded with the transition")
    parser.add_argument("--note", help="where this came from, for the audit trail")
    parser.add_argument(
        "--register-only",
        action="store_true",
        help="create the asset row without downloading anything",
    )
    return parser


# =============================================================================
# Actions
# =============================================================================


def _from_drive(args: argparse.Namespace) -> int:
    """Pull source footage out of Drive and register it.

    One line per file rather than a total: a folder download is minutes long
    and an operator watching it needs to see which file is which, not a number
    at the end.
    """
    campaign = uuid.UUID(str(args.campaign)) if args.campaign else None
    outcomes = ingest_from_drive(args.drive, campaign_id=campaign, note=args.note or "")

    stored = 0
    for outcome in outcomes:
        name = outcome.get("name")
        if outcome.get("error"):
            print(f"  skipped  {name}: {outcome['error']}")
            continue
        stored += 1
        megabytes = int(outcome.get("bytes") or 0) / (1024 * 1024)
        print(f"  stored   {name}  ({megabytes:.1f} MB)  asset {outcome['asset_id']}")

    print(f"\n{stored} of {len(outcomes)} file(s) stored.")
    for outcome in outcomes:
        if outcome.get("asset_id"):
            print(f"  python -m cros.cli.assets --advance {outcome['asset_id']}")
    return 0 if stored else 1


def _ingest(args: argparse.Namespace) -> int:
    if args.file and not args.file.is_file():
        print(f"error: {args.file} is not a file", file=sys.stderr)
        return 1

    # A URL's real media type is whatever the server sends, and the fetcher
    # checks it. This is the placeholder until then, and the ingest step
    # overwrites it with what actually arrived.
    media_type = media_type_for(args.file) if args.file else "video/mp4"

    asset_id = register_asset(
        media_type=media_type,
        source_url=args.url,
        campaign_id=args.campaign,
        note=args.note or (str(args.file) if args.file else None),
    )
    print(f"Registered asset {asset_id}")

    if args.register_only:
        print("Registered only; nothing was downloaded.")
        return 0

    ingest_asset_guarded(asset_id, local_path=args.file)
    return _show(asset_id)


def _retry(asset_id: uuid.UUID) -> int:
    """Reopen one failed asset and carry it as far as it now goes.

    The walk is not optional. An operator who fixed a missing model wants the
    asset transcribed, not parked one state further on - and a retry that
    stopped at ``STORED`` would need a second command whose absence is exactly
    how seven assets once sat there for a fortnight.
    """
    outcome = retry_asset(asset_id, by="cli")
    print(f"{asset_id}: back to STORED. It had failed with: {outcome['was']}")
    return _advance(asset_id)


def _discard(asset_id: uuid.UUID, reason: str | None) -> int:
    if not reason:
        print(
            "error: --discard needs --reason. A closed fault with no account of why "
            "is indistinguishable a month later from one swept under the carpet.",
            file=sys.stderr,
        )
        return 2
    outcome = discard_asset(asset_id, reason=reason, by="cli")
    print(f"{asset_id}: closed as PURGED. It had failed with: {outcome['was']}")
    print("It leaves the Broken card. The failed row and its reason stay in the audit log.")
    return 0


def _advance(asset_id: uuid.UUID) -> int:
    walk = advance_asset(asset_id)
    print(f"{asset_id}: {walk.summary()}")
    if walk.finished_in == AssetState.STORED.value:
        print(
            "\nStopped at STORED: nothing was transcribed, and the asset was not failed - "
            "re-drive it once the reason above is dealt with.\n"
            "If that reason is a missing model: pip install 'cros[transcription]'"
        )
    if walk.finished_in == AssetState.INDEXED.value:
        _report_index(asset_id)
    return 0 if walk.error is None else 1


def _report_index(asset_id: uuid.UUID) -> None:
    """What the detector concluded, said by the command that ran it.

    **Found by running six real assets through it.** Every one printed
    ``STORED -> TRANSCRIBED -> INDEXED`` and stopped talking, and every one had
    indexed *nothing*. The reason was recorded the whole time - ``state_reason``
    carries ``DetectionResult.explain()`` - and ``--show`` printed it. The
    command that did the work did not, so an empty index and a full one looked
    identical at the only moment anybody was watching.
    """
    with session_scope() as session:
        asset = asset_store.get(session, asset_id)
        reason = asset.state_reason
        moments = len(moment_store.for_asset(session, asset_id))
        transcript = transcript_store.current(session, asset_id)
        segments = 0 if transcript is None else len(transcript.segments)

    if reason:
        print(f"\n{reason}")
    guidance = _guidance(moments=moments, segments=segments)
    if guidance:
        print(f"\n{guidance}")


def _guidance(*, moments: int, segments: int) -> str | None:
    """What to do next when an asset indexed nothing, or ``None`` when it did.

    Two different empties, and telling them apart is the whole point. "No span
    cleared the floor" is a judgement about footage the detector could read;
    "nothing was said" means it could not read the footage at all, and no amount
    of re-running changes that. Only the second has an answer, and the answer is
    the other cutting path.
    """
    if moments or segments:
        return None
    return (
        "Nothing was said in this footage, so the moment detector - which ranks spans\n"
        "of a transcript - had nothing to rank. That is a property of the media, not a\n"
        "failure, and re-driving the asset will produce the same empty index.\n"
        "  python -m cros.cli.clips --edit <campaign-id>\n"
        "reads the footage instead of the words, and is the cutting path for material\n"
        "nobody speaks in."
    )


def _preview(asset_id: uuid.UUID) -> int:
    """Re-detect one asset and write nothing.

    **The providers are wired, and until the action detector existed they did
    not have to be.** A preview used to need nothing but the stored transcript;
    it now also needs the bucket, because which detector an asset gets is
    decided by measuring its sound, and measuring its sound means reading the
    file. Unwired, the probe is absent, the choice silently falls to the
    transcript detector, and the preview shows spans a real run would never
    produce - on gameplay, the one case the whole mechanism exists for.

    That is the ninth time in this codebase that an adapter nobody wired
    behaved exactly like an adapter that does not exist.
    """
    configure_content_from_settings(get_settings())
    result = preview_moments(asset_id)
    print("PREVIEW - nothing was written and the asset was not moved.\n")
    _render_detection(result)
    return 0


def _reclaim(target: str) -> int:
    """Give the bucket back the footage nothing needs any more.

    Run over everything by default. A backlog is exactly the shape this
    arrives in: nobody deleted a source video before this existed, so the first
    run has months of them and doing them one id at a time is not a workflow.
    """
    from cros.infrastructure.workers.asset_tasks import reclaim_asset

    # The bucket is the thing being written to, so it has to be wired. Reading
    # the rows needs nothing; deleting the objects needs the storage provider,
    # and its absence arrives as a refusal at the first delete rather than here.
    configure_content_from_settings(get_settings())

    if target != "ALL":
        outcome = reclaim_asset(uuid.UUID(target))
        if outcome.get("reclaimed"):
            print(f"Reclaimed {outcome['freed_bytes'] / (1024 * 1024):.1f} MB.")
        else:
            print(f"Kept: {outcome.get('why')}")
        return 0

    with session_scope() as session:
        candidates = [
            asset.id
            for asset in asset_store.recent(session, limit=1000)
            if asset.state in (AssetState.STORED, AssetState.TRANSCRIBED, AssetState.INDEXED)
        ]

    freed = 0
    done = 0
    for asset_id in candidates:
        outcome = reclaim_asset(asset_id)
        if outcome.get("reclaimed"):
            done += 1
            freed += int(outcome.get("freed_bytes") or 0)

    print(f"Reclaimed {done} of {len(candidates)} source file(s).")
    print(f"{freed / (1024 * 1024 * 1024):.2f} GB freed.")
    if done < len(candidates):
        print()
        print("The rest are kept because something still needs them:")
        print("  a clip mid-render, or nothing published from that footage yet.")
    return 0


def _list() -> int:
    with session_scope() as session:
        assets = asset_store.recent(session)
        if not assets:
            print("No assets have been ingested.")
            return 0
        print(f"{'ASSET':38}  {'STATE':12}  {'SIZE':>10}  SOURCE")
        for asset in assets:
            size = "-" if asset.size_bytes is None else f"{asset.size_bytes:,}"
            source = asset.source_url or asset.extra.get("note") or "-"
            print(f"{asset.id!s:38}  {asset.state:12}  {size:>10}  {source}")
    return 0


def _set_subtitled(asset_id: uuid.UUID, *, carries: bool) -> int:
    """Record whether the footage already has its words in the picture.

    A person, because nothing else can tell. Burned subtitles are pixels, and no
    probe distinguishes them from any other pixels - so this is one look at the
    file, recorded once, and respected by every clip cut from it afterwards.

    It changes no clip that already exists. A plan records what it decided at
    the time it decided it, and re-planning is what ``--advance`` does.
    """
    with session_scope() as session:
        asset = asset_store.get(session, asset_id)
        asset.carries_subtitles = carries
        session.commit()

    if carries:
        print(f"{asset_id} already carries subtitles; templates will leave theirs off.")
    else:
        print(f"{asset_id} carries no subtitles; templates burn their own.")
    print("Clips already cut keep the plan they were cut with.")
    return 0


def _show(asset_id: uuid.UUID) -> int:
    with session_scope() as session:
        asset = asset_store.get(session, asset_id)
        print(f"Asset      {asset.id}")
        print(f"State      {asset.state}  ({asset.state_reason or 'no reason recorded'})")
        print(f"Media      {asset.media_type}  {_size(asset)}")
        print(f"Source     {asset.source_url or asset.extra.get('note') or '-'}")
        print(f"Campaign   {asset.campaign_id or '-'}")
        print(f"Storage    {asset.storage_key or '-'}")
        print(f"Checksum   {asset.checksum_sha256 or '-'}")
        if asset.carries_subtitles:
            print("Subtitles  burned into the footage; templates leave their own off")

        transcript = transcript_store.current(session, asset_id)
        if transcript is None:
            print("\nNo transcript.")
            return 0
        print(
            f"\nTranscript {transcript.model_id}  {transcript.language}  "
            f"{len(transcript.segments)} segment(s)"
        )

        moments = moment_store.for_asset(session, asset_id)
        if not moments:
            print("\nNo moments. Why is on the state above, in full.")
            guidance = _guidance(moments=0, segments=len(transcript.segments))
            if guidance:
                print(f"\n{guidance}")
            return 0
        print(f"\nMoments ({len(moments)}), best first:")
        for position, row in enumerate(moments, start=1):
            print(f"  {position}. {moment_store.render(row)}")
            excerpt = moment_store.excerpt_of(row)
            if excerpt:
                print(f"     {excerpt[:160]}")
    return 0


# =============================================================================
# Helpers
# =============================================================================


def _wire() -> None:
    """Wire the real adapters this command needs.

    Through the same function the worker calls, and that is the point rather
    than tidiness: this command's copy of the wiring was the *only* one for
    months, so the worker ran the asset machine with no storage, no fetcher and
    no transcriber and nobody noticed until seven real assets sat at ``STORED``
    with twenty-one spent sweep attempts between them. Two copies of a wiring
    is one copy that gets called and one that gets forgotten.
    """
    configure_content_from_settings(get_settings())


def _render_detection(result: DetectionResult) -> None:
    print(result.explain())
    if result.factors:
        print("\nFactors:")
        for factor in result.factors:
            print(f"  [{factor.impact.value}] {factor.label}")
            print(f"      {factor.detail}")
    if not result.moments:
        return
    print(f"\nMoments ({len(result.moments)}), best first:")
    for position, moment in enumerate(result.moments, start=1):
        print(f"  {position}. {moment.reason()}")
        for signal in moment.signals:
            print(
                f"       {signal.code.value:22} {signal.value}  x{signal.weight}  {signal.detail}"
            )


def _size(asset: Asset) -> str:
    if asset.size_bytes is None:
        return "size unknown"
    duration = "" if asset.duration_s is None else f", {asset.duration_s:.1f}s"
    return f"{asset.size_bytes:,} bytes{duration}"


if __name__ == "__main__":  # pragma: no cover - exercised as a subprocess
    raise SystemExit(main())
