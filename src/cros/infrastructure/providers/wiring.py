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

from cros.core.config import Settings, get_settings
from cros.core.errors import ConfigurationError
from cros.core.logging import get_logger
from cros.core.ports.llm import LLMClient
from cros.infrastructure.providers.anthropic_llm import AnthropicLLMClient

logger = get_logger(__name__)


def build_llm_client(settings: Settings | None = None) -> LLMClient:
    """Construct the configured model client. Raises if none is configured."""
    resolved = settings or get_settings()
    return AnthropicLLMClient(
        resolved.require_llm(),
        model=resolved.llm_model,
        effort=resolved.llm_effort,
        thinking_headroom=resolved.llm_thinking_headroom,
        timeout_s=resolved.llm_timeout_seconds,
        max_retries=resolved.llm_max_retries,
    )


def configure_providers_from_settings(
    settings: Settings | None = None, *, strict: bool = False
) -> bool:
    """Wire the campaign pipeline's providers. Returns whether it wired.

    Imported inside the function rather than at module scope: ``campaign_tasks``
    pulls in the Celery app and the whole worker package, and this module is
    imported by the CLI entry points too.
    """
    from cros.infrastructure.workers import campaign_tasks

    resolved = settings or get_settings()
    try:
        client = build_llm_client(resolved)
    except ConfigurationError:
        if strict:
            raise
        logger.warning(
            "providers.llm_unconfigured",
            remediation="set CROS_ANTHROPIC_API_KEY",
            consequence="briefs cannot be parsed or ethically reviewed",
        )
        return False

    campaign_tasks.configure_providers(llm=client)
    logger.info("providers.llm_configured", model=client.model_id, effort=resolved.llm_effort)
    return True
