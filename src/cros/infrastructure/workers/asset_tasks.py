"""The content pipeline (SPEC 22, SPEC 23).

Three steps carry a source video from a link the operator pasted to a ranked
list of spans worth cutting::

    REGISTERED -> DOWNLOADING -> STORED -> TRANSCRIBED -> INDEXED

``ingest_asset`` does the first two transitions, ``transcribe_asset`` the third,
``detect_moments`` the fourth. M4 takes over at ``INDEXED`` and cuts clips.

The shapes are the campaign pipeline's, for the campaign pipeline's reasons.

**A step that spends money is two transitions, not one.** The asset moves into
``DOWNLOADING`` and commits before a byte is fetched, so a crash mid-download
leaves something an operator can see and re-drive rather than a row that still
claims nothing has happened.

**No network call happens inside a transaction.** The download and the
transcription both run with no database locks held; the result is written in a
second, short transaction.

**Nothing is paid for twice.** The checksum is computed while the bytes stream
in, so a video CROS already holds is recognised before it is stored - and the
transcript is keyed on ``(asset, model)``, so an asset already transcribed by
this model is never sent to the GPU again.

**Providers are declared, never defaulted.** As in ``campaign_tasks``, leaving
one unset makes the step refuse. There is no fallback transcriber, because a
fallback that silently produced an empty transcript would produce an asset with
no moments and no explanation.
"""

from __future__ import annotations

import hashlib
import io
import uuid
from collections.abc import Sequence
from dataclasses import replace
from decimal import Decimal
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO, Final
from urllib.parse import urlsplit

from sqlalchemy.orm import Session

from cros.core.clock import Clock, SystemClock
from cros.core.content import DetectionResult
from cros.core.content.action import (
    DEFAULT_SEPARATION_S,
    ActionContext,
    detect_action,
    suits,
)
from cros.core.content.beat_judge import MAX_JUDGED, judge_request, parse_ratings
from cros.core.content.beats import detect_beats, with_judgement
from cros.core.domain.enums import AssetState, ClipState
from cros.core.domain.events import Actor, EventType
from cros.core.domain.rules_spec import ContentConstraints
from cros.core.errors import AgentOfflineError, CrosError, ProviderUnavailableError
from cros.core.logging import get_logger
from cros.core.policies import load_content_policy, load_render_policy
from cros.core.policies.content_loader import ContentPolicy
from cros.core.ports.llm import LLMClient
from cros.core.ports.loudness import LoudnessProbe
from cros.core.ports.media_fetch import FetchRequest, MediaFetcher
from cros.core.ports.storage import StorageProvider
from cros.core.ports.transcription import (
    Transcript,
    TranscriptionClient,
    TranscriptionRequest,
)
from cros.infrastructure.postgres.assets import asset_store
from cros.infrastructure.postgres.campaign_rules import campaign_rules_store
from cros.infrastructure.postgres.costs import cost_store
from cros.infrastructure.postgres.models import Asset
from cros.infrastructure.postgres.moments import moment_store
from cros.infrastructure.postgres.session import session_scope
from cros.infrastructure.postgres.transcripts import transcript_store
from cros.infrastructure.postgres.transitions import transition_service
from cros.infrastructure.workers.celery_app import celery_app
from cros.infrastructure.workers.guards import critical_task

logger = get_logger(__name__)

_SYSTEM = Actor.system("content_pipeline")

#: Where stored media lives in the bucket. Keyed by asset id rather than by
#: checksum: two assets can share bytes only through the checksum uniqueness
#: constraint, which means the second one never reaches a put.
STORAGE_PREFIX = "assets"

#: Container extensions CROS will ingest from a local file, and what each one
#: is. An unknown suffix is refused rather than guessed: a mislabelled asset
#: fails in FFmpeg in M4, where the cause is far less obvious than here.
MEDIA_TYPES: Final[dict[str, str]] = {
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".mkv": "video/x-matroska",
    ".webm": "video/webm",
    ".m4a": "audio/mp4",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".flac": "audio/flac",
}


#: The suffixes a pasted link may carry for CROS to treat it as footage.
#: Derived from :data:`MEDIA_TYPES` rather than listed again, so the two cannot
#: drift: a container CROS can ingest from disk is one it can ingest from a URL.
MEDIA_SUFFIXES: Final[frozenset[str]] = frozenset(MEDIA_TYPES)


def media_type_of_url(url: str) -> str | None:
    """The media type a URL *names*, by its extension, or ``None``.

    Decided before anything is requested, and that ordering is the whole
    point. Fetching first and asking the server what it sent would mean CROS
    reaching out to a page somebody pasted, which is exactly what reading a
    platform without its written consent looks like. A URL that ends in
    ``.mp4`` is a file the operator named; a URL that ends in nothing is a
    page, and is refused without a request being made.
    """
    suffix = PurePosixPath(urlsplit(url).path).suffix.lower()
    return MEDIA_TYPES.get(suffix)


def media_type_for(path: Path) -> str:
    """The media type of a local file, by extension. Refuses what it does not know."""
    media_type = MEDIA_TYPES.get(path.suffix.lower())
    if media_type is None:
        raise CrosError(
            "Unrecognised media file extension",
            path=str(path),
            known=sorted(MEDIA_TYPES),
            remediation="rename the file to its real container extension",
        )
    return media_type


# =============================================================================
# Provider wiring
# =============================================================================

_storage: StorageProvider | None = None
_fetcher: MediaFetcher | None = None
_transcriber: TranscriptionClient | None = None
_loudness: LoudnessProbe | None = None
_llm: LLMClient | None = None
_clock: Clock = SystemClock()


