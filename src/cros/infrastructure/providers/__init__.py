"""Real adapters for the AI-provider ports.

One module per provider, each behind the port in ``cros.core.ports`` that the
domain already talks to. Nothing here is imported by the domain, and nothing
here is required for CROS to start: a provider that is not installed refuses at
the step that needs it, naming what to install.

**The names below load on first use, not on import** (2026-11-28). Importing
``cros.infrastructure.providers.whisper`` runs this file first, and when it
imported ``wiring`` eagerly, the program on a maker's PC - which needs the
transcriber and nothing else - came with the campaign parsers, the models and
SQLAlchemy (``tests/unit/test_agent_boundary.py``). Every existing
``from cros.infrastructure.providers import X`` still works.
"""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cros.infrastructure.providers.whisper import WhisperTranscriber
    from cros.infrastructure.providers.wiring import (
        build_llm_client,
        configure_providers_from_settings,
        configure_publishing_from_settings,
    )

_WHERE = {
    "WhisperTranscriber": "cros.infrastructure.providers.whisper",
    "build_llm_client": "cros.infrastructure.providers.wiring",
    "configure_providers_from_settings": "cros.infrastructure.providers.wiring",
    "configure_publishing_from_settings": "cros.infrastructure.providers.wiring",
}

__all__ = [
    "WhisperTranscriber",
    "build_llm_client",
    "configure_providers_from_settings",
    "configure_publishing_from_settings",
]


def __getattr__(name: str) -> Any:
    module = _WHERE.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(import_module(module), name)
