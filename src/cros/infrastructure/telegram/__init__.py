"""Telegram: the transport the control plane speaks through (SPEC 4).

Three pieces, and the boundary between them is what keeps Telegram out of
everything else:

``client``    the Bot API over HTTPS, and nothing about CROS;
``provider``  the notification port, implemented as inline keyboards;
``updates``   the poll loop, which turns a press into a control-plane call and
              decides nothing itself.
"""

from cros.infrastructure.telegram.client import BotApi
from cros.infrastructure.telegram.offsets import MemoryOffsetStore, UpdateOffsetStore
from cros.infrastructure.telegram.provider import TelegramNotificationProvider
from cros.infrastructure.telegram.updates import TelegramUpdates

__all__ = [
    "BotApi",
    "MemoryOffsetStore",
    "TelegramNotificationProvider",
    "TelegramUpdates",
    "UpdateOffsetStore",
]
