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
from typing import Annotated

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

    # --- Credential encryption ---------------------------------------------
    credential_encryption_key: SecretStr = SecretStr("")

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

    # --- Safety -------------------------------------------------------------
    kill_switch_default: bool = False

    # --- Backups ------------------------------------------------------------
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
