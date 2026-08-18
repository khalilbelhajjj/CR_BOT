"""Real adapters for the AI-provider ports.

One module per provider, each behind the port in ``cros.core.ports`` that the
domain already talks to. Nothing here is imported by the domain, and nothing
here is required for CROS to start: a provider that is not installed refuses at
the step that needs it, naming what to install.
"""

from __future__ import annotations

from cros.infrastructure.providers.anthropic_llm import AnthropicLLMClient
from cros.infrastructure.providers.whisper import WhisperTranscriber
from cros.infrastructure.providers.wiring import (
    build_llm_client,
    configure_providers_from_settings,
    configure_publishing_from_settings,
)

__all__ = [
    "AnthropicLLMClient",
    "WhisperTranscriber",
    "build_llm_client",
    "configure_providers_from_settings",
    "configure_publishing_from_settings",
]
