"""Campaign sources.

The default source is :class:`~cros.campaign.discovery.manual.ManualIngestSource`.
Automatic adapters are added per platform only where a documented, officially
sanctioned API exists - see the module docstring on ``manual.py`` for why.

Three sources poll now, and they divide on who owns what is read. Two poll the
operator's own property - a mailbox
(:class:`~cros.campaign.discovery.email_source.EmailIngestSource`) and a Drive
folder (:class:`~cros.campaign.discovery.drive_source.DriveIngestSource`). What
they share is in ``trust.py``; what they do differently is how a brief's origin
is established, and each keeps its own answer.

The third reads a platform's own pages
(:class:`~cros.campaign.discovery.listing_source.ListingIngestSource`), which
nobody here owns, so it asks a question the other two never had to: *are we
allowed*. The answer is a written permission somebody recorded, in
``consent.py``, and without one it fetches nothing at all.
"""

from cros.campaign.discovery.consent import (
    ConsentDecision,
    ConsentVerdict,
    FetchGrant,
    may_fetch,
)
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
from cros.campaign.discovery.listing_source import (
    CrawlPlan,
    ListingIngestSource,
    PageReader,
)
from cros.campaign.discovery.manual import ManualIngestSource
from cros.campaign.discovery.trust import TrustLevel

__all__ = [
    "ConsentDecision",
    "ConsentVerdict",
    "CrawlPlan",
    "DriveFile",
    "DriveFolderReader",
    "DriveIngestSource",
    "EmailIngestSource",
    "FetchGrant",
    "InboundMessage",
    "ListingIngestSource",
    "MailboxReader",
    "ManualIngestSource",
    "PageReader",
    "TrustLevel",
    "may_fetch",
]