def configure_content(
    *,
    storage: StorageProvider | None = None,
    fetcher: MediaFetcher | None = None,
    transcriber: TranscriptionClient | None = None,
    loudness: LoudnessProbe | None = None,
    llm: LLMClient | None = None,
    clock: Clock | None = None,
) -> None:
    """Inject the providers the content pipeline runs against.

    Production wires MinIO, the HTTPS fetcher and a local faster-whisper client
    at start-up; tests wire fakes. Each is independent: an asset can be ingested
    with no transcriber configured, and the refusal arrives at the step that
    needs one rather than at start-up.

    ``llm`` is the judge that rates a spoken source's strong moments as it is
    indexed. Unwired, they are ranked by the detector alone.
    """
    global _storage, _fetcher, _transcriber, _loudness, _llm, _clock
    if storage is not None:
        _storage = storage
    if fetcher is not None:
        _fetcher = fetcher
    if transcriber is not None:
        _transcriber = transcriber
    if loudness is not None:
        _loudness = loudness
    if llm is not None:
        _llm = llm
    if clock is not None:
        _clock = clock


def reset_content() -> None:
    """Unwire everything, so the pipeline refuses to run. Tests and shutdown."""
    global _storage, _fetcher, _transcriber, _loudness, _llm, _clock
    _storage = _fetcher = _transcriber = _loudness = _llm = None
    _clock = SystemClock()


def _require_storage() -> StorageProvider:
    if _storage is None:
        raise CrosError(
            "No object storage is configured",
            remediation="call configure_content(storage=...) during start-up",
        )
    return _storage


def _require_fetcher() -> MediaFetcher:
    if _fetcher is None:
        raise CrosError(
            "No media fetcher is configured, so a URL cannot be downloaded",
            remediation="call configure_content(fetcher=...) during start-up",
        )
    return _fetcher


def _require_transcriber() -> TranscriptionClient:
    if _transcriber is None:
        raise CrosError(
            "No transcription client is configured",
            remediation=(
                "call configure_content(transcriber=...) during start-up; there is no "
                "default, because a default that produced an empty transcript would "
                "produce an asset with no moments and no reason why"
            ),
        )
    return _transcriber


# =============================================================================
# 1. Ingest
# =============================================================================


def ingest_from_drive(
    link: str,
    *,
    campaign_id: uuid.UUID | None = None,
    note: str = "",
    max_bytes: int | None = None,
) -> list[dict[str, Any]]:
    """Take a Drive link and turn what it points at into assets.

    This is how source material actually arrives on the campaigns this system
    is for: an organiser shares a folder, and the operator has a link. A folder
    yields its videos and a file link yields that file, and each one becomes an
    asset exactly as a local file would - the difference is only where the
    bytes came from.

    **Downloads are one at a time and reported per file.** A folder of footage
    is gigabytes; failing the whole batch because the fourth file is a Google
    Doc somebody dropped in would throw away three good downloads. Each entry
    in the returned list carries either an ``asset_id`` or an ``error``.

    ``max_bytes`` is the caller's ceiling, checked against Drive's own reported
    size *before* the download. A file whose size Drive does not report is
    downloaded, because "unknown" is not "too big" and refusing it would refuse
    everything Drive generates.
    """
    from cros.core.config import get_settings
    from cros.infrastructure.drive import GoogleDriveMedia, parse_drive_link

    target = parse_drive_link(link)
    # The grant, not the briefs folder: the link says which folder to read.
    client_id, secret, refresh = get_settings().require_drive_grant()

    outcomes: list[dict[str, Any]] = []
    with GoogleDriveMedia(
        client_id=client_id, client_secret=secret, refresh_token=refresh
    ) as drive:
        found = drive.resolve(target)
        if not found:
            raise CrosError(
                "That Drive folder has no video in it",
                remediation="Check the link, or point CROS straight at the file.",
            )

        # A Google Doc, Sheet or Slides deck has no bytes to download, and
        # Drive says so with a 403 about binary content. Attempting it turned
        # the ordinary case - the operator pastes a link to the campaign's
        # rules - into a message that named a permission failure on the file
        # whose text had just been read as the brief. Dropped here instead, so
        # the answer is "there was no footage", which is what happened.
        downloadable = [item for item in found if not item.is_native]
        if not downloadable:
            raise CrosError(
                "There is no footage behind that link, only a Google document",
                remediation=(
                    "Its text is read as the brief - there is no file to store. "
                    "Point CROS at the folder holding the footage."
                ),
            )

        for item in downloadable:
            if max_bytes is not None and item.size is not None and item.size > max_bytes:
                outcomes.append(
                    {"name": item.name, "error": f"{item.size // (1024 * 1024)} MB is over the cap"}
                )
                continue
            try:
                data = drive.bytes_of(item.file_id)
                outcomes.append(
                    _store_downloaded(
                        data,
                        media_type=item.mime_type,
                        campaign_id=campaign_id,
                        note=note or f"Google Drive: {item.name}",
                        name=item.name,
                    )
                )
            except CrosError as exc:
                outcomes.append({"name": item.name, "error": str(exc)})
    return outcomes


def _store_downloaded(
    data: bytes,
    *,
    media_type: str,
    campaign_id: uuid.UUID | None,
    note: str,
    name: str,
) -> dict[str, Any]:
    """Register and store one downloaded file, and say what became of it."""
    import tempfile
    from pathlib import Path

    asset_id = register_asset(media_type=media_type, campaign_id=campaign_id, note=note)
    with tempfile.TemporaryDirectory(prefix="cros-drive-") as folder:
        # **The suffix is not cosmetic and this line was a real defect.** The
        # temporary file was called ``download.bin``, and ``ingest_asset``
        # identifies media by extension - so every file taken from Drive was
        # downloaded in full, written to disk, and then refused for having no
        # recognised extension. It cost four downloads to find, because the
        # refusal comes after the bytes.
        path = Path(folder) / f"download{_suffix_for(name, media_type)}"
        path.write_bytes(data)
        result = ingest_asset(asset_id, local_path=path)
    return {"name": name, "asset_id": str(asset_id), "bytes": len(data), **result}


