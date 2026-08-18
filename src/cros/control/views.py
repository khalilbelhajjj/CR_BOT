"""What the control plane shows, as data (SPEC 4, SPEC 46).

These carry everything a message needs and nothing a message does not. They are
plain values, so :mod:`cros.control.render` is a pure function of them and can
be tested against a hand-built view with no database in sight.

The rule they exist to enforce: **the renderer never touches an ORM row.** A
renderer holding a live row can lazy-load a relationship halfway through
formatting a message, which turns "draw a card" into a query nobody can see.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime

from cros.core.domain.enums import Remedy
from cros.core.economics import CampaignScore
from cros.core.services.kill_switch import KillSwitchState


@dataclass(frozen=True, slots=True)
class CampaignView:
    """One campaign, as much of it as an operator needs to decide."""

    campaign_id: uuid.UUID
    title: str
    state: str
    advertiser: str | None = None
    url: str | None = None
    #: Why the campaign is where it is - the reason written by whatever moved
    #: it. For a parked campaign this is the whole message.
    state_reason: str | None = None
    #: ``None`` when the campaign has never been scored, which is true of every
    #: campaign parked before it reached the economic engine.
    score: CampaignScore | None = None
    ends_at: datetime | None = None
    #: What a human would have to change for this campaign to move, when the
    #: gate that parked it knew (SPEC 17). Drives both a headline on the card
    #: and which buttons the card gets.
    remedy: Remedy | None = None

    def days_left(self, now: datetime) -> int | None:
        """Whole days until the campaign window closes, floor zero.

        ``None`` when no end date was ever parsed - which is not "no deadline",
        it is "we do not know", and the renderer says so.
        """
        if self.ends_at is None:
            return None
        return max((self.ends_at - now).days, 0)


@dataclass(frozen=True, slots=True)
class StatusView:
    """The system at a glance."""

    kill_switch: KillSwitchState
    #: Campaign state -> how many are in it. Only non-zero states appear.
    counts: dict[str, int]
    #: Campaigns waiting on a human, by state. A subset of ``counts``.
    awaiting_human: dict[str, int]
    generated_at: datetime

    @property
    def total(self) -> int:
        return sum(self.counts.values())
