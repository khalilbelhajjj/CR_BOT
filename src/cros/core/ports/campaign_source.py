"""Campaign discovery port (SPEC 16.1).

**V7 correction #1.** SPEC 16.1 describes automatic discovery adapters; SPEC 6
forbids scraping, anti-bot circumvention and unauthorised private APIs.
Campaign-reward platforms do not, as far as I have been able to establish,
expose a public *listing* API. Those two rules cannot both be satisfied by an
automatic adapter, so the contradiction is resolved explicitly rather than
silently:

* the **default** implementation is ``ManualIngestSource`` - the operator
  forwards a link or a brief and CROS parses, scores and ranks it;
* an **automatic** adapter is added only for a platform where a documented,
  officially sanctioned API key exists.

``supports_polling()`` is how a source declares which of the two it is. A
source that cannot poll is not broken; it is honest.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol, runtime_checkable


@dataclass(frozen=True, slots=True)
class RawCampaign:
    """A campaign exactly as the source provided it, before any interpretation.

    Stored verbatim. Every downstream decision is reproducible only if the
    original input survives unmodified, so parsing never overwrites this.
    """

    source: str
    external_id: str
    url: str | None
    title: str
    raw_brief: str
    discovered_at: datetime
    advertiser: str | None = None
    #: Whatever the ingress knows beside the brief, on its way to the row's
    #: ``extra`` (a ``jsonb`` column). ``Any`` rather than ``str`` because the
    #: values are JSON, not text: the site ingress carries the listing's own
    #: figures here as ``[[label, value], ...]``, an ordered list precisely
    #: because a JSON *object* would have its keys re-sorted by Postgres. Read
    #: by people and by nothing that decides.
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.external_id.strip():
            raise ValueError("RawCampaign.external_id must not be empty")
        if not self.raw_brief.strip():
            raise ValueError("RawCampaign.raw_brief must not be empty")


@runtime_checkable
class CampaignSource(Protocol):
    """A place campaigns come from."""

    @property
    def source_id(self) -> str: ...

    def supports_polling(self) -> bool:
        """True only when an officially authorised listing API is available.

        Returning ``True`` without such an API would mean scraping, which is
        forbidden (SPEC 6). This flag is what keeps that decision visible in
        code review instead of buried in an adapter.
        """
        ...

    def fetch(self, since: datetime | None = None) -> list[RawCampaign]:
        """Return campaigns from this source.

        Raises:
            UnsupportedCapabilityError: when ``supports_polling()`` is False.
        """
        ...