def _suffix_for(name: str, media_type: str) -> str:
    """The container extension to write this download under.

    Drive is asked for a file's ``name`` and its ``mimeType`` and both are
    usable, so both are tried: the name first, because an operator's ``.mov``
    is a fact about the bytes while a MIME type is a label Drive applied, and
    the two disagree often enough to matter.

    Neither is *trusted* - the extension only has to be one CROS knows, and
    what the file actually is remains FFmpeg's answer to give. An unrecognised
    pair still raises, in ``media_type_for``, which is where an operator who
    handed over a ``.pages`` file should be told so.
    """
    from pathlib import PurePosixPath

    suffix = PurePosixPath(name).suffix.lower()
    if suffix in MEDIA_TYPES:
        return suffix
    for known, mime in MEDIA_TYPES.items():
        if mime == media_type:
            return known
    # Neither says anything CROS knows: keep the original behaviour, which is
    # to be refused by name a moment later rather than guessed at here.
    return suffix or ".bin"


def register_asset(
    *,
    media_type: str,
    source_url: str | None = None,
    campaign_id: uuid.UUID | None = None,
    note: str | None = None,
    clip_template: str | None = None,
) -> uuid.UUID:
    """Create an asset row in ``REGISTERED`` and return its id.

    Not guarded by the kill switch, and deliberately: writing down where a video
    came from costs nothing, touches nothing and can be done while the system is
    stopped. What the switch stops is :func:`ingest_asset`, which is the step
    that reaches out.
    """
    extra: dict[str, Any] = {}
    if note:
        extra["note"] = note
    if clip_template:
        # Which template this footage is cut with, when it was named where the
        # footage was handed over. A campaign can say the same thing for all of
        # its assets; this is for the operator who pastes a link and a word and
        # does not want to hold a campaign id in their head to do it.
        extra["clip_template"] = clip_template
    with session_scope() as session:
        asset = asset_store.register(
            session,
            media_type=media_type,
            source_url=source_url,
            campaign_id=campaign_id,
            extra=extra,
        )
        asset_id = asset.id
        logger.info(
            "asset.registered",
            asset_id=str(asset_id),
            campaign_id=str(campaign_id) if campaign_id else None,
            source_url=source_url,
        )
    return asset_id


def ingest_asset(asset_id: uuid.UUID, *, local_path: Path | None = None) -> dict[str, Any]:
    """REGISTERED -> DOWNLOADING -> STORED, or -> FAILED.

    Two sources, both explicit. ``local_path`` reads a file the operator already
    has, which involves no network and no URL validation - they typed the path.
    Everything else needs ``source_url``, which goes through the SSRF-checked,
    address-pinned fetcher.

    A duplicate is not an error: the same video arriving from a second link
    finds the first asset by checksum, fails to store twice, and the second row
    goes to ``FAILED`` naming the winner. Deduplication is the checksum's unique
    constraint; this is the explanation the operator reads.
    """
    with session_scope() as session:
        asset = asset_store.get(session, asset_id)
        _require_asset_state(asset, AssetState.REGISTERED)
        source_url = asset.source_url
        if local_path is None and not source_url:
            raise CrosError(
                "asset has no source to ingest from",
                entity_type="asset",
                entity_id=str(asset_id),
                remediation="pass local_path, or register the asset with a source_url",
            )
        transition_service.transition(
            session,
            entity_type="asset",
            entity_id=asset_id,
            to_state=AssetState.DOWNLOADING,
            expected_from=AssetState.REGISTERED,
            actor=_SYSTEM,
            reason=(f"Reading {local_path}" if local_path else f"Downloading {source_url}"),
        )

    # Outside the transaction: this is the network call, and it is the slow one.
    storage = _require_storage()
    try:
        if local_path is not None:
            payload, checksum, size, media_type = _read_local(local_path)
            origin: dict[str, Any] = {"local_path": str(local_path)}
            usage = None
        else:
            call = _require_fetcher().fetch(FetchRequest(url=str(source_url)))
            fetched = call.result
            payload = fetched.content
            checksum = fetched.checksum_sha256
            size = fetched.size_bytes
            media_type = fetched.content_type
            origin = {
                "requested_url": fetched.requested_url,
                "final_url": fetched.final_url,
                "addresses": list(fetched.addresses),
            }
            usage = call.usage
    except CrosError as exc:
        return _fail_asset(asset_id, reason=f"Ingestion failed: {exc}")

    with session_scope() as session:
        asset = asset_store.get(session, asset_id)
        duplicate = asset_store.find_by_checksum(session, checksum)
        if duplicate is not None and duplicate.id != asset_id:
            return _fail_asset(
                asset_id,
                reason=(
                    f"These exact bytes are already stored as asset {duplicate.id}; "
                    "nothing was uploaded and nothing will be transcribed twice."
                ),
                session=session,
                output={"duplicate_of": str(duplicate.id), "checksum_sha256": checksum},
            )

        key = f"{STORAGE_PREFIX}/{asset_id}/source"
        stored = storage.put(
            key,
            payload,
            content_type=media_type,
            metadata={"asset_id": str(asset_id), "checksum_sha256": checksum},
        )
        asset_store.record_stored(
            session,
            asset,
            storage_key=stored.key,
            checksum=checksum,
            size_bytes=size,
            media_type=media_type,
        )
        if usage is not None:
            cost_store.record(
                session,
                usage,
                asset_id=asset_id,
                fallback_identity={"asset": asset_id, "purpose": "media_fetch"},
            )

        transition_service.transition(
            session,
            entity_type="asset",
            entity_id=asset_id,
            to_state=AssetState.STORED,
            expected_from=AssetState.DOWNLOADING,
            actor=_SYSTEM,
            reason=f"Stored {size} bytes of {media_type} at {stored.key}.",
            event_type=EventType.ASSET_INGESTED,
            output={
                "storage_key": stored.key,
                "checksum_sha256": checksum,
                "size_bytes": size,
                "media_type": media_type,
                **origin,
            },
        )

    logger.info("asset.stored", asset_id=str(asset_id), size_bytes=size, media_type=media_type)
    return {
        "asset_id": str(asset_id),
        "state": AssetState.STORED.value,
        "checksum_sha256": checksum,
        "size_bytes": size,
    }


