"""Trim the site's own name off titles that are already on file.

:func:`~cros.campaign.discovery.web_text.without_site_name` fixed the titles
arriving from a listing, and reached nothing already stored: a campaign is
deduped on ``content_hash``, so the next sweep recognises those pages as ones it
has seen and does not rewrite the row. The twenty-eight clipping.net campaigns
parked on the board still read *"Join Drake Campaign | CLIPPING | CLIPPING"* on
the line the operator reads first.

**A re-parse does not do it either**, which is what makes this its own pass:
``--reparse`` returns a campaign to ``DEDUPED``, and the title was taken before
that - by discovery, off the page's ``<title>`` - so the spec is read again and
the title stays exactly as it was.

The work is split so that what decides can be tested without a database: this
module computes the repairs from ``(id, title, url)`` triples and writes nothing.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Final

from cros.campaign.discovery.web_text import without_site_name

#: Where the title the page gave is kept when a repair overwrites it. A trim is
#: a judgement about presentation - which is exactly the kind of change that
#: should be reversible without a fetch - so the original goes on
#: ``Campaign.extra`` rather than nowhere. Written once: a second pass over an
#: already-trimmed row must not record the trimmed title as the given one.
TITLE_AS_GIVEN: Final[str] = "title_as_given"


@dataclass(frozen=True)
class Retitling:
    """One campaign's title before and after the trim."""

    campaign_id: uuid.UUID
    was: str
    now: str


def pending_retitlings(
    rows: Iterable[tuple[uuid.UUID, str, str | None]],
) -> tuple[Retitling, ...]:
    """The rows whose stored title still carries the site's own name.

    A campaign with no URL is left alone: the trim needs a host to compare
    against, and inventing one from the source id would guess. So a brief that
    arrived from Drive or a mailbox - whose title is a file name or a subject
    line, never a page's ``<title>`` - is not touched at all, which is right for
    a repair whose whole subject is site boilerplate.
    """
    repairs: list[Retitling] = []
    for campaign_id, title, url in rows:
        if not url:
            continue
        trimmed = without_site_name(title, url=url)
        if trimmed != title:
            repairs.append(Retitling(campaign_id=campaign_id, was=title, now=trimmed))
    return tuple(repairs)
