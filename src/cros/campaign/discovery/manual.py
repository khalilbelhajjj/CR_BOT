"""Manual campaign ingestion - the default discovery path (V7 correction #1).

**Why this is the nominal path and not a fallback.**

SPEC 16.1 describes automatic discovery adapters. SPEC 6 forbids scraping,
circumventing anti-bot protection, and using private or unauthorised APIs.
Campaign-reward platforms do not, as far as I have been able to establish,
publish an API for *listing* available campaigns. An automatic adapter would
therefore have to do one of the forbidden things.

Rather than resolve that contradiction silently with a risky assumption
(SPEC 47), it is resolved in the open: the operator supplies the campaign -
by forwarding a link or pasting a brief - and CROS does everything after that
point. Deduplication, parsing, the ethical, legal and risk gates, eligibility,
scoring and ranking are all unchanged. Only the first hop is human.

This costs the operator seconds per campaign and costs the system nothing in
capability. An automatic ``CampaignSource`` is added the moment a real,
documented API key exists for a given platform - and not before.
"""

from __future__ import annotations

from datetime import datetime

from cros.core.clock import Clock, SystemClock
from cros.core.errors import UnsupportedCapabilityError
from cros.core.ports.campaign_source import RawCampaign
from cros.core.services.idempotency import content_hash


class ManualIngestSource:
    """A queue of campaigns submitted by the operator.

    Implements :class:`~cros.core.ports.campaign_source.CampaignSource`.
    ``supports_polling()`` returns ``False``, which is the honest answer: there
    is nothing authorised to poll.
    """

    def __init__(self, source_id: str = "manual", clock: Clock | None = None) -> None:
        self._source_id = source_id
        self._clock = clock or SystemClock()
        self._pending: list[RawCampaign] = []
        #: Briefs already submitted, by content hash. Stops an operator who
        #: pastes the same brief twice from paying for two LLM parses
        #: (V7 correction #8). The database unique constraint is the real
        #: guarantee; this only avoids the round trip.
        self._seen_hashes: set[str] = set()

    @property
    def source_id(self) -> str:
        return self._source_id

    def supports_polling(self) -> bool:
        """No authorised listing API exists, so CROS does not pretend one does."""
        return False

    def fetch(self, since: datetime | None = None) -> list[RawCampaign]:
        """Drain the queue of operator-submitted campaigns.

        ``since`` filters by submission time. Unlike a polling source this
        never raises: submitting by hand *is* the authorised path here.
        """
        if since is None:
            drained, self._pending = self._pending, []
            return drained

        keep: list[RawCampaign] = []
        drained = []
        for campaign in self._pending:
            (drained if campaign.discovered_at >= since else keep).append(campaign)
        self._pending = keep
        return drained

    # --- Ingestion API used by the Telegram control plane (M5) --------------

    def submit(
        self,
        *,
        raw_brief: str,
        title: str,
        url: str | None = None,
        external_id: str | None = None,
        advertiser: str | None = None,
        metadata: dict[str, str] | None = None,
    ) -> RawCampaign:
        """Queue a campaign the operator supplied.

        ``external_id`` defaults to the brief's content hash, which makes
        re-submission of an identical brief collide on the ``(source,
        external_id)`` unique constraint instead of creating a twin.
        """
        digest = content_hash(raw_brief)
        campaign = RawCampaign(
            source=self._source_id,
            external_id=external_id or digest[:32],
            url=url,
            title=title,
            raw_brief=raw_brief,
            discovered_at=self._clock.now(),
            advertiser=advertiser,
            metadata=metadata or {},
        )
        self._pending.append(campaign)
        self._seen_hashes.add(digest)
        return campaign

    def already_seen(self, raw_brief: str) -> bool:
        return content_hash(raw_brief) in self._seen_hashes

    @property
    def pending_count(self) -> int:
        return len(self._pending)


class UnauthorisedPollingSource:
    """A source for a platform with no sanctioned listing API.

    It exists so that "we cannot poll this platform" is a real, testable object
    in the system rather than a comment in a design document. Calling
    :meth:`fetch` raises; there is deliberately no code path that degrades into
    scraping (SPEC 6.1).
    """

    def __init__(self, source_id: str) -> None:
        self._source_id = source_id

    @property
    def source_id(self) -> str:
        return self._source_id

    def supports_polling(self) -> bool:
        return False

    def fetch(self, since: datetime | None = None) -> list[RawCampaign]:
        raise UnsupportedCapabilityError(
            "No authorised listing API for this source; use manual ingestion",
            source=self._source_id,
        )