# =============================================================================
# 2. Transcribe
# =============================================================================


def transcribe_asset(asset_id: uuid.UUID) -> dict[str, Any]:
    """STORED -> TRANSCRIBED, or -> FAILED.

    The one step in M3 that costs anything, so it is the one with a cache. An
    asset already transcribed by this model returns the stored transcript and
    calls no provider - which also makes the step safe to re-drive after a crash
    between the provider call and the transition.
    """
    transcriber = _require_transcriber()
    model_id = transcriber.model_id

    with session_scope() as session:
        asset = asset_store.get(session, asset_id)
        _require_asset_state(asset, AssetState.STORED)
        if not asset.storage_key:
            raise CrosError(
                "asset is STORED but carries no storage key",
                entity_type="asset",
                entity_id=str(asset_id),
            )
        storage_key = asset.storage_key
        cached = transcript_store.find(session, asset_id=asset_id, model_id=model_id)
        if cached is not None:
            stored = transcript_store.transcript_of(cached)
            logger.info("transcribe_asset.cache_hit", asset_id=str(asset_id), model_id=model_id)
            return _finish_transcription(
                session,
                asset_id,
                transcript_id=cached.id,
                segments=len(stored.segments),
                duration_s=stored.duration_s,
                language=stored.language,
                model_id=model_id,
                cached=True,
            )

    # Outside the transaction: minutes of GPU, and no lock is held for them.
    try:
        call = transcriber.transcribe(TranscriptionRequest(storage_key=storage_key))
    except ProviderUnavailableError:
        # Not a failed asset. The model is missing, the weights would not load
        # or the GPU refused the compute type - none of which is a statement
        # about the media. It stays in STORED, and the walk reports the reason;
        # burning the asset would mean re-ingesting the same file to retry once
        # the provider is back.
        raise
    except CrosError as exc:
        return _fail_asset(asset_id, reason=f"Transcription failed: {exc}")

    transcript = call.result

    with session_scope() as session:
        asset = asset_store.get(session, asset_id)
        row = transcript_store.save(session, asset_id=asset_id, transcript=transcript)
        asset_store.record_duration(session, asset, transcript.duration_s)
        cost_store.record(
            session,
            call.usage,
            asset_id=asset_id,
            fallback_identity={"asset": asset_id, "purpose": "transcription"},
        )
        return _finish_transcription(
            session,
            asset_id,
            transcript_id=row.id,
            segments=len(transcript.segments),
            duration_s=transcript.duration_s,
            language=transcript.language,
            model_id=model_id,
            cached=False,
        )


def _finish_transcription(
    session: Session,
    asset_id: uuid.UUID,
    *,
    transcript_id: uuid.UUID,
    segments: int,
    duration_s: float,
    language: str,
    model_id: str,
    cached: bool,
) -> dict[str, Any]:
    transition_service.transition(
        session,
        entity_type="asset",
        entity_id=asset_id,
        to_state=AssetState.TRANSCRIBED,
        expected_from=AssetState.STORED,
        actor=Actor.provider(model_id),
        reason=(
            f"{segments} segment(s) of {language} over {duration_s:.1f}s"
            f"{' (from cache)' if cached else ''}."
        ),
        event_type=EventType.ASSET_TRANSCRIBED,
        output={
            "transcript_id": str(transcript_id),
            "model_id": model_id,
            "language": language,
            "segments": segments,
            "duration_s": duration_s,
            "cached": cached,
        },
    )
    return {
        "asset_id": str(asset_id),
        "state": AssetState.TRANSCRIBED.value,
        "transcript_id": str(transcript_id),
        "segments": segments,
        "cached": cached,
    }


# =============================================================================
# 3. Detect moments
# =============================================================================


