"""Configuration, loaded exclusively from the environment (SPEC 38, SPEC 40).

No secret is ever hardcoded. Every secret is typed ``SecretStr`` so that an
accidental ``repr()`` in a log line, an exception or a Telegram message renders
``**********`` instead of the value (SPEC 39).

Settings are validated at import of ``get_settings()``: the process refuses to
start misconfigured rather than failing later on a critical path.
"""

from __future__ import annotations

from enum import StrEnum
from functools import lru_cache
from typing import Annotated, Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from cros.core.errors import ConfigurationError


class Environment(StrEnum):
    DEVELOPMENT = "development"
    TEST = "test"
    PRODUCTION = "production"


class LogFormat(StrEnum):
    JSON = "json"
    CONSOLE = "console"


#: The language-model providers CROS has an adapter for.
#:
#: A closed set, checked at start-up, because the cost of an unrecognised value
#: is not a crash - it is a silent fall back to the hosted provider, which
#: means somebody who configured a free pipeline learns otherwise from an
#: invoice. Adding a name here is adding an adapter under
#: ``cros.infrastructure.providers``; see ``wiring.build_llm_client``.
LLM_PROVIDERS: frozenset[str] = frozenset({"anthropic", "ollama"})
#: Of those, the ones that run on this machine and bill nothing for an answer.
#:
#: Named rather than inferred, and a set rather than ``!= "anthropic"``: a
#: provider added to the frozenset above must be *declared* free, because the
#: question this answers is "may a timer call it without anybody watching the
#: invoice", and defaulting a new adapter to yes is how that goes wrong once.
LOCAL_LLM_PROVIDERS: frozenset[str] = frozenset({"ollama"})
#: How the brief is asked for. See ``Settings.llm_parse_strategy``.
LLM_PARSE_STRATEGIES: frozenset[str] = frozenset({"auto", "single", "sectioned"})
#: How the EthicalGate's model layer is asked. See ``Settings.llm_ethical_strategy``.
LLM_ETHICAL_STRATEGIES: frozenset[str] = frozenset({"auto", "single", "sectioned"})


