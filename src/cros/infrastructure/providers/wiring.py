"""Where the pipeline's providers actually get attached (open question 5).

``campaign_tasks.configure_providers`` has existed since M1 and, until this
module, was called by nothing but tests. That is a real gap and not a cosmetic
one: an adapter that exists but is never wired produces exactly the same
behaviour as no adapter at all - ``CrosError("No brief parser is configured")``
at the first brief - so writing the client and wiring it are two jobs, and this
is the second.

**One function, called from every entry point that can reach a gate.** The
Celery worker calls it once per process; ``cli.control`` calls it when it is
going to run the pipeline in-process. Anything that walks a campaign without
having called it refuses at ``PARSED``, which is the correct failure and not a
silent one.

**Refusing to wire is not the same as failing to start.** ``configure(strict=
False)`` returns False on an unconfigured machine and logs why. A worker that
also renders clips and ingests assets should not die because nobody has chosen
a model yet; it should refuse the steps that need one. ``strict=True`` is for
the operator running a command whose whole purpose is to drive a campaign,
where starting up to fail later is worse than not starting.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Final

from cros.campaign.parsing import LLMBriefParser, RuleBriefParser, SectionedBriefParser
from cros.core.config import Settings, get_settings
from cros.core.content.tagger import TagSuggester
from cros.core.domain.enums import PublishMode
from cros.core.errors import ConfigurationError, CrosError
from cros.core.ethical.gate import EthicalGate
from cros.core.logging import get_logger
from cros.core.policies import load_render_policy
from cros.core.ports.brief_parser import BriefParser
from cros.core.ports.llm import LLMClient
from cros.core.ports.publisher import Publisher
from cros.core.ports.salience import SalienceScanner
from cros.core.ports.storage import StorageProvider
from cros.core.risk.engine import RiskContext
from cros.infrastructure.measurement.tiktok import PLATFORM as TIKTOK_PLATFORM
from cros.infrastructure.media import HttpMediaFetcher
from cros.infrastructure.providers.grants import Grant
from cros.infrastructure.providers.ollama_llm import OllamaLLMClient
from cros.infrastructure.providers.whisper import WhisperTranscriber
from cros.infrastructure.publishing import ASSISTED_PLATFORMS, AssistedPublisher
from cros.infrastructure.publishing.instagram import PLATFORM as INSTAGRAM_PLATFORM
from cros.infrastructure.publishing.instagram import InstagramPublisher
from cros.infrastructure.publishing.youtube import PLATFORM as YOUTUBE_PLATFORM
from cros.infrastructure.publishing.youtube import YouTubePublisher
from cros.infrastructure.storage.s3_storage import S3Storage
from cros.infrastructure.video import SCANNER_ID, FfmpegRenderer, FfmpegSalienceScanner
from cros.infrastructure.video.face_scanner import YuNetSalienceScanner
from cros.infrastructure.video.loudness import PROBE_ID, FfmpegLoudnessProbe
from cros.infrastructure.video.text_scanner import MorphologyTextScanner

logger = get_logger(__name__)


def build_salience_scanner(
    storage: StorageProvider,
    settings: Settings,
    *,
    allow_energy_fallback: bool = False,
) -> tuple[SalienceScanner | None, str]:
    """The scanner that places crops, and the name of what was chosen.

    **Preferring the face detector is the easy half.** The hard half is what to
    do when it is unavailable, and the default here is deliberately *nothing*
    rather than the column-energy scanner.

    The reason is written out in ``TemplateSpec.follow_picture``: on the
    operator's own footage - a produced interview with screen-shared articles,
    b-roll and cutaways - column energy had a confident opinion on almost every
    frame and it was the wrong one. It found the newspaper headline, the pot
    plant, the moving arm; the crop landed on a blank wall while the centred
    crop of the same instant held a face. That is the failure ``follow_picture``
    ships off to avoid, and silently falling back to the measurement that
    caused it - on a template that has since been *turned on* - would reproduce
    it exactly, with nothing in any record to say why.

    So the fallback is one argument away and it is not the default. ``None``
    means every crop is centred, which is what CROS did for its whole life
    before this feature and is never worse than a crop in the wrong place.

    The column scanner remains wired for nothing here, and that is correct: its
    other measurement, ``profile()``, is called by no production path today.
    """
    model_path = settings.yunet_model_path or ""
    if model_path:
        scanner = YuNetSalienceScanner(
            storage=storage,
            ffmpeg_path=settings.ffmpeg_path,
            model_path=model_path,
        )
        try:
            # Built now rather than on the first cut of the first clip. A model
            # that will not load is a configuration mistake, and finding it at
            # start-up costs a log line where finding it mid-render costs a
            # warning buried in a worker log and a clip nobody can explain.
            scanner.preflight()
        except CrosError as exc:
            logger.warning(
                "salience.face_scanner_unavailable",
                error=str(exc),
                fallback="column-energy" if allow_energy_fallback else "centred",
            )
        else:
            return scanner, scanner.detector_id

    if allow_energy_fallback:
        return (
            FfmpegSalienceScanner(storage=storage, ffmpeg_path=settings.ffmpeg_path),
            SCANNER_ID,
        )
    return None, "none (crops stay centred)"


def build_text_scanner(
    storage: StorageProvider,
    settings: Settings,
) -> tuple[MorphologyTextScanner | None, str]:
    """The scanner that finds burned-in words, and the name of what was chosen.

    Unlike :func:`build_salience_scanner` there is nothing to choose between:
    one adapter, no model file, and the only way it can be unavailable is
    OpenCV not being installed - which is the same extra the face detector
    needs and is already checked at start-up beside it.

    ``None`` means the crop is placed exactly where it was placed before this
    existed. That is a worse clip on footage with a headline burned across it
    and an identical one everywhere else, which is the right shape for a
    failure nobody chose.
    """
    scanner = MorphologyTextScanner(storage=storage, ffmpeg_path=settings.ffmpeg_path)
    try:
        scanner.preflight()
    except CrosError as exc:
        logger.warning("textscan.unavailable", error=str(exc), fallback="crops stay centred")
        return None, "none (words may be cut)"
    return scanner, scanner.detector_id


def build_llm_client(settings: Settings | None = None) -> LLMClient:
    """Construct the configured model client. Raises if none is configured.

    **The one place the choice of model is made**, and the only place in CROS
    that knows there is a choice. Everything downstream - the brief parser, the
    ethical gate, the tagger, the editor - holds an ``LLMClient`` and cannot
    tell a hosted model from a local one, which is what makes switching them a
    setting rather than a refactor (SPEC 23).

    ``ollama`` needs no credential: a local model is authorised by being
    installed. It can still refuse at construction - for an empty model tag -
    and at the first call, for a model nobody pulled, and both are
    ``ConfigurationError``, so the non-strict caller logs and carries on
    exactly as it does with a missing API key.
    """
    resolved = settings or get_settings()

    # **One provider, local, and no branch back to a billed one.** The operator's
    # instruction on 2026-10-05 was to remove the paid API everywhere rather than
    # make it optional, so there is no hosted adapter to select, no key to
    # require, and no configuration mistake that can start billing.
    return OllamaLLMClient(
        base_url=resolved.ollama_base_url,
        model=resolved.ollama_model,
        timeout_s=resolved.ollama_timeout_seconds,
        keep_alive=resolved.ollama_keep_alive,
        # ``0`` means "leave the model's own default" - see the setting.
        num_ctx=resolved.ollama_num_ctx or None,
        think=resolved.ollama_think,
    )


def configure_publishing_from_settings(settings: Settings | None = None) -> PublishMode:
    """Register the assisted publishers and declare what publishing can do.

    Two registrations, one fact. ``publish_tasks`` learns which publisher serves
    each platform; the pipeline learns what the risk gate may assume about
    execution (SPEC 6.1). They are done together because they are the same
    claim, and a process that knew one without the other would either refuse to
    hand a package to a human or assess a campaign against a capability nothing
    can perform.

    **This is the call the risk gate has been waiting for since M2.** Until now
    nothing outside the tests declared a capability, so every real campaign
    stopped at ``LEGAL_REVIEW`` with "no publishing capability is declared" -
    correctly, because there was none. ``ASSISTED`` is not a consolation prize
    here: it is a path that is *verified* to work, needs no credential and no
    audit, and the gate prices it honestly as a LOW factor for needing a person.

    Needs no key and therefore never refuses: the storage client is built from
    settings that always exist, and the final action is a human's.

    **YouTube is upgraded in place when a grant exists.** It is the only one of
    the three platforms that lets an ordinary account upload through a
    documented API, so if ``CROS_YOUTUBE_REFRESH_TOKEN`` is set, the assisted
    publisher for that platform is replaced by the real one and the declared
    mode rises to ``OFFICIAL_API``. Unset, nothing changes and nothing warns:
    staying assisted is a configuration, not a fault.

    The declared mode is the *best* rung any registered publisher reaches, which
    is what the risk gate is asking about - "can this system publish without a
    human" - and the answer is yes as soon as one platform can. Each publisher
    still reports its own capability to ``publish_tasks``, so a TikTok campaign
    is not mispriced by YouTube's grant.
    """
    from cros.infrastructure.workers import pipeline, publish_tasks

    resolved = settings or get_settings()
    storage = S3Storage(resolved)
    grant = _google_grant(resolved, purpose="youtube")
    instagram = resolved.instagram_grant()

    real: set[str] = set()
    if grant:
        real.add(YOUTUBE_PLATFORM)
    if instagram:
        real.add(INSTAGRAM_PLATFORM)

    publishers: list[Publisher] = [
        AssistedPublisher(platform, storage=storage)
        for platform in ASSISTED_PLATFORMS
        if platform not in real
    ]
    if grant:
        client_id, client_secret, refresh_token = grant.as_tuple()
        publishers.append(
            YouTubePublisher(
                storage=storage,
                client_id=client_id,
                client_secret=client_secret,
                refresh_token=refresh_token,
                privacy_status=resolved.youtube_privacy_status,
                category_id=resolved.youtube_category_id,
                made_for_kids=resolved.youtube_made_for_kids,
            )
        )
    if instagram:
        access_token, user_id = instagram
        publishers.append(
            InstagramPublisher(
                storage=storage,
                access_token=access_token,
                user_id=user_id,
                api_base=resolved.instagram_api_base,
                api_version=resolved.instagram_api_version,
                share_to_feed=resolved.instagram_share_to_feed,
            )
        )

    publish_tasks.configure_publishers(*publishers)
    per_account = _wire_account_publishers(resolved, storage)
    mode = max(
        (p.capability() for p in [*publishers, *per_account]),
        key=_rung,
        default=PublishMode.ASSISTED,
    )
    pipeline.configure_publishing(RiskContext(publish_mode=mode))

    logger.info(
        "providers.publishing_configured",
        mode=mode.value,
        platforms=[p.platform for p in publishers],
        youtube=("official" if grant else "assisted"),
        instagram=("official" if instagram else "assisted"),
        # Which of the two places answered. An operator who has imported their
        # credentials and still sees "env" has an import that did not take, and
        # the only other symptom would be publishing breaking the day they
        # blanked the plaintext values.
        grant_source=(grant.source if grant else None),
        # Worth a log line of its own: an operator who meant to go public and
        # left the default will otherwise learn it from an empty view count.
        youtube_privacy=(resolved.youtube_privacy_status if grant else None),
        linked_accounts=len(per_account),
    )
    return mode


def _wire_account_publishers(settings: Settings, storage: S3Storage) -> list[Publisher]:
    """Build one publisher per *linked account*, from the credential store.

    **What makes many accounts possible.** The environment holds one grant per
    platform by construction, so it can only ever describe one Instagram and one
    TikTok. A credential belongs to an account, and once two accounts exist on
    one platform the question stops being "which token do we have" and becomes
    "which token belongs to this account". Only the store answers that.

    Registered *beside* the platform publishers rather than instead of them:
    an account with no credential still publishes, assisted, exactly as before.
    So linking a second account never changes what the first one does, and an
    operator who links ten and credentials three gets three automatic and seven
    assisted rather than an error.

    Never raises. A machine with no database, no encryption key or no linked
    accounts is a machine that publishes the way it published yesterday, and
    turning that into a start-up failure would take down the assisted path -
    which needs none of those things - to report the absence of a feature
    nobody has configured.
    """
    from cros.infrastructure.workers import publish_tasks

    built: list[Publisher] = []
    try:
        from cros.infrastructure.postgres.session import session_scope
        from cros.infrastructure.providers.grants import (
            INSTAGRAM_PROVIDER,
            account_grants,
        )

        with session_scope() as session:
            for entry in account_grants(session, INSTAGRAM_PLATFORM, INSTAGRAM_PROVIDER):
                token = str(entry.payload.get("access_token") or "")
                user_id = str(entry.payload.get("user_id") or "")
                if not (token and user_id):
                    logger.warning(
                        "providers.account_credential_incomplete",
                        platform=INSTAGRAM_PLATFORM,
                        account_id=str(entry.account_id),
                        have=sorted(k for k in ("access_token", "user_id") if entry.payload.get(k)),
                        consequence="this account stays assisted",
                    )
                    continue
                publisher = InstagramPublisher(
                    storage=storage,
                    access_token=token,
                    user_id=user_id,
                    api_base=str(entry.payload.get("api_base") or settings.instagram_api_base),
                    api_version=str(
                        entry.payload.get("api_version") or settings.instagram_api_version
                    ),
                    share_to_feed=settings.instagram_share_to_feed,
                )
                publish_tasks.configure_account_publisher(entry.account_id, publisher)
                built.append(publisher)
                logger.info(
                    "providers.account_publisher_wired",
                    platform=INSTAGRAM_PLATFORM,
                    account_id=str(entry.account_id),
                    handle=entry.handle,
                )
    except Exception as exc:
        logger.info(
            "providers.account_publishers_unavailable",
            error=str(exc),
            error_type=type(exc).__name__,
            consequence="every account publishes assisted, as it did before",
        )
    return built


#: Best-first ordering of the capability ladder, for picking what to declare.
_LADDER: Final[tuple[PublishMode, ...]] = (
    PublishMode.UNSUPPORTED,
    PublishMode.ASSISTED,
    PublishMode.AUTHORIZED_INTEGRATION,
    PublishMode.OFFICIAL_API,
)


def _rung(mode: PublishMode) -> int:
    return _LADDER.index(mode)


def configure_discovery_from_settings(settings: Settings | None = None) -> tuple[str, ...]:
    """Give the worker a campaign source, or leave it without one.

    **This is what a scheduled poll was missing.** ``poll_source`` has been a
    registered Celery task since M4 and could never once have run in a worker:
    the source registry is populated by ``configure_discovery``, and until now
    the only callers were the two CLIs. A beat entry without this would fire
    every ten minutes into "No campaign source is configured".

    Returns the source ids it wired, empty when there are none. Not raising is
    deliberate and matches the model client above: a machine with no Drive
    grant should run a worker that renders clips and refuses at ingestion, not
    a worker that will not start.

    **Both sources, since 2026-09-07.** The registry used to hold one and Drive
    won: an operator with a folder *and* a mailbox was having the mailbox
    ignored, announced once at INFO at start-up and nowhere an operator would
    look afterwards. That mattered more than it looked, because the mailbox is
    the only ingress a campaign platform can reach without anybody's written
    consent - the platform sends its own notifications to an address the
    operator owns - and it was the half that was off.

    One misconfigured source no longer costs the other: each is wired inside
    its own ``try``, and a Drive grant that has expired leaves the mailbox
    polling.
    """
    resolved = settings or get_settings()
    from cros.infrastructure.workers.discovery_tasks import configure_discovery

    wired: list[str] = []

    if resolved.drive_folder_id:
        from cros.campaign.discovery import DriveIngestSource
        from cros.infrastructure.drive import GoogleDriveFolder

        try:
            folder_id, client_id, secret, refresh = resolved.require_drive()
        except ConfigurationError as exc:
            logger.warning(
                "discovery.drive_unconfigured",
                error=str(exc),
                consequence="briefs in the folder will not be ingested on a timer",
            )
        else:
            configure_discovery(
                DriveIngestSource(
                    folder=GoogleDriveFolder(
                        folder_id=folder_id,
                        client_id=client_id,
                        client_secret=secret,
                        refresh_token=refresh,
                    ),
                    allowed_contributors=sorted(resolved.drive_allowed_contributors),
                    trust_folder_contents=resolved.drive_trust_folder_contents,
                )
            )
            wired.append("drive")
            logger.info(
                "discovery.configured",
                source="drive",
                folder_id=folder_id,
                allowlisted=len(resolved.drive_allowed_contributors),
                trusts_folder=resolved.drive_trust_folder_contents,
            )

    if resolved.imap_host:
        from cros.campaign.discovery import EmailIngestSource
        from cros.infrastructure.email import ImapMailbox

        try:
            host, port, username, password, folder = resolved.require_mailbox()
        except ConfigurationError as exc:
            logger.warning(
                "discovery.mailbox_unconfigured",
                error=str(exc),
                consequence="briefs arriving by email will not be ingested on a timer",
            )
        else:
            configure_discovery(
                EmailIngestSource(
                    mailbox=ImapMailbox(
                        host=host, port=port, username=username, password=password, folder=folder
                    ),
                    allowed_senders=sorted(resolved.email_allowed_senders),
                )
            )
            wired.append("mailbox")
            logger.info("discovery.configured", source="mailbox", host=host, folder=folder)

    if not wired:
        logger.info(
            "discovery.no_source",
            consequence="nothing is polled; briefs arrive only when submitted by hand",
        )
    return tuple(wired)


def configure_metrics_from_settings(settings: Settings | None = None) -> tuple[str, ...]:
    """Wire every platform whose numbers CROS may read by itself.

    Returns the platforms wired. **Instagram joined YouTube here**, which is
    what makes "measure the posts that earn" possible at all: YouTube was the
    only automatic source and is the platform the operator is leaving.

    TikTok is not here and is not blocked by effort. Its Display API does
    publish a creator's own ``view_count`` - it is the *posting* audit that
    CROS cannot pass - so this is the next one to wire, and it needs its own
    developer app rather than any code that already exists.

    Not raising when a grant is missing matches the model client above: a
    machine with no credentials at all should still run everything else, and
    each platform is wired independently so one missing grant does not cost
    the other its collector.
    """
    resolved = settings or get_settings()
    from cros.infrastructure.measurement.instagram import InstagramMetrics
    from cros.infrastructure.measurement.tiktok import TikTokMetrics
    from cros.infrastructure.measurement.youtube import YouTubeMetrics
    from cros.infrastructure.workers import measurement_tasks

    wired: list[str] = []

    client_id = resolved.youtube_client_id
    client_secret = resolved.youtube_client_secret.get_secret_value()
    refresh_token = resolved.youtube_refresh_token.get_secret_value()
    if client_id and client_secret and refresh_token:
        measurement_tasks.configure_metrics(
            YouTubeMetrics(
                client_id=client_id,
                client_secret=client_secret,
                refresh_token=refresh_token,
            )
        )
        wired.append("youtube")

    instagram = resolved.instagram_grant()
    if instagram:
        access_token, _user_id = instagram
        measurement_tasks.configure_metrics(
            InstagramMetrics(
                access_token=access_token,
                api_base=resolved.instagram_api_base,
                api_version=resolved.instagram_api_version,
            )
        )
        wired.append("instagram")

    tiktok = resolved.tiktok_grant()
    if tiktok:
        client_key, client_secret, refresh_token = tiktok
        measurement_tasks.configure_metrics(
            TikTokMetrics(
                client_key=client_key,
                client_secret=client_secret,
                refresh_token=refresh_token,
            )
        )
        wired.append("tiktok")

    accounts = _wire_account_metrics(resolved)

    if not wired and not accounts:
        logger.info(
            "metrics.no_automatic_source",
            reason="no YouTube, Instagram or TikTok grant on this machine",
            consequence="every post is measured by hand",
        )
        return ()

    logger.info("metrics.configured", platforms=wired, linked_accounts=accounts)
    return tuple(wired)


def _wire_account_metrics(settings: Settings) -> int:
    """Build one collector per linked account. Returns how many.

    The counterpart to :func:`_wire_account_publishers`, and it matters for a
    reason the publishing side does not have: a token does not merely *post* as
    one account, it can only *read* that account's posts. Instagram's insights
    answer for media the token owns and TikTok's query returns the authorised
    creator's videos, so a process-wide collector asked about a second account's
    post returns nothing at all - and the post quietly stops being measured
    while the sweep goes on reporting success. An error would be better than
    that; a per-account collector is better still.

    Never raises, for the reason the publisher wiring does not: a machine
    without a database still runs, and still measures by hand.
    """
    from cros.infrastructure.measurement.instagram import InstagramMetrics
    from cros.infrastructure.measurement.tiktok import TikTokMetrics
    from cros.infrastructure.workers import measurement_tasks

    wired = 0
    try:
        from cros.infrastructure.postgres.session import session_scope
        from cros.infrastructure.providers.grants import (
            INSTAGRAM_PROVIDER,
            TIKTOK_PROVIDER,
            account_grants,
        )

        with session_scope() as session:
            for entry in account_grants(session, INSTAGRAM_PLATFORM, INSTAGRAM_PROVIDER):
                token = str(entry.payload.get("access_token") or "")
                if not token:
                    continue
                measurement_tasks.configure_account_metrics(
                    entry.account_id,
                    InstagramMetrics(
                        access_token=token,
                        api_base=str(entry.payload.get("api_base") or settings.instagram_api_base),
                        api_version=str(
                            entry.payload.get("api_version") or settings.instagram_api_version
                        ),
                    ),
                )
                wired += 1

            for entry in account_grants(session, TIKTOK_PLATFORM, TIKTOK_PROVIDER):
                key = str(entry.payload.get("client_key") or "")
                secret = str(entry.payload.get("client_secret") or "")
                refresh = str(entry.payload.get("refresh_token") or "")
                if not (key and secret and refresh):
                    logger.warning(
                        "metrics.account_credential_incomplete",
                        platform=TIKTOK_PLATFORM,
                        account_id=str(entry.account_id),
                        consequence="this account is measured by hand",
                    )
                    continue
                measurement_tasks.configure_account_metrics(
                    entry.account_id,
                    TikTokMetrics(
                        client_key=key,
                        client_secret=secret,
                        refresh_token=refresh,
                        # TikTok hands back a new refresh token on every
                        # refresh and the old one dies. Writing it back is the
                        # difference between a grant that survives and one that
                        # works until the next restart.
                        on_rotate=_rotation_saver(entry.account_id, TIKTOK_PROVIDER),
                    ),
                )
                wired += 1
    except Exception as exc:
        logger.info(
            "metrics.account_collectors_unavailable",
            error=str(exc),
            error_type=type(exc).__name__,
            consequence="linked accounts fall back to the platform collector, or to hand",
        )
    return wired


def _rotation_saver(account_id: uuid.UUID, provider: str) -> Callable[[str], None]:
    """A callback that writes a rotated refresh token back where it came from.

    The reason TikTok's grant belongs in a row rather than in ``.env``: a token
    that changes on every use cannot live in a file nobody rewrites. This is
    what stops the grant dying quietly a few hours after it starts working.
    """

    def save(refresh_token: str) -> None:
        from cros.infrastructure.postgres.credentials import credential_store
        from cros.infrastructure.postgres.session import session_scope

        with session_scope() as session:
            existing = credential_store.get(session, account_id, provider)
            payload = dict(existing.payload) if existing else {}
            payload["refresh_token"] = refresh_token
            credential_store.put(session, account_id, provider, payload)

    return save


def configure_content_from_settings(settings: Settings | None = None) -> None:
    """Wire the three machines that are not the campaign pipeline.

    **Found in production, 2026-08-27, and it is the eighth of exactly this
    shape.** Seven real assets sat at ``STORED`` in the working database with
    twenty-one sweep attempts between them and no progress, because
    ``configure_content`` was called by ``cli.assets`` and by nothing else. The
    worker had a model, a publisher, a metrics source and a campaign source -
    and no storage, no fetcher, no transcriber and no renderer. Every asset
    task, every clip render and every edit the worker was handed had been
    failing at its first line since M3.

    Same family as the nine unregistered Celery tasks, the source registry no
    worker populated, and ``cli.sweep --once`` having no brief parser: the code
    is right, and the process it runs in never set it up. The difference here is
    the size - it was three whole machines, not one step.

    Nothing here needs a credential, which is why it is wired before the model
    and outside its ``try``. Constructing a transcriber does not load a model
    (faster-whisper loads on first use, and the import is inside ``_load``), and
    constructing a renderer does not look for FFmpeg, so this stays cheap enough
    to run in every forked worker process.
    """
    from cros.infrastructure.workers import asset_tasks, clip_tasks

    resolved = settings or get_settings()
    # One storage client for both. The transcriber reads the media back out of
    # the bucket the ingest step wrote it into, and the renderer writes the clip
    # into the same one - three users of one adapter, not three adapters.
    # Every media adapter is routed: the one below for an ordinary campaign,
    # the maker's PC for a campaign somebody makes (``cros.infrastructure.
    # remote``). Unbound - every task that is not a maker's - it is exactly
    # the adapter it wraps.
    from cros.infrastructure.remote.adapters import (
        routed_loudness,
        routed_renderer,
        routed_scanner,
        routed_text,
        routed_transcriber,
    )

    storage = S3Storage(resolved)
    asset_tasks.configure_content(
        storage=storage,
        fetcher=HttpMediaFetcher(),
        transcriber=routed_transcriber(
            WhisperTranscriber(
                storage=storage,
                model_size=resolved.whisper_model,
                device=resolved.whisper_device,
                compute_type=resolved.whisper_compute_type,
                language=resolved.whisper_language or None,
            )
        ),
        # The same probe the renderer uses for punch-ins, wired here as well
        # because it is what decides *which detector* an asset gets: footage
        # nobody speaks over is cut on its soundtrack instead of its
        # transcript. Unwired, every such asset indexes empty and makes no
        # clips - silently, which is how this went unnoticed.
        loudness=routed_loudness(
            FfmpegLoudnessProbe(storage=storage, ffmpeg_path=resolved.ffmpeg_path)
        ),
    )
    scanner, scanner_name = build_salience_scanner(storage, resolved)
    text, text_name = build_text_scanner(storage, resolved)
    clip_tasks.configure_clips(
        renderer=routed_renderer(
            FfmpegRenderer(
                storage=storage,
                policy=load_render_policy(),
                ffmpeg_path=resolved.ffmpeg_path,
                ffprobe_path=resolved.ffprobe_path,
                font_path=resolved.ffmpeg_font_path or None,
                caption_font=resolved.caption_font,
            ),
            storage,
        ),
        # Wired here and not left optional in practice, because an adapter
        # nobody wires is an adapter that does not exist - this codebase has
        # met that six times. Both need the same FFmpeg and the same bucket the
        # renderer beside them uses, and nothing else.
        scanner=routed_scanner(scanner),
        loudness=routed_loudness(
            FfmpegLoudnessProbe(storage=storage, ffmpeg_path=resolved.ffmpeg_path)
        ),
        text=routed_text(text),
    )
    logger.info(
        "content.configured",
        storage="s3",
        transcriber="faster-whisper",
        scanner=scanner_name,
        loudness=PROBE_ID,
        textscan=text_name,
    )


def _parser_for(settings: Settings, client: LLMClient) -> BriefParser:
    """The brief parser this machine's model can actually answer.

    Routed on ``settings.parse_strategy()`` rather than chosen once, for the
    reason written out in ``Settings.llm_parse_strategy``: a local 8B model
    handed the whole schema returns a spec with every field null, and the same
    model asked one question per topic returns the figures correctly. A hosted
    frontier model needs none of that and would pay five times the input tokens
    for it.
    """
    strategy = settings.parse_strategy()
    if strategy == "rules":
        # The client is built and then not used, which is correct rather than
        # wasteful: the provider stays configured for the ethical gate and the
        # tagger, which this parser does not replace and cannot.
        return RuleBriefParser()
    if strategy == "sectioned":
        return SectionedBriefParser(client)
    return LLMBriefParser(client)


def _gate_for(settings: Settings, client: LLMClient) -> EthicalGate:
    """The EthicalGate strategy this machine's model can actually answer.

    Routed on ``settings.ethical_strategy()`` for the same reason
    ``_parser_for`` is routed on ``parse_strategy()``: a local 8B model asked
    to hold every policy category in mind at once defers on almost every
    brief, and the same model asked one closed question per category can say
    NO to the ones that plainly do not apply. A hosted frontier model needs
    neither the help nor the extra calls.
    """
    return EthicalGate(client, strategy=settings.ethical_strategy())


def configure_providers_from_settings(
    settings: Settings | None = None, *, strict: bool = False
) -> bool:
    """Wire the campaign pipeline's providers. Returns whether it wired.

    The boolean is about the *model*, which is the only part that can be
    unconfigured: publishing is wired first and unconditionally, because
    assisted mode needs no credential to be true. A machine with no API key
    still declares an honest publishing capability and still stops at the first
    brief, which are two different failures and should look like it.

    Imported inside the function rather than at module scope: ``campaign_tasks``
    pulls in the Celery app and the whole worker package, and this module is
    imported by the CLI entry points too.
    """
    from cros.infrastructure.workers import (
        asset_tasks,
        campaign_tasks,
        edit_tasks,
        publish_tasks,
    )

    resolved = settings or get_settings()
    configure_publishing_from_settings(resolved)
    configure_metrics_from_settings(resolved)
    # Before the model, and outside its try: a worker with no API key still
    # ingests briefs perfectly well - it simply cannot parse them afterwards.
    configure_discovery_from_settings(resolved)
    # Same reason, and the one that was missing entirely until 2026-08-27:
    # storage, fetching, transcription and rendering need no credential at all.
    configure_content_from_settings(resolved)

    try:
        client = build_llm_client(resolved)
    except ConfigurationError:
        if strict:
            raise
        logger.warning(
            "providers.llm_unconfigured",
            provider=resolved.llm_provider,
            remediation=(
                "run `ollama pull <tag>` and set CROS_OLLAMA_MODEL"
                if resolved.llm_provider == "ollama"
                else "set CROS_ANTHROPIC_API_KEY, or CROS_LLM_PROVIDER=ollama to run free"
            ),
            consequence="briefs cannot be parsed or ethically reviewed",
        )
        return False

    campaign_tasks.configure_providers(
        llm=client, parser=_parser_for(resolved, client), gate=_gate_for(resolved, client)
    )
    # The same client, two more jobs. Both are wired here, after the key has
    # proved to exist, rather than being two more things that can fail.
    #
    # Tag suggestion is optional in a way brief parsing is not - without it a
    # post carries the tags the brief required and nothing else, which is a
    # complete post. The editor is not optional in that sense but is only
    # reached by ``--edit``, so an unwired one refuses at the step.
    publish_tasks.configure_tagger(TagSuggester(client))
    edit_tasks.configure_editing(llm=client)
    # The judge that rates a spoken source's strong moments as it is indexed.
    # Free and local, so a timer may call it; unwired, the detector's ranking
    # stands alone.
    asset_tasks.configure_content(llm=client)
    logger.info(
        "providers.llm_configured",
        provider=resolved.llm_provider,
        model=client.model_id,
        # Meaningless on the local path and logged anyway rather than omitted:
        # a field that appears and disappears is worse to query than one that
        # is sometimes not applicable.
        effort="n/a",
    )
    return True


def _google_grant(settings: Settings, *, purpose: str) -> Grant | None:
    """The Google grant, from the database if there is one, else the environment.

    Opens its own short session rather than taking one, because this runs at
    composition time - in an entrypoint, before anything else has a
    transaction - and a wiring function that demanded a session would push that
    requirement into every caller for one optional read.

    A database that is not reachable yet is not a reason to refuse to start:
    the entrypoint waits for Postgres before calling this, but a worker that
    booted a second early should fall back to the environment and say so rather
    than crash. That is the same judgement the rest of this module makes about
    an absent credential.
    """
    from cros.infrastructure.postgres.session import session_scope
    from cros.infrastructure.providers.grants import google_grant

    try:
        with session_scope() as session:
            return google_grant(session, settings=settings, purpose=purpose)
    except CrosError:
        # An undecryptable row. Deliberately *not* falling through to the
        # environment: publishing under whichever channel .env names, while a
        # row says another, is the mismatch the upload guard exists to refuse.
        raise
    except Exception as exc:
        logger.warning(
            "grant.database_unavailable",
            error=str(exc),
            consequence="falling back to the environment for this boot",
        )
        return google_grant(None, settings=settings, purpose=purpose)