def detect_moments(asset_id: uuid.UUID) -> dict[str, Any]:
    """TRANSCRIBED -> INDEXED.

    Finding nothing is a normal outcome, not a failure. An asset whose speech
    never fills the clip window is indexed with an empty index and the factors
    that say why; sending it to ``FAILED`` would claim the media is broken when
    what happened is that the detector looked and found nothing.

    The clip window comes from the campaign's own brief when the asset belongs
    to one. An asset ingested without a campaign is detected against the policy
    defaults, and the result says so.
    """
    policy = load_content_policy()

    with session_scope() as session:
        asset = asset_store.get(session, asset_id)
        _require_asset_state(asset, AssetState.TRANSCRIBED)

        already = moment_store.count_for(
            session, asset_id=asset_id, detector_version=policy.detector_version
        )
        if already:
            raise CrosError(
                "asset already has moments from this detector",
                entity_type="asset",
                entity_id=str(asset_id),
                detector_version=policy.detector_version,
                moment_count=already,
                remediation=(
                    "bump detector_version in content_policy.yaml to detect again; "
                    "moments are never overwritten because a published clip names one"
                ),
            )

        row = transcript_store.require(session, asset_id)
        transcript = transcript_store.transcript_of(row)
        constraints = _constraints_for(session, asset)

        result = _detect(asset, transcript, policy=policy, constraints=constraints)
        moment_store.record(session, asset_id=asset_id, transcript_id=row.id, result=result)

        transition_service.transition(
            session,
            entity_type="asset",
            entity_id=asset_id,
            to_state=AssetState.INDEXED,
            expected_from=AssetState.TRANSCRIBED,
            actor=_SYSTEM,
            reason=result.explain(),
            event_type=EventType.MOMENT_DETECTED,
            policy_version=result.policy_version,
            output=result.payload(),
        )
        logger.info(
            "asset.indexed",
            asset_id=str(asset_id),
            moments=len(result.moments),
            candidates=result.candidates_considered,
            detector_version=result.detector_version,
        )
        return {
            "asset_id": str(asset_id),
            "state": AssetState.INDEXED.value,
            "moments": len(result.moments),
            "candidates_considered": result.candidates_considered,
            "detector_version": result.detector_version,
        }


def _detect(
    asset: Asset,
    transcript: Transcript,
    *,
    policy: ContentPolicy,
    constraints: ContentConstraints | None,
    book: bool = True,
) -> DetectionResult:
    """Run whichever detector suits this footage.

    **Two detectors, chosen rather than chained.** The transcript one enumerates
    candidates at sentence boundaries; ninety seconds of Call of Duty
    multiplayer transcribes to one segment - "Reloading!" - so it correctly
    finds nothing, the asset indexes empty, and no clip is ever made. Nothing
    is broken anywhere in that, which is exactly why it went unnoticed until
    somebody asked why the bot had not made the video.

    The choice is on *words per second of runtime* and not on silence: footage
    can be deafening and have nobody talking over it, and that is the whole
    case this exists for. It is recorded as a factor on the result either way,
    so a bad cut can be traced to the detector that chose it.

    Falling back to the sound when the probe is unwired would be wrong in the
    other direction, so it does not: an asset that cannot be measured keeps the
    transcript detector's honest empty answer rather than getting a worse one.
    """
    # Words, not seconds of segment. See ``suits``: a decoder that merges a
    # long sparse stretch into one span makes a duration-based count report a
    # third of a gameplay reel as speech, and the figure looks measured.
    words = sum(len(segment.text.split()) for segment in transcript.segments)
    # The asset's own runtime, not only the transcript's. A transcript's
    # duration is where its last segment ends, so footage with no speech at all
    # - a game trailer under music - measured 0s and skipped the one detector
    # written for it (STRANGER THAN HEAVEN, 2026-10-31: 55.4s, 0 segments).
    media_s = Decimal(str(max(transcript.duration_s, asset.duration_s or 0.0)))
    # ``storage_key`` is nullable on the row and cannot be null at this point -
    # an asset reaches TRANSCRIBED only after its bytes are stored - but the
    # type says otherwise and a guess here would be a crash inside a worker.
    if _loudness is not None and media_s > 0 and asset.storage_key:
        try:
            envelope = _loudness.envelope(
                asset.storage_key, start_s=Decimal("0"), end_s=media_s
            ).result
        except AgentOfflineError:
            # The maker's PC is gone, not the measurement: falling back to the
            # transcript detector would index this footage worse than it is.
            raise
        except CrosError as exc:
            logger.warning("asset.loudness_probe_failed", asset_id=str(asset.id), error=str(exc))
        else:
            if suits(envelope, words=words, media_s=media_s):
                logger.info(
                    "asset.detecting_on_sound",
                    asset_id=str(asset.id),
                    words=words,
                    media_s=str(media_s),
                )
                return detect_action(
                    envelope,
                    ActionContext(
                        now=_clock.now(),
                        policy=policy,
                        constraints=constraints,
                        separation_s=separation_for(media_s),
                    ),
                )

    gate = load_render_policy().originality
    found = detect_beats(
        transcript,
        policy=policy,
        now=_clock.now(),
        constraints=constraints,
        max_s=int(gate.max_straight_run_s),
        gap_s=gate.join_gap_s,
    )
    return _judged(found, asset_id=asset.id, book=book)


def _judged(result: DetectionResult, *, asset_id: uuid.UUID, book: bool) -> DetectionResult:
    """The strong moments re-ranked by the model judge, or as the detector ranked them.

    The best :data:`MAX_JUDGED` are read by the model and their scores blended
    half each with its rating. A judge that is unwired, unreachable or answers
    badly leaves the detector's ranking standing and says so in the log: a
    failed opinion is not a verdict, and the index the detector alone would
    write is still an index. ``book`` is false for a preview, which writes
    nothing - not even the record that a free call happened.
    """
    if _llm is None or len(result.moments) < 2:
        return result
    offered = result.moments[:MAX_JUDGED]
    try:
        call = _llm.complete(judge_request(offered))
        ratings = parse_ratings(call.result, judged=len(offered))
    except CrosError as exc:
        logger.warning("asset.moment_judge_failed", asset_id=str(asset_id), error=str(exc))
        return result
    if book:
        # Booked even at zero: a free judgement is still a call that happened.
        with session_scope() as session:
            cost_store.record(
                session,
                call.usage,
                fallback_identity={"asset": str(asset_id), "purpose": "moment_judge"},
                asset_id=asset_id,
            )
    logger.info(
        "asset.moments_judged", asset_id=str(asset_id), model=_llm.model_id, moments=len(offered)
    )
    return replace(
        result, moments=(*with_judgement(offered, ratings), *result.moments[MAX_JUDGED:])
    )


