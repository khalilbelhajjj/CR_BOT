"""Structured logging (SPEC 33, SPEC 39, SPEC 40).

Logs are events, not prose. Every record is a JSON object carrying the ambient
correlation context, and every record passes through the redaction processor
before it is rendered - including records emitted by third-party libraries,
which is precisely where an unexpected token tends to surface.
"""

from __future__ import annotations

import logging
import sys
from typing import Any

import structlog

from cros.core.config import LogFormat, Settings, get_settings
from cros.core.correlation import get_context_fields, get_correlation_id
from cros.core.redaction import redact

_configured = False


def _add_correlation(
    _logger: Any, _method: str, event_dict: structlog.types.EventDict
) -> structlog.types.EventDict:
    """Attach the ambient correlation id and context fields."""
    correlation_id = get_correlation_id()
    if correlation_id is not None:
        event_dict.setdefault("correlation_id", correlation_id)
    for key, value in get_context_fields().items():
        event_dict.setdefault(key, value)
    return event_dict


def _redact_processor(
    _logger: Any, _method: str, event_dict: structlog.types.EventDict
) -> structlog.types.EventDict:
    """Last line of defence before rendering."""
    return redact(event_dict)  # type: ignore[no-any-return]


def _add_service(
    _logger: Any, _method: str, event_dict: structlog.types.EventDict
) -> structlog.types.EventDict:
    event_dict.setdefault("service", "cros")
    return event_dict


def configure_logging(settings: Settings | None = None, *, force: bool = False) -> None:
    """Configure structlog and the stdlib root logger. Idempotent."""
    global _configured
    if _configured and not force:
        return

    settings = settings or get_settings()

    shared_processors: list[structlog.types.Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        _add_service,
        _add_correlation,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
        _redact_processor,
    ]

    renderer: structlog.types.Processor
    if settings.log_format is LogFormat.CONSOLE:
        renderer = structlog.dev.ConsoleRenderer(colors=False)
    else:
        renderer = structlog.processors.JSONRenderer(sort_keys=True)

    structlog.configure(
        processors=[*shared_processors, structlog.stdlib.ProcessorFormatter.wrap_for_formatter],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )

    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=shared_processors,
        processors=[structlog.stdlib.ProcessorFormatter.remove_processors_meta, renderer],
    )

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)

    root = logging.getLogger()
    for existing in list(root.handlers):
        root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(settings.log_level)

    # Third-party noise that is never actionable for an operator.
    #
    # ``httpx`` is not on this list for noise. It logs every request at INFO as
    # the full URL, and the Telegram bot token lives *in the URL* - so at INFO
    # the credential that controls the whole control plane is written to stdout
    # on every poll, which is several times a minute, for ever. The care taken
    # elsewhere to keep the token out of exception messages buys nothing while
    # this is unset. ``httpcore`` is its transport and logs the same thing.
    for noisy in (
        "botocore",
        "boto3",
        "urllib3",
        "s3transfer",
        "asyncio",
        "httpx",
        "httpcore",
    ):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    _configured = True


def get_logger(name: str | None = None) -> structlog.stdlib.BoundLogger:
    """Return a bound logger. Configures logging on first use."""
    if not _configured:
        configure_logging()
    return structlog.stdlib.get_logger(name)
