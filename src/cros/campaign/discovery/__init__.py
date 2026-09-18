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

The fourth is the aggregator
(:class:`~cros.campaign.discovery.site_source.SiteScrapeSource`). It reads the
same kind of page as the third under the same consent and through the same gate
(``guarded_read.py``); what differs is where the list of pages comes from - a
declaration in code (``sites.py``, ``site_catalog.py``) rather than a row
somebody entered. That is what makes "every clipping site on the market" a file
somebody appends to rather than a configuration task per platform.

**Importing this package registers the catalogue**, which is why adding a site
is one block in ``site_catalog.py`` and nothing else. It registers *declarations*
only: no grant, no fetch, no request, and a site with no recorded consent is
never read whatever the registry says.
"""

# Imported for its side effect: every class in it registers itself as it is
# defined, so importing this package is what makes the catalogue exist. Safe at
# the top of the block because ``site_catalog`` imports ``sites`` directly and
# never reaches back through this module.
from cros.campaign.discovery import site_catalog  # noqa: F401  (side effect: registration)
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
from cros.campaign.discovery.guarded_read import GuardedReader
from cros.campaign.discovery.listing_source import (
    CrawlPlan,
    ListingIngestSource,
    PageReader,
)
from cros.campaign.discovery.manual import ManualIngestSource
from cros.campaign.discovery.site_source import SiteScrapeSource
from cros.campaign.discovery.sites import (
    ClippingSiteScraper,
    SiteEntry,
    SiteSelectors,
    register_site,
    registered_sites,
)
from cros.campaign.discovery.trust import TrustLevel

__all__ = [
    "ClippingSiteScraper",
    "ConsentDecision",
    "ConsentVerdict",
    "CrawlPlan",
    "DriveFile",
    "DriveFolderReader",
    "DriveIngestSource",
    "EmailIngestSource",
    "FetchGrant",
    "GuardedReader",
    "InboundMessage",
    "ListingIngestSource",
    "MailboxReader",
    "ManualIngestSource",
    "PageReader",
    "SiteEntry",
    "SiteScrapeSource",
    "SiteSelectors",
    "TrustLevel",
    "may_fetch",
    "register_site",
    "registered_sites",
]