def redetect_empty(asset_id: uuid.UUID) -> dict[str, Any]:
    """Detect again on an INDEXED asset whose index is empty. Stays INDEXED.

    INDEXED has no way back to TRANSCRIBED, so an asset indexed empty by a
    detector bug kept its empty index for ever - the STRANGER THAN HEAVEN
    trailer was, because footage with no speech measured 0s and skipped the
    sound detector. Only an *empty* index is re-detected: moments are never
    overwritten or duplicated, because a published clip names one.
    """
    policy = load_content_policy()
    with session_scope() as session:
        asset = asset_store.get(session, asset_id)
        _require_asset_state(asset, AssetState.INDEXED)
        already = moment_store.count_for(
            session, asset_id=asset_id, detector_version=policy.detector_version
        )
        if already:
            raise CrosError(
                "asset already has moments from this detector",
                entity_type="asset",
                entity_id=str(asset_id),
                moment_count=already,
                remediation="bump detector_version in content_policy.yaml to detect again",
            )
        row = transcript_store.require(session, asset_id)
        result = _detect(
            asset,
            transcript_store.transcript_of(row),
            policy=policy,
            constraints=_constraints_for(session, asset),
        )
        moment_store.record(session, asset_id=asset_id, transcript_id=row.id, result=result)
    logger.info("asset.redetected", asset_id=str(asset_id), moments=len(result.moments))
    return {"asset_id": str(asset_id), "moments": len(result.moments)}


#: How many distinct cuts a short file must have room for. The 12s separation
#: was set on four-minute gameplay; on the 55s STRANGER THAN HEAVEN trailer it
#: left room for four positions, the score floor kept two, and an edit of two
#: passages is refused as a trim by the originality gate.
_SHORT_MEDIA_CUTS = Decimal("7")


def separation_for(media_s: Decimal) -> Decimal:
    """How far apart two sound-cut moments start, for media this long.

    Unchanged from the detector's default on anything over ~84s; tighter only on
    a file too short to hold seven cuts that far apart.
    """
    return min(DEFAULT_SEPARATION_S, (media_s / _SHORT_MEDIA_CUTS).quantize(Decimal("0.1")))


def preview_moments(asset_id: uuid.UUID) -> DetectionResult:
    """Run the detector and write nothing.

    A genuine preview, not an approximation of one: both detectors are pure, so
    the same inputs and the same policy produce exactly the moments a real run
    would store. It is what ``--dry-run`` uses to check a policy change against
    real assets before letting anything transition.

    **Through the same choice ``detect_moments`` makes**, which it briefly was
    not: when the action detector was added this still called the transcript
    one directly, so a preview of gameplay showed spans a real run would never
    produce. A preview that previews something else is worse than none - it is
    the thing an operator checks a policy change against.
    """
    policy = load_content_policy()
    with session_scope() as session:
        asset = asset_store.get(session, asset_id)
        row = transcript_store.require(session, asset_id)
        return _detect(
            asset,
            transcript_store.transcript_of(row),
            policy=policy,
            constraints=_constraints_for(session, asset),
            book=False,
        )


# =============================================================================
# Shared helpers
# =============================================================================


def _constraints_for(session: Session, asset: Asset) -> ContentConstraints | None:
    """The brief's content constraints, when a campaign owns this asset.

    ``None`` rather than an empty ``ContentConstraints``: the detector treats
    the two differently, disclosing "no brief length was stated" in the first
    case, and an asset ingested for no campaign genuinely has no brief.
    """
    if asset.campaign_id is None:
        return None
    row = campaign_rules_store.current(session, asset.campaign_id)
    if row is None:
        return None
    return campaign_rules_store.spec_of(row).content


def _require_asset_state(asset: Asset, expected: AssetState) -> None:
    """Fail before doing work when the asset is not where we expect.

    ``transition`` would catch this too, but only after the download or the
    transcription had already been paid for. This is the cheap check.
    """
    if asset.state != expected.value:
        raise CrosError(
            "asset is not in the expected state",
            entity_type="asset",
            entity_id=str(asset.id),
            expected=expected.value,
            actual=asset.state,
        )


def _read_local(path: Path) -> tuple[BinaryIO, str, int, str]:
    """Read an operator-supplied file into memory with its digest.

    No URL validation and no SSRF guard, because there is no request: the
    operator named a path on the machine CROS runs on.
    """
    media_type = media_type_for(path)
    try:
        payload = path.read_bytes()
    except OSError as exc:
        raise CrosError("Cannot read the media file", path=str(path), error=str(exc)) from exc
    if not payload:
        raise CrosError("The media file is empty", path=str(path))
    return io.BytesIO(payload), hashlib.sha256(payload).hexdigest(), len(payload), media_type