class Settings(BaseSettings):
    """Runtime configuration.

    Field names map to ``CROS_``-prefixed environment variables.
    """

    model_config = SettingsConfigDict(
        env_prefix="CROS_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # --- Runtime ------------------------------------------------------------
    env: Environment = Environment.DEVELOPMENT
    log_level: str = "INFO"
    log_format: LogFormat = LogFormat.JSON

    # --- Datastores ---------------------------------------------------------
    database_url: str = "postgresql+psycopg://cros:cros@localhost:5432/cros"
    database_pool_size: Annotated[int, Field(ge=1, le=50)] = 5
    database_max_overflow: Annotated[int, Field(ge=0, le=50)] = 5
    database_statement_timeout_ms: Annotated[int, Field(ge=1000)] = 30_000

    redis_url: str = "redis://localhost:6379/0"

    # --- Object storage -----------------------------------------------------
    s3_endpoint: str = "http://localhost:9000"
    #: The endpoint to sign *operator-facing* links against, when it differs
    #: from the one CROS itself talks to. In the container stack they do differ:
    #: ``http://minio:9000`` resolves on the compose network and nowhere else,
    #: so a presigned URL built from it is a download link that works for every
    #: process in the system and for none of the humans it is handed to. Empty
    #: means "they are the same", which is true of a single-host dev machine and
    #: of a real S3 account. It cannot be a rewrite of the finished URL: SigV4
    #: signs the host, so the endpoint has to be chosen before signing.
    s3_public_endpoint: str = ""
    s3_access_key: SecretStr = SecretStr("")
    s3_secret_key: SecretStr = SecretStr("")
    s3_bucket: str = "cros-media"
    s3_region: str = "us-east-1"
    s3_presign_ttl_seconds: Annotated[int, Field(ge=60, le=86_400)] = 900

    # --- Transcription (M3; faster-whisper, running locally) ----------------
    #: A model name faster-whisper knows ("tiny".."large-v3"), or a path to
    #: converted weights on disk. ``medium`` in int8 is what a 6 GB card holds
    #: comfortably; ``large-v3`` is tight on one.
    whisper_model: str = "medium"
    #: ``auto`` prefers CUDA and falls back to CPU. The device is deliberately
    #: absent from the model identity: it changes the speed, not the weights.
    whisper_device: str = "auto"
    #: Quantisation, and half of the cache key. ``int8`` runs on anything;
    #: ``int8_float16`` is faster on CUDA. Changing it re-transcribes, which is
    #: correct - the numbers a different quantisation produces are different.
    whisper_compute_type: str = "int8"
    #: Pin the spoken language ("en", "fr", ...). Empty means auto-detect, which
    #: is a guess: on the first real run through the adapter, whisper labelled a
    #: minute of English narration "fr" at 0.61 confidence. The words came out
    #: right and the label did not, so pin it wherever the language is known.
    whisper_language: str = ""

    # --- Rendering (M4; FFmpeg on this machine) -----------------------------
    #: Left as bare names, they are looked up on PATH. Set them explicitly where
    #: FFmpeg is installed somewhere the worker's PATH does not reach.
    ffmpeg_path: str = "ffmpeg"
    ffprobe_path: str = "ffprobe"
    #: A .ttf for burned-in fixed text. Unset, a template with a text overlay is
    #: refused rather than rendered without it - a missing overlay is exactly
    #: what QC cannot see.
    ffmpeg_font_path: str = ""
    #: The family libass looks for in burned captions. It falls back to whatever
    #: the system has, which is one of the things the human review is for.
    caption_font: str = "Arial"
    #: The YuNet weights, for placing a crop on whoever is speaking. Unset, no
    #: crop is placed and every clip is centred exactly as it always was - the
    #: same rule the transcription and LLM extras follow, and the reason this
    #: is a path rather than a download: a render worker that fetches a model on
    #: first use is a worker that fails the first clip after every deploy, and
    #: fails it differently behind a proxy.
    yunet_model_path: str = ""

    # --- Language model (open question 5) -----------------------------------
    #: The parser and the ethical gate both run through this. Unset, the
    #: pipeline refuses at ``PARSED`` rather than starting on a default nobody
    #: chose - the same rule every other provider in CROS follows.
    anthropic_api_key: SecretStr = SecretStr("")
    #: **Which model answers.** ``anthropic`` is a hosted API and costs money
    #: per brief; ``ollama`` is a model on this machine and costs nothing.
    #:
    #: A setting rather than two wirings, because the two are interchangeable
    #: by construction: both implement the same ``LLMClient`` port, and every
    #: caller - the brief parser, the ethical gate, the tagger, the editor - is
    #: written against the port and cannot tell which one it is holding. What
    #: changes with this value is the cost, the latency and how often a weak
    #: model has to be refused; nothing in the pipeline's shape changes at all.
    llm_provider: str = "anthropic"
    #: Both callers are gates, and a wrong verdict costs more than a call.
    llm_model: str = "claude-opus-5"
    #: Thinking depth. ``medium`` is the working default for schema-constrained
    #: extraction; raise it if the parser starts missing clauses.
    llm_effort: str = "medium"
    #: Added to each caller's answer budget to pay for thinking, which shares
    #: the same ceiling. See ``providers.anthropic_llm``.
    llm_thinking_headroom: Annotated[int, Field(ge=0, le=64_000)] = 4096
    llm_timeout_seconds: Annotated[float, Field(gt=0, le=600)] = 120.0
    llm_max_retries: Annotated[int, Field(ge=0, le=10)] = 2
    #: **How the brief is asked for: in one question or in five.**
    #:
    #: ``single`` hands the model the whole 12,000-character ``RulesSpec``
    #: schema and asks it to fill in what the brief states. ``sectioned`` asks
    #: one narrow, separately-constrained question per topic - payout, content,
    #: publication, audience, leftovers - and assembles the answers.
    #:
    #: Measured 2026-09-21 on ``llama3.1:8b`` against a real contentrewards
    #: page that prints its rate three times: ``single`` returned every field
    #: null, ``sectioned`` returned every figure correctly. The wall was the
    #: size of the question, not the size of the model. A frontier model does
    #: not need the help and pays five times the input tokens for it, which is
    #: the whole reason this is routed rather than switched.
    #:
    #: ``auto`` - the default - reads the provider: local models get
    #: ``sectioned``, hosted ones get ``single``. Name a strategy explicitly to
    #: measure one against the other on the same machine.
    llm_parse_strategy: str = "auto"

    #: **How the EthicalGate asks its model layer: in one question or in one
    #: per policy category.**
    #:
    #: ``single`` hands the model every policy category at once and asks for
    #: one verdict, told to prefer ``REVIEW_REQUIRED`` whenever unsure.
    #: ``sectioned`` asks a closed yes/no/unsure question per category - each
    #: call seeing only that category's own name - plus one more for anything
    #: none of them cover.
    #:
    #: Found 2026-09-22/23: with 13 categories in one question, a local 8B
    #: model was unsure of *something* on almost every brief and deferred
    #: nearly all of them - a music-clipping campaign came back flagged for
    #: "speculative assets, such as cryptocurrency", which its brief never
    #: mentions. The same "size of the question, not size of the model" wall
    #: ``llm_parse_strategy`` documents for parsing. A hosted frontier model
    #: needs none of the help and would pay for thirteen calls it does not
    #: need, which is why this is routed rather than switched.
    #:
    #: ``auto`` - the default - reads the provider the same way
    #: ``llm_parse_strategy`` does: local models get ``sectioned``, hosted
    #: ones get ``single``.
    llm_ethical_strategy: str = "auto"

    #: --- The local model, when ``llm_provider`` is ``ollama`` --------------
    #:
    #: From a container this must not be ``localhost``: a worker reaching
    #: ``localhost`` finds its own container. On Docker Desktop the host is
    #: ``http://host.docker.internal:11434``.
    ollama_base_url: str = "http://localhost:11434"
    #: The tag as ``ollama list`` shows it. The default is the smallest class
    #: of model observed to hold the parser's JSON schema, and it matches the
    #: one ``.env.example`` tells the operator to pull - a default contradicting
    #: its own documentation is how somebody ends up running the weak model.
    #: Too small does not fail cleanly: it answers something plausible, and a
    #: plausible spec is worse than no spec.
    ollama_model: str = "qwen2.5:14b"
    #: Longer than the hosted timeout because a cold model pays to load several
    #: gigabytes off disk before its first token. See ``providers.ollama_llm``.
    ollama_timeout_seconds: Annotated[float, Field(gt=0, le=1800)] = 300.0
    #: How long the server keeps the weights in memory after a call. The
    #: alternative to a long value is paying the cold load on every campaign.
    ollama_keep_alive: str = "30m"
    #: Context window to ask for. ``0`` leaves the model's own default, which
    #: is the honest choice until somebody has checked what this machine can
    #: hold - a brief that overflows the window is truncated by the server, and
    #: a number larger than the RAM is an OOM instead.
    ollama_num_ctx: Annotated[int, Field(ge=0, le=1_000_000)] = 0

    def require_llm(self) -> str:
        """The API key, or refuse naming what to set.

        Called at composition time, not at import: a CLI that never parses a
        brief (``cli.clips``, ``cli.accounts``) must keep working on a machine
        with no key on it.

        Only the hosted provider needs one. A local model is authorised by
        being installed, so asking this on the Ollama path would refuse a
        working configuration for want of a credential nothing uses.
        """
        key = self.anthropic_api_key.get_secret_value()
        if not key:
            raise ConfigurationError(
                "No language model is configured, so briefs cannot be parsed or ethically reviewed",
                remediation=(
                    "set CROS_ANTHROPIC_API_KEY, or run free on a local model with "
                    "CROS_LLM_PROVIDER=ollama and CROS_OLLAMA_MODEL=<tag>"
                ),
            )
        return key

    @field_validator("llm_provider")
    @classmethod
    def _known_provider(cls, value: str) -> str:
        """Refuse a typo at start-up, with the valid set.

        Here rather than in the builder, because the failure this prevents is
        specific: an unknown value silently falling back to the hosted provider
        would mean an operator who asked for a free pipeline paying for one, and
        finding out from an invoice.
        """
        provider = value.strip().lower()
        if provider not in LLM_PROVIDERS:
            raise ValueError(
                f"{value!r} is not a language-model provider CROS has an adapter for; "
                f"expected one of {', '.join(sorted(LLM_PROVIDERS))}"
            )
        return provider

    @field_validator("llm_parse_strategy")
    @classmethod
    def _known_parse_strategy(cls, value: str) -> str:
        """Refuse a typo here for the same reason the provider does.

        A misspelt strategy falling back to ``single`` would put a local model
        back in front of the whole schema, and the symptom of that is not an
        error - it is a spec with every field null that still reaches a human
        as a campaign nobody could read.
        """
        strategy = value.strip().lower()
        if strategy not in LLM_PARSE_STRATEGIES:
            raise ValueError(
                f"{value!r} is not a brief-parsing strategy; "
                f"expected one of {', '.join(sorted(LLM_PARSE_STRATEGIES))}"
            )
        return strategy

    @field_validator("llm_ethical_strategy")
    @classmethod
    def _known_ethical_strategy(cls, value: str) -> str:
        """Refuse a typo here for the same reason ``llm_parse_strategy`` does.

        A misspelt strategy falling back to ``single`` would put a local model
        back in front of every policy category at once, and the symptom is not
        an error - it is a campaign gate deferring on almost everything again.
        """
        strategy = value.strip().lower()
        if strategy not in LLM_ETHICAL_STRATEGIES:
            raise ValueError(
                f"{value!r} is not an ethical-review strategy; "
                f"expected one of {', '.join(sorted(LLM_ETHICAL_STRATEGIES))}"
            )
        return strategy

    def model_is_local(self) -> bool:
        """Whether an answer from the configured model costs money.

        The question three different things ask in three different words - which
        parse strategy, which ethical strategy, and whether a timer may walk a
        campaign gate at all - so it is answered once here rather than by each
        of them comparing the provider to a string.
        """
        return self.llm_provider in LOCAL_LLM_PROVIDERS

    def parse_strategy(self) -> str:
        """``single`` or ``sectioned``, with ``auto`` resolved by provider.

        Resolved here rather than at the wiring, so that every caller - the
        worker, the CLI, a test - agrees on what ``auto`` means on this
        machine.
        """
        if self.llm_parse_strategy != "auto":
            return self.llm_parse_strategy
        return "sectioned" if self.model_is_local() else "single"

    def ethical_strategy(self) -> str:
        """``single`` or ``sectioned`` for the EthicalGate, ``auto`` resolved
        the same way :meth:`parse_strategy` resolves it."""
        if self.llm_ethical_strategy != "auto":
            return self.llm_ethical_strategy
        return "sectioned" if self.model_is_local() else "single"

    # --- Campaign discovery by email (M4+) ----------------------------------
    #: A dedicated mailbox, not a personal one: everything arriving there is
    #: meant to be a brief, which is what makes the allowlist below an addition
    #: rather than a filter over somebody's whole correspondence.
    imap_host: str = ""
    imap_port: Annotated[int, Field(ge=1, le=65_535)] = 993
    imap_username: str = ""
    imap_password: SecretStr = SecretStr("")
    imap_folder: str = "INBOX"
    #: Addresses and domains briefs may come from; a domain carries its leading
    #: "@". **Empty means nothing is pre-trusted**, so every message arrives
    #: quarantined - visible, rather than silently accepted.
    email_allowed_senders: Annotated[frozenset[str], NoDecode] = frozenset()

    @field_validator("email_allowed_senders", "drive_allowed_contributors", mode="before")
    @classmethod
    def _parse_allowlist(cls, value: object) -> object:
        """Accept ``"@a.example,b@c.example"``. Same ``NoDecode`` reason as the
        Telegram allowlist: a collection field is JSON-decoded before any
        validator runs, so an empty value would fail to start rather than mean
        "nobody".

        Shared by both ingresses because it is the same question - which
        addresses and domains is a brief allowed to come from - asked of a
        mailbox and of a Drive folder."""
        if value is None or value == "":
            return frozenset()
        if isinstance(value, str):
            return frozenset(part.strip().lower() for part in value.split(",") if part.strip())
        return value

    def require_mailbox(self) -> tuple[str, int, str, str, str]:
        """Host, port, username, password and folder, or refuse.

        Called only by the poller. An unset mailbox is not a failure to start -
        everything else in CROS works without one - but it is a refusal at the
        step that would otherwise connect to nothing.
        """
        password = self.imap_password.get_secret_value()
        if not (self.imap_host and self.imap_username and password):
            raise ConfigurationError(
                "The brief mailbox is not configured",
                remediation=(
                    "set CROS_IMAP_HOST, CROS_IMAP_USERNAME and CROS_IMAP_PASSWORD; "
                    "use a dedicated address, not a personal inbox"
                ),
            )
        return (self.imap_host, self.imap_port, self.imap_username, password, self.imap_folder)

    # --- Campaign discovery from a Drive folder -----------------------------
    #: A dedicated folder, not the whole Drive: the grant below is read-only
    #: over the account, and this id is what narrows it to one place briefs are
    #: meant to be dropped.
    drive_folder_id: str = ""
    #: An OAuth *installed app* grant belonging to the operator - not a service
    #: account. See ``infrastructure/drive/google_drive.py``: acting as the
    #: operator is what makes "who owns this file" answerable, and a service
    #: account would own everything shared with it.
    drive_client_id: str = ""
    drive_client_secret: SecretStr = SecretStr("")
    drive_refresh_token: SecretStr = SecretStr("")
    #: Accounts and domains a brief may come from; a domain carries its leading
    #: "@". **Empty means nothing is pre-trusted**, so every file arrives
    #: quarantined - visible, rather than silently accepted because it happened
    #: to be in the folder.
    drive_allowed_contributors: Annotated[frozenset[str], NoDecode] = frozenset()
    #: **The folder is the allowlist.** True says what the operator means when
    #: they say "anything I put in my own Drive folder is trusted": a brief gets
    #: into that folder only because they filed it there, and filing it is the
    #: act of vouching for it - whoever originally wrote the document. It makes
    #: the allowlist above unnecessary rather than wrong.
    #:
    #: Off by default because it is only true of a folder nobody else can write
    #: to, and nothing here can check that. Share the folder with edit rights
    #: and this becomes "anyone I collaborate with can pre-trust a brief".
    drive_trust_folder_contents: bool = False

    def require_drive_grant(self) -> tuple[str, str, str]:
        """Client id, secret and refresh token for Drive, or refuse.

        Split from :meth:`require_drive` because the two are different asks
        that happen to share credentials. Reading *footage* out of a link needs
        the grant and nothing else - the link says which folder - while polling
        for *briefs* additionally needs the one folder to watch. Requiring the
        folder for both would mean an operator who only wants to pull source
        material has to nominate a briefs folder they do not use, and a
        configuration nobody means is one nobody maintains.
        """
        secret = self.drive_client_secret.get_secret_value()
        refresh = self.drive_refresh_token.get_secret_value()
        if not (self.drive_client_id and secret and refresh):
            raise ConfigurationError(
                "Drive is not authorised",
                remediation=(
                    "set CROS_DRIVE_CLIENT_ID, CROS_DRIVE_CLIENT_SECRET and "
                    "CROS_DRIVE_REFRESH_TOKEN; the grant needs only the "
                    "drive.readonly scope"
                ),
            )
        return (self.drive_client_id, secret, refresh)

    def require_drive(self) -> tuple[str, str, str, str]:
        """Folder, client id, client secret and refresh token, or refuse.

        Called only by the poller, for the mailbox's reason: an unconfigured
        folder is not a failure to start - everything else in CROS works without
        one - but it is a refusal at the step that would otherwise list nothing.
        """
        client_id, secret, refresh = self.require_drive_grant()
        if not self.drive_folder_id:
            raise ConfigurationError(
                "The brief folder on Drive is not configured",
                remediation=(
                    "set CROS_DRIVE_FOLDER_ID to the folder briefs arrive in; "
                    "reading footage from a link does not need it"
                ),
            )
        return (self.drive_folder_id, client_id, secret, refresh)

    # --- Automatic publication to YouTube (M6) ------------------------------
    #: The same OAuth shape as Drive, and for the same reason: acting as the
    #: operator. A service account has no YouTube channel and cannot upload at
    #: all, so there is no alternative here even in principle.
    #:
    #: Unset means YouTube stays ASSISTED - a legitimate configuration, not a
    #: broken one. The composition root checks and declares what is verified to
    #: work (SPEC 48).
    youtube_client_id: str = ""
    youtube_client_secret: SecretStr = SecretStr("")
    youtube_refresh_token: SecretStr = SecretStr("")
    #: **A declaration the operator makes, not a default CROS is comfortable
    #: with.** `private` earns nothing - a private video gets no views, so no
    #: reward campaign pays for it - and that is deliberate: the first automatic
    #: upload of a pipeline nobody has watched run should not be broadcast, and
    #: an accidentally public video cannot be made un-seen. Set `public` on
    #: purpose.
    youtube_privacy_status: Literal["private", "unlisted", "public"] = "private"
    #: YouTube's category ids. 22 is "People & Blogs", which is what a clip is
    #: unless the operator knows better.
    youtube_category_id: str = "22"
    #: A legal declaration (COPPA), sent verbatim. CROS cannot look at a video
    #: and know the answer, so it does not decide this one.
    youtube_made_for_kids: bool = False

    def youtube_grant(self) -> tuple[str, str, str] | None:
        """The grant, or ``None`` when YouTube should stay assisted.

        Returns rather than raises, unlike ``require_llm`` or ``require_drive``:
        an unconfigured YouTube is not a misconfiguration to refuse at, it is a
        system that publishes the way it published yesterday.
        """
        secret = self.youtube_client_secret.get_secret_value()
        refresh = self.youtube_refresh_token.get_secret_value()
        if not (self.youtube_client_id and secret and refresh):
            return None
        return (self.youtube_client_id, secret, refresh)

    # --- Instagram ----------------------------------------------------------
    #: **The first platform CROS can publish to that actually pays.** A Meta app
    #: in development mode, publishing to the account that owns it, needs no App
    #: Review: review gates publishing on behalf of *other people's* accounts.
    #: TikTok has no equivalent - an unaudited client there may only post
    #: `SELF_ONLY`, and the audit is for apps "intended for a wide audience" -
    #: so TikTok publishing stays assisted and that is a finding, not a gap.
    #:
    #: Unset means Instagram stays ASSISTED, exactly as YouTube does.
    instagram_access_token: SecretStr = SecretStr("")
    #: The Instagram professional account this token posts as. Required beside
    #: the token rather than discovered from it, because a token can open more
    #: than one and CROS must never guess which account it published to.
    instagram_user_id: str = ""
    #: `graph.instagram.com` for an app using Instagram Login;
    #: `graph.facebook.com` for one using Facebook Login. Which applies depends
    #: on how the operator registered the app, so it is configuration rather
    #: than a constant somebody has to edit code to change.
    instagram_api_base: str = "https://graph.instagram.com"
    instagram_api_version: str = "v23.0"
    #: Whether a published Reel also appears on the profile grid. A declaration
    #: the operator makes; CROS does not infer it from a brief.
    instagram_share_to_feed: bool = True

    # --- TikTok: read-only, and deliberately so --------------------------
    #: **Measured automatically, published by hand, and that is not an
    #: inconsistency.** Two separate permissions, and only one was ever
    #: refused. The Content Posting API restricts an unaudited client to
    #: `SELF_ONLY` posts, and its audit is for clients "intended for a wide
    #: audience, not limited to internal groups/private use" - so publishing
    #: stays assisted. The Display API's `video.list` scope has no such gate
    #: and reports a creator's own view counts, which is the whole of what M7
    #: was typing in by hand.
    tiktok_client_key: str = ""
    tiktok_client_secret: SecretStr = SecretStr("")
    #: **TikTok rotates this on every refresh**, and its own documentation says
    #: the new value must be used. A grant kept only here therefore has a
    #: half-life: the first refresh works, TikTok issues a new token, and some
    #: hours later every call fails in a way that reads as a revoked
    #: authorisation. CROS writes the rotation back to the credential store
    #: when one is available and warns loudly when it is not.
    tiktok_refresh_token: SecretStr = SecretStr("")

    def tiktok_grant(self) -> tuple[str, str, str] | None:
        """The grant, or ``None`` when TikTok stays measured by hand.

        All three or none, for the reason ``instagram_grant`` wants both of
        its two: a partial grant fails at the first call rather than at
        start-up, which is the expensive place to find out.
        """
        secret = self.tiktok_client_secret.get_secret_value()
        refresh = self.tiktok_refresh_token.get_secret_value()
        if not (self.tiktok_client_key and secret and refresh):
            return None
        return (self.tiktok_client_key, secret, refresh)

    def instagram_grant(self) -> tuple[str, str] | None:
        """``(access_token, user_id)``, or ``None`` to stay assisted.

        Returns rather than raises, for the reason ``youtube_grant`` does.

        **Both or neither.** A token with no user id cannot name where it
        posts, and a user id with no token cannot post at all; wiring a
        publisher on half of them would produce a failure at the first
        publication rather than at start-up, which is the expensive place to
        find out.
        """
        token = self.instagram_access_token.get_secret_value()
        if not (token and self.instagram_user_id):
            return None
        return (token, self.instagram_user_id)

    # --- The sweeper (Known gaps #2) ----------------------------------------
    #: **Off by default, and that is a statement rather than caution.** "Nothing
    #: moves except because a human asked" has been a property of CROS since
    #: M0, written into the README. Turning this on reopens it deliberately, for
    #: an operator who wants a brief that arrives to be carried as far as the
    #: first decision without being asked twice.
    sweeper_enabled: bool = False
    #: How long an entity must have sat still before the sweeper touches it.
    #: Not a delay for its own sake: it is what distinguishes something *stuck*
    #: from something a worker is holding right now, and without it the sweeper
    #: races the pipeline it is meant to rescue.
    sweeper_stale_after_minutes: Annotated[int, Field(ge=1, le=1440)] = 15
    #: How many times the sweeper may pick up the same entity within
    #: ``sweeper_attempt_window_hours``. The number that stops "a sweeper that
    #: retries a gate that just refused is a way to spend money on the same
    #: refusal repeatedly" - the exact objection this feature was deferred on.
    #: After this, the entity is left for a human and says so in the log.
    sweeper_max_attempts: Annotated[int, Field(ge=1, le=20)] = 3
    sweeper_attempt_window_hours: Annotated[int, Field(ge=1, le=168)] = 24
    #: Most entities of *each kind* swept in one tick - campaigns, clips and
    #: assets are three machines with three walkers and a budget each. A ceiling
    #: on how wrong a single run can go, and on how long it holds a worker.
    #:
    #: Since phase 7 it is also a choice rather than a limit: the tick spends it
    #: on the best-ranked work available, so lowering this does not slow the
    #: pipeline evenly - it narrows it to the campaigns worth the most.
    sweeper_batch_size: Annotated[int, Field(ge=1, le=500)] = 25
    #: Which machines the sweeper is allowed to walk, comma-separated:
    #: ``campaign``, ``asset``, ``clip``. Empty means all three.
    #:
    #: **It exists because "run by itself" and "spend by itself" are different
    #: questions and there was only one switch for both.** The campaign walker
    #: goes through the parser and the ethical gate, and both call a model that
    #: bills; the asset and clip walkers transcribe, detect, cut and render,
    #: all of it local compute on hardware already paid for. Turning the
    #: sweeper on to get clips made automatically also resumed automatic
    #: spending on campaign gates - which is exactly what was switched off on
    #: 2026-09-08 after a timer burned 1.80 USD in an hour.
    #:
    #: The default is the free half. A campaign still reaches a human, and
    #: everything after that human says yes happens without one.
    #:
    #: **Naming ``campaign`` here is safe against the thing it was excluded
    #: for** (2026-09-25): :func:`cros.infrastructure.workers.sweep_tasks.
    #: kinds_from` drops it whenever the configured model bills, so a
    #: deployment running a local model sweeps campaigns for free and the same
    #: setting stops sweeping them the moment somebody points
    #: ``llm_provider`` back at a hosted API. What guards the money is the
    #: provider, which is the fact, rather than this list, which is a memory.
    sweeper_kinds: str = "asset,clip"
    #: Minutes between ticks.
    sweeper_interval_minutes: Annotated[int, Field(ge=1, le=1440)] = 10

    # --- Polling for briefs on a timer --------------------------------------
    #: **Off by default, for the sweeper's reason.** Ingesting a brief nobody
    #: asked for is the first thing in CROS that happens without a human, and
    #: an operator should turn that on rather than discover it. What it costs is
    #: worth stating plainly: a poll that finds nothing new costs nothing at all
    #: - a brief is claimed on the hash of its own text, so re-reading an
    #: unchanged file is recognised before anything is parsed - and a poll that
    #: finds a genuinely new brief costs one parse, once.
    # --- Measuring what was published --------------------------------------
    #: How often a live post is measured, as minutes after publication.
    #: Comma-separated. Dense early because a short's fate is decided in its
    #: first day, sparse afterwards because a settled post settles slowly.
    #: Empty falls back to the default in ``core.measurement.cadence``.
    measurement_offsets_minutes: str = "10,30,60,180,360,720,1440,2880,10080"
    #: **Off by default, like every other timer here**, and that took a
    #: decision. Reading a counter that is already public acts on nothing, so
    #: the argument for switching it on by default is strong - but "nothing is
    #: scheduled unless a human asked" is a *tested property* of this system,
    #: not an accident, and a measurement sweep is still a process that wakes
    #: up and talks to Google without being asked. It costs one quota unit per
    #: fifty posts, so an operator who wants it should say so once.
    measurement_enabled: bool = False
    #: Minutes between sweeps. The sweep itself decides which posts are due, so
    #: this only bounds how late an offset can be honoured.
    measurement_interval_minutes: Annotated[int, Field(ge=1, le=1440)] = 10

    discovery_poll_enabled: bool = False
    #: Minutes between polls. Ten is not a performance number: it is short
    #: enough that dropping a brief in the folder feels immediate and long
    #: enough that a folder nobody touches produces six log lines an hour.
    discovery_poll_interval_minutes: Annotated[int, Field(ge=1, le=1440)] = 10

    #: **Off by default, and a switch is not the permission.** Turning this on
    #: schedules a sweep of the campaign listings CROS has *written consent* to
    #: read; with no consent on file the sweep reads nothing and says so. The
    #: two are separate on purpose: the switch is the operator deciding to run
    #: it, and the grant is a platform agreeing to be read, and neither one
    #: substitutes for the other. See ``cros.campaign.discovery.consent``.
    listing_discovery_enabled: bool = False
    #: Longer than the mailbox poll, deliberately. A folder is the operator's
    #: own and costs nothing to look at; this is a request against somebody
    #: else's server under a rate the operator promised, and campaigns do not
    #: appear minute by minute.
    listing_discovery_interval_minutes: Annotated[int, Field(ge=5, le=1440)] = 60

    #: **The aggregator sweep: every clipping site declared in code.**
    #:
    #: Its own switch rather than riding on ``listing_discovery_enabled``,
    #: because the two read different things. That one reads listings a person
    #: entered in the database one at a time; this one reads the whole registry
    #: in ``campaign/discovery/site_catalog.py``, so turning it on widens what
    #: CROS fetches by however many sites somebody has since declared. A switch
    #: whose meaning changes when a source file changes is a switch that has to
    #: be flipped deliberately.
    #:
    #: Off by default, like every other thing in CROS that reaches out on a
    #: timer. It reads only hosts with live written consent whether it is on or
    #: not - the switch decides whether anything reads *unasked*.
    site_scrape_enabled: bool = False
    #: Longer than the listing sweep's default, because this one is several
    #: hosts per tick and each is spending a rate somebody promised. Campaigns
    #: do not appear minute by minute.
    site_scrape_interval_minutes: Annotated[int, Field(ge=15, le=1440)] = 120

    # --- Credential encryption ---------------------------------------------
    credential_encryption_key: SecretStr = SecretStr("")

    # --- Telling the operator something is waiting ---------------------------
    #: **Off by default**, for the third time and the same reason: nothing in
    #: CROS wakes up and acts unasked. This one is the least reversible of the
    #: three - the sweeper moves a row and the collector reads a counter, while
    #: this one puts a message in front of a person - so if anything deserves
    #: to be opted into, it is this.
    nudge_enabled: bool = False
    #: Minutes between looks. Not minutes between messages: the digest is sent
    #: only when what it would say has changed, so this bounds how *late* a
    #: change can be reported, not how often the phone buzzes.
    nudge_interval_minutes: Annotated[int, Field(ge=1, le=1440)] = 30

    #: **Announcements: what happened, rather than what is still true.**
    #:
    #: Its own switch rather than riding on ``nudge_enabled``, because the two
    #: are different appetites. An operator may want to be told the moment a
    #: payout lands and not want a standing reminder about a backlog, or the
    #: reverse. See :mod:`cros.control.announce`.
    announce_enabled: bool = False
    #: Minutes between drains. Shorter than the nudge's default on purpose:
    #: this one never repeats itself, so a short interval makes it prompt
    #: rather than noisy.
    announce_interval_minutes: Annotated[int, Field(ge=1, le=1440)] = 5

    #: **Campaign alerts: one rich card per newly parsed campaign.**
    #:
    #: A third switch beside the two above, because it is a third appetite and
    #: the noisiest of them by construction - one message per campaign, where
    #: the digest sends one per batch. An operator who wants to judge every
    #: campaign as it lands wants this; one who wants a morning summary does
    #: not, and neither is wrong. See :mod:`cros.control.alert`.
    campaign_alert_enabled: bool = False
    #: Minutes between looks. Short by default because this channel cannot
    #: repeat itself - every campaign is sent once - so frequency buys
    #: promptness and costs nothing in noise.
    campaign_alert_interval_minutes: Annotated[int, Field(ge=1, le=1440)] = 2
    #: The most cards one pass sends. A sweep that finds forty campaigns
    #: arrives as several quick batches instead of forty notifications at once;
    #: the remainder is not dropped, it is the next pass's batch.
    campaign_alert_per_pass: Annotated[int, Field(ge=1, le=25)] = 8
    # --- Control plane (M5; inert in M0) ------------------------------------
    telegram_bot_token: SecretStr = SecretStr("")
    #: ``NoDecode`` is load-bearing. A collection field is a "complex" type to
    #: pydantic-settings, and it JSON-decodes those in the env and dotenv
    #: sources *before* any validator runs - so ``CROS_TELEGRAM_ALLOWED_USER_IDS=``
    #: raised a SettingsError instead of reaching ``_parse_user_ids`` and
    #: meaning "nobody". Fail-closed became fail-to-start, and the whole
    #: process died at import for the value ``.env.example`` ships.
    telegram_allowed_user_ids: Annotated[frozenset[int], NoDecode] = frozenset()
    telegram_action_ttl_seconds: Annotated[int, Field(ge=60, le=86_400)] = 3_600
    #: **The board's anti-CSRF token, not a password.** The campaign board at
    #: ``/board`` changes state, so a page in another tab must not be able to
    #: POST to it; every mutating route wants this value in a header, which a
    #: cross-origin script can neither read nor set. Empty is the ordinary
    #: setting and does not disable anything: the API mints one per process and
    #: serves the page with it, so an open tab stops working across a restart
    #: and nothing else does. Set it only to drive ``/board``'s JSON API from a
    #: script that has to survive one. It is *not* authentication - the fence
    #: is the bind address, and this service listens on loopback.
    board_token: SecretStr = SecretStr("")

    # --- Safety -------------------------------------------------------------
    kill_switch_default: bool = False

    # --- Backups ------------------------------------------------------------
    #
    # Read by the compose stack rather than by any Python here, like the three
    # below it. They are declared anyway because ``.env.example`` is checked
    # against this class in both directions: a setting missing from the template
    # is one nobody can tell is unset, and a template line no setting reads is a
    # value an operator sets, restarts for, and watches do nothing.
    #
    # **Where the dumps go, and the rule is that it is not this machine's own
    # disk.** Empty here and *required* in ``docker-compose.yml``, which is the
    # only place that can enforce it: the backup container will not start
    # without a path, while `python -m cros.cli...` on the host has no business
    # caring where a container writes.
    backup_path: str = ""
    #: An ``mc`` pattern the media mirror skips. Empty mirrors the whole bucket.
    #: The half worth dropping when space runs out is ``clips/*``, which is
    #: re-renderable from plans that live in the database being dumped beside
    #: it - never ``assets/*``, which is footage fetched once from links that go
    #: dead.
    backup_media_exclude: str = ""
    backup_interval_seconds: Annotated[int, Field(ge=300)] = 86_400
    backup_keep_daily: Annotated[int, Field(ge=1)] = 7
    backup_keep_weekly: Annotated[int, Field(ge=0)] = 4

    # --- Validators ---------------------------------------------------------

    @field_validator("telegram_allowed_user_ids", mode="before")
    @classmethod
    def _parse_user_ids(cls, value: object) -> object:
        """Accept ``"111,222"`` from the environment.

        An empty value yields an empty set, meaning *nobody* is authorised.
        That is deliberate: an unconfigured control plane must be closed, not
        open (SPEC 49).
        """
        if value is None or value == "":
            return frozenset()
        if isinstance(value, str):
            parts = [p.strip() for p in value.split(",") if p.strip()]
            try:
                return frozenset(int(p) for p in parts)
            except ValueError as exc:
                raise ValueError(f"telegram_allowed_user_ids must be integers: {value!r}") from exc
        return value

    @field_validator("log_level")
    @classmethod
    def _validate_log_level(cls, value: str) -> str:
        allowed = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
        upper = value.upper()
        if upper not in allowed:
            raise ValueError(f"log_level must be one of {sorted(allowed)}, got {value!r}")
        return upper

    @field_validator("database_url")
    @classmethod
    def _validate_database_url(cls, value: str) -> str:
        if not value.startswith("postgresql+psycopg://"):
            raise ValueError(
                "database_url must use the postgresql+psycopg:// driver "
                f"(got {value.split('://', 1)[0]}://...)"
            )
        return value

    # --- Derived helpers ----------------------------------------------------

    @property
    def is_production(self) -> bool:
        return self.env is Environment.PRODUCTION

    def require_credential_encryption_key(self) -> str:
        """Return the Fernet key, or refuse.

        Called only by code that is about to touch stored credentials. M0 never
        calls it, so an empty key does not block development - but it can never
        be silently defaulted either.
        """
        key = self.credential_encryption_key.get_secret_value()
        if not key:
            raise ConfigurationError(
                "CROS_CREDENTIAL_ENCRYPTION_KEY is not set; refusing to handle credentials",
                remediation=(
                    'python -c "from cryptography.fernet import Fernet; '
                    'print(Fernet.generate_key().decode())"'
                ),
            )
        return key

    def require_telegram(self) -> tuple[str, frozenset[int]]:
        """Return the bot token and allowlist, or refuse (SPEC 4, SPEC 49)."""
        token = self.telegram_bot_token.get_secret_value()
        if not token:
            raise ConfigurationError("CROS_TELEGRAM_BOT_TOKEN is not set")
        if not self.telegram_allowed_user_ids:
            raise ConfigurationError(
                "CROS_TELEGRAM_ALLOWED_USER_IDS is empty; refusing to start an "
                "unrestricted control plane"
            )
        return token, self.telegram_allowed_user_ids


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Process-wide settings singleton."""
    return Settings()


def reset_settings_cache() -> None:
    """Clear the singleton. Tests only."""
    get_settings.cache_clear()
