"""Campaign sources.

The default source is :class:`~cros.campaign.discovery.manual.ManualIngestSource`.
Automatic adapters are added per platform only where a documented, officially
sanctioned API exists - see the module docstring on ``manual.py`` for why.
"""

from cros.campaign.discovery.email_source import (
    EmailIngestSource,
    InboundMessage,
    MailboxReader,
    TrustLevel,
)
from cros.campaign.discovery.manual import ManualIngestSource

__all__ = [
    "EmailIngestSource",
    "InboundMessage",
    "MailboxReader",
    "ManualIngestSource",
    "TrustLevel",
]