def retry_asset(asset_id: uuid.UUID, *, by: str) -> dict[str, Any]:
    """FAILED -> STORED, for an operator who fixed whatever broke.

    **Only where the bytes are still in the bucket.** That is the whole
    precondition, and it is checked against object storage rather than against
    ``storage_key`` being non-empty: a key that names an object somebody has
    since deleted would put the asset back in ``STORED`` and fail again at the
    next step, one download later, with a worse message.

    Nothing automatic reaches this. The walk has no step keyed on ``FAILED``,
    so an asset only ever comes back here because a person typed its id -
    which is also why the reason recorded names them.

    A ``FAILED`` row with no stored object is refused rather than reset: the
    remedy there is to register the source again, which is what
    :func:`_fail_asset` has always said, and a reset would only produce a
    ``STORED`` asset with nothing under it.
    """
    storage = _require_storage()
    with session_scope() as session:
        asset = asset_store.get(session, asset_id)
        _require_asset_state(asset, AssetState.FAILED)
        if not asset.storage_key or not storage.exists(asset.storage_key):
            raise CrosError(
                "That asset has no stored media, so there is nothing to retry",
                remediation=(
                    "register the source again - `--file`, `--url` or `--from-drive` - "
                    "or `--discard` this row if the media is gone for good"
                ),
                entity_type="asset",
                entity_id=str(asset_id),
            )
        was = asset.state_reason or "no reason recorded"
        transition_service.transition(
            session,
            entity_type="asset",
            entity_id=asset_id,
            to_state=AssetState.STORED,
            expected_from=AssetState.FAILED,
            actor=Actor.human(by),
            reason=f"Retried by hand. It had failed with: {was}",
        )
    logger.info("asset.retried", asset_id=str(asset_id), by=by)
    return {"asset_id": str(asset_id), "state": AssetState.STORED.value, "was": was}


#: Clip states that mean the work is over, one way or another. Anything else
#: is a clip that may still be rendered, re-rendered or re-cut, and every one
#: of those reads the source video again.
_CLIP_FINISHED: Final[frozenset[str]] = frozenset(
    {
        ClipState.PUBLISHED.value,
        ClipState.QC_FAILED.value,
        ClipState.HUMAN_REJECTED.value,
        ClipState.PUBLISH_FAILED.value,
        ClipState.KILLED.value,
    }
)


def reclaim_refusal(clip_states: Sequence[str]) -> str | None:
    """Why this asset's bytes must be kept, or ``None`` to let them go.

    Split out from the deletion so the rule can be read and tested without a
    database. It is the whole of the decision.
    """
    if ClipState.PUBLISHED.value not in clip_states:
        # Not the same as "no clip is pending". An asset whose only clip was
        # rejected is one the operator may still re-cut, and deleting its
        # source would answer their next attempt with a missing object.
        return "nothing has been published from it yet"
    unfinished = sorted({state for state in clip_states if state not in _CLIP_FINISHED})
    if unfinished:
        return "a clip is still in flight: " + ", ".join(unfinished)
    return None


def reclaim_asset(asset_id: uuid.UUID, *, force: bool = False) -> dict[str, Any]:
    """Delete a source video's bytes once it has produced a published clip.

    **Source footage is the largest thing CROS stores and the shortest-lived
    thing it needs.** A campaign hands out gigabytes, one or two clips are cut
    from it, and after those are live the original is dead weight in the
    bucket - but nothing deleted it, so the bucket only ever grew.

    Two conditions, and the second is the one worth arguing about:

    1. **Something was published from it.** Not merely "no clip is pending":
       an asset whose only clip was rejected is an asset the operator may
       still re-cut, and deleting its source would answer their next attempt
       with a missing object rather than a video.
    2. **Nothing is still in flight.** A clip that has not finished will read
       these bytes again, at render or at a re-render after a QC failure.

    **The row is kept, and that is not tidiness.** It holds the checksum, and
    the checksum is what stops the same footage being downloaded, stored and
    transcribed a second time - so deleting the row would make the reclaim pay
    for itself again on the next ingest. ``PURGED`` already means exactly
    this: the bytes are gone, the record is not.
    """
    from cros.infrastructure.postgres.clips import clip_store

    with session_scope() as session:
        asset = asset_store.get(session, asset_id)
        key = asset.storage_key
        freed = asset.size_bytes or 0
        was = asset.state

        if was == AssetState.PURGED.value:
            return {"asset_id": str(asset_id), "reclaimed": False, "why": "already purged"}

        states = [clip.state for clip in clip_store.for_asset(session, asset_id)]
        refusal = None if force else reclaim_refusal(states)
        if refusal is not None:
            return {"asset_id": str(asset_id), "reclaimed": False, "why": refusal}

        if key:
            # Deleted before the transition, so a crash between the two leaves
            # a row that still claims to hold bytes it has - never the reverse,
            # which would be a row pointing at nothing.
            _require_storage().delete(key)

        transition_service.transition(
            session,
            entity_type="asset",
            entity_id=asset_id,
            to_state=AssetState.PURGED,
            expected_from=was,
            actor=_SYSTEM,
            reason=(
                "Source reclaimed: every clip cut from it has finished and one is live. "
                "The checksum is kept so the same footage is never paid for twice."
            ),
        )

    logger.info("asset.reclaimed", asset_id=str(asset_id), freed_bytes=freed, key=key)
    return {"asset_id": str(asset_id), "reclaimed": True, "freed_bytes": freed}


def reclaim_sources_for_clip(clip_id: uuid.UUID) -> dict[str, Any]:
    """Try to reclaim the source behind one clip. Never raises.

    Called after a publication succeeds, where it is a housekeeping step and
    not the point: a bucket that failed to shrink must never turn a post that
    went live into an error.
    """
    from cros.infrastructure.postgres.clips import clip_store

    try:
        with session_scope() as session:
            clip = clip_store.get(session, clip_id)
            asset_id = clip.asset_id
        if asset_id is None:
            return {"reclaimed": False, "why": "the clip has no source asset"}
        return reclaim_asset(asset_id)
    except Exception as exc:  # pragma: no cover - housekeeping never fails a publish
        logger.info("asset.reclaim_failed", clip_id=str(clip_id), error=str(exc))
        return {"reclaimed": False, "why": str(exc)}


