"""Notification / control-plane port (SPEC 4, SPEC 23).

The dashboard is the control plane, and the domain does not know that either.
It knows it can present a message with a set of one-shot actions and receive
back which one a human chose. That indifference is what let the transport be
replaced without the pipeline noticing: Telegram was the first implementation
of this port and was removed on 2026-09-29, and nothing below this line
changed.

The critical contract detail: :class:`ActionButton` carries only an opaque
``action_id``. The transport must never encode entity ids, states or intents in
the payload that comes back. A press arrives over a channel the domain does not
control, so anything meaningful carried in it is forgeable. The id points at a
row in ``telegram_actions`` - still the table's name, because renaming a table
is a migration and not a rename - which holds the expected state and is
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
    #: A URL the transport's own servers can fetch the media from. Only
    #: usable where the object store is reachable from the public internet;
    #: on a local deployment it is not, which is what ``media_bytes`` is for.
    media_key: str | None = None
    #: The media itself. Preferred over ``media_key`` when both are set,
    #: because bytes work everywhere and a URL only works sometimes: a
    #: presigned link to a loopback address is a link the transport cannot
    #: resolve, and the operator gets a card with no video and no explanation.
    media_bytes: bytes | None = None
    #: Filename to present the upload under. Transports use it to infer a
    #: content type, so the extension is load-bearing.
    media_filename: str = "clip.mp4"
    media_caption: str | None = None
    parse_mode: str | None = None
    #: Ask for a typed answer rather than offering choices - the two decisions
    #: no keyboard can carry, a post's URL and a view count. The transport is
    #: expected to aim the operator's keyboard at *this* message, so the answer
    #: comes back attached to it and can be routed without a conversation
    #: state anywhere.
    force_reply: bool = False
    #: Greyed-out hint inside the input box. Only meaningful with
    #: ``force_reply``.
    input_placeholder: str | None = None
    #: An answer to put *in* the box, already written, for the operator to send
    #: or edit. Only meaningful with ``force_reply``, and only some surfaces can
    #: honour it - Telegram cannot prefill a reply, so it ignores this exactly
    #: as it ignores anything else it has no widget for.
    #:
    #: Different in kind from ``input_placeholder``, which is a hint about the
    #: *format* and is never submitted. This is a default answer, so it is only
    #: ever offered where a default is honest and the operator can see it before
    #: it is sent.
    suggested_reply: str | None = None
    metadata: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Buttons and a question are mutually exclusive, and that is a real
        constraint rather than tidiness: one message carries one ``reply_markup``,
        so a message asking for both would silently lose one of them - and the
        half that survives decides whether the operator can answer at all."""
        if self.force_reply and self.buttons:
            raise ValueError("OutboundMessage cannot both offer buttons and ask for a reply")


@dataclass(frozen=True, slots=True)
class DeliveredMessage:
    chat_id: int
    message_id: int


@runtime_checkable
class NotificationProvider(Protocol):
    #: **Whether this transport can fetch a link itself.** False is the safe
    #: reading and the one Telegram needs: its servers fetch the URL, and on a
    #: deployment whose object store listens on loopback that fetch resolves
    #: for nobody - so a clip card uploads the bytes instead. A transport
    #: whose *reader* is on this machine, such as a browser on the operator's
    #: own laptop, sets it True and gets the presigned link, which is the same
    #: frame without paying to move the file twice.
    #:
    #: Declared on the port rather than sniffed per transport, because the
    #: alternative was a caller asking "is this the Telegram one" - a check
    #: that names an implementation and is wrong the moment there is a third.
    fetches_media_urls: bool = False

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
