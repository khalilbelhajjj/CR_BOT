"""Campaign sources.

The default source is :class:`~cros.campaign.discovery.manual.ManualIngestSource`.
Automatic adapters are added per platform only where a documented, officially
sanctioned API exists - see the module docstring on ``manual.py`` for why.

Two sources poll, and both poll something the operator owns rather than a
platform that never agreed to be read: a mailbox
(:class:`~cros.campaign.discovery.email_source.EmailIngestSource`) and a Drive
folder (:class:`~cros.campaign.discovery.drive_source.DriveIngestSource`). What
they share is in ``trust.py``; what they do differently is how a brief's origin
is established, and each keeps its own answer.
"""

from cros.campaign.discovery.drive_source import (
    DriveFile,
    DriveFolderReader,
    DriveIngestSource,
)
from cros.campaign.discovery.email_source import (
    EmailIngestSource,
    InboundMessage,
    MailboxReader,
)
from cros.campaign.discovery.manual import ManualIngestSource
from cros.campaign.discovery.trust import TrustLevel

__all__ = [
    "DriveFile",
    "DriveFolderReader",
    "DriveIngestSource",
    "EmailIngestSource",
    "InboundMessage",
    "MailboxReader",
    "ManualIngestSource",
    "TrustLevel",
]