def discard_asset(asset_id: uuid.UUID, *, reason: str, by: str) -> dict[str, Any]:
    """FAILED -> PURGED, for a row whose media is never coming back.

    Not a "mark as seen" button, which the announcer refuses on purpose and
    which would turn a fault into a chore. ``PURGED`` already means *the bytes
    are gone*, and for these rows it is simply true: four of the first ones to
    use this had been registered, refused at ingestion for an extension bug
    fixed a fortnight earlier, and never stored a byte.

    The reason is required rather than defaulted. A closed fault with no
    account of why is indistinguishable a month later from one that was
    swept under the carpet.
    """
    with session_scope() as session:
        asset = asset_store.get(session, asset_id)
        _require_asset_state(asset, AssetState.FAILED)
        was = asset.state_reason or "no reason recorded"
        transition_service.transition(
            session,
            entity_type="asset",
            entity_id=asset_id,
            to_state=AssetState.PURGED,
            expected_from=AssetState.FAILED,
            actor=Actor.human(by),
            reason=f"Closed by hand: {reason}. It had failed with: {was}",
        )
    logger.info("asset.discarded", asset_id=str(asset_id), by=by, reason=reason)
    return {"asset_id": str(asset_id), "state": AssetState.PURGED.value, "was": was}


def _fail_asset(
    asset_id: uuid.UUID,
    *,
    reason: str,
    session: Session | None = None,
    output: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Move an asset to FAILED, in the caller's transaction or its own.

    ``FAILED`` is where the pipeline stops and not where the operator does.
    Nothing automatic leaves it - no step is keyed on it - but
    :func:`retry_asset` puts one back to ``STORED`` when the bytes survived,
    and :func:`discard_asset` closes one whose media is gone. The failed row
    itself is never rewritten: both of those are transitions with their own
    audit events, so what happened stays on the record.
    """

    def _apply(active: Session) -> None:
        current = asset_store.get(active, asset_id).state
        transition_service.transition(
            active,
            entity_type="asset",
            entity_id=asset_id,
            to_state=AssetState.FAILED,
            expected_from=current,
            actor=_SYSTEM,
            reason=reason,
            output=output or {},
        )

    if session is not None:
        _apply(session)
    else:
        with session_scope() as own:
            _apply(own)

    logger.warning("asset.failed", asset_id=str(asset_id), reason=reason)
    return {"asset_id": str(asset_id), "state": AssetState.FAILED.value, "reason": reason}


# =============================================================================
# Kill-switch-guarded entry points
# =============================================================================

ingest_asset_guarded = critical_task("ingest_asset")(ingest_asset)
transcribe_asset_guarded = critical_task("transcribe_asset")(transcribe_asset)
detect_moments_guarded = critical_task("detect_moments")(detect_moments)


@celery_app.task(name="cros.critical.ingest_asset")
def ingest_asset_task(asset_id: str) -> dict[str, Any]:
    return ingest_asset_guarded(uuid.UUID(asset_id))


@celery_app.task(name="cros.critical.transcribe_asset")
def transcribe_asset_task(asset_id: str) -> dict[str, Any]:
    return transcribe_asset_guarded(uuid.UUID(asset_id))


@celery_app.task(name="cros.critical.detect_moments")
def detect_moments_task(asset_id: str) -> dict[str, Any]:
    return detect_moments_guarded(uuid.UUID(asset_id))


@celery_app.task(name="cros.critical.retry_asset")
def retry_asset_task(asset_id: str) -> dict[str, Any]:
    """Reopen one failed asset and carry it as far as it now goes.

    Registered for the montage page, which is the first thing other than a
    typed command that can ask for it. The walk is not optional here for the
    same reason it is not optional in the CLI: an operator who fixed what broke
    wants the asset transcribed, not parked one state further on.

    ``by`` names the board rather than a person. ``board_user_id`` is who an
    audit row is stamped with elsewhere, and this reason is not an audit row -
    it is the sentence on the asset saying what reopened it.
    """
    from cros.infrastructure.workers.pipeline import advance_asset

    identifier = uuid.UUID(asset_id)
    outcome = retry_asset(identifier, by="board")
    walk = advance_asset(identifier)
    return {
        "asset_id": asset_id,
        "was": outcome["was"],
        "state": walk.finished_in,
        "visited": list(walk.visited),
        "error": walk.error,
    }


@celery_app.task(name="cros.critical.ingest_from_drive")
def ingest_from_drive_task(
    *, link: str, campaign_id: str | None = None, note: str = ""
) -> list[dict[str, Any]]:
    """Resolve a Drive link and register what it points at.

    One task for the whole job, not one per file, because what becomes an asset
    is only known once the folder has been resolved - a link can be a folder of
    forty videos - and the process that holds the link has no reason to load a
    Drive client to find out.

    **And then each one is walked.** :func:`ingest_from_drive` carries a file to
    ``STORED`` and stops there, which is right for a CLI run that prints what it
    stored and wrong for a button: an operator who pastes a folder link is
    asking for clips, not for four rows sitting on transcription. So every
    asset it created is queued for the rest of the walk, one task each, which is
    also what keeps a folder of forty from being one task that dies on the
    thirty-ninth.
    """
    outcomes = ingest_from_drive(
        link,
        campaign_id=uuid.UUID(campaign_id) if campaign_id else None,
        note=note,
    )
    for outcome in outcomes:
        stored = outcome.get("asset_id")
        if stored:
            celery_app.send_task("cros.critical.advance_asset", args=[str(stored)])
    return outcomes
