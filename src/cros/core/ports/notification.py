"""Notification / control-plane port (SPEC 4, SPEC 23).

Telegram is the control plane, but the domain does not know that. It knows it
can present a message with a set of one-shot actions and receive back which one
a human chose.

The critical contract detail: :class:`ActionButton` carries only an opaque
``action_id``. The transport must never encode entity ids, states or intents in
the callback payload. Telegram callback data is unsigned, replayable, and
64 bytes - anything meaningful put there is both forgeable and truncated. The
id points at a row in ``telegram_actions`` that holds the expected state and is
consumed atomically (SPEC 4, SPEC 15).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable
from uuid import UUID


@dataclass(frozen=True, slots=True)
class ActionButton:
    """One button. ``action_id`` is an opaque pointer, never a command."""

    action_id: UUID
    label: str

    def __post_init__(self) -> None:
        if not self.label.strip():
            raise ValueError("ActionButton.label must not be empty")


@dataclass(frozen=True, slots=True)
class OutboundMessage:
    text: str
    buttons: tuple[ActionButton, ...] = ()
    #: Storage key of a media file to attach (the MP4 for a video review).
    media_key: str | None = None
    media_caption: str | None = None
    parse_mode: str | None = None
    metadata: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class DeliveredMessage:
    chat_id: int
    message_id: int


@runtime_checkable
class NotificationProvider(Protocol):
    def send(self, message: OutboundMessage) -> DeliveredMessage:
        """Deliver a message to the operator.

        Raises:
            ProviderUnavailableError: delivery failed. Callers must treat an
                undelivered approval request as *not approved*.
        """
        ...

    def edit(self, delivered: DeliveredMessage, message: OutboundMessage) -> DeliveredMessage:
        """Replace a message in place - used to strip buttons once consumed,
        so a stale message cannot be clicked a second time from scrollback."""
        ...
