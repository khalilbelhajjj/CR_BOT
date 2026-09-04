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
from datetime import date, datetime

from cros.campaign.discovery import FetchGrant
from cros.core.domain.enums import PostVisibility, Remedy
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
    #: The brief's own sentences that the parser could not map onto the schema,
    #: verbatim. Empty is the ordinary case and means the spec covers the whole
    #: brief - it does not mean the brief was simple.
    #:
    #: Verbatim, and that is the point: the count of them is already on the
    #: card in ``state_reason``, and a count is what the operator was being
    #: asked to approve before this field existed. These are obligations - a
    #: link in a bio, an overlay, a pinned comment the payout depends on - and
    #: releasing them is a claim to have read them.
    unparsed_clauses: tuple[str, ...] = ()

    def days_left(self, now: datetime) -> int | None:
        """Whole days until the campaign window closes, floor zero.

        ``None`` when no end date was ever parsed - which is not "no deadline",
        it is "we do not know", and the renderer says so.
        """
        if self.ends_at is None:
            return None
        return max((self.ends_at - now).days, 0)


@dataclass(frozen=True, slots=True)
class ClipView:
    """One clip, as much of it as an operator needs to approve or reject.

    Everything here is measured rather than planned. QC has already compared
    the file against the plan by the time a clip reaches review, so the frame
    and the duration on this view are the *file's* - what the operator is about
    to watch, not what was asked for. A card showing the plan's numbers beside
    a video that does not match them would be worse than showing none.
    """

    clip_id: uuid.UUID
    state: str
    content_type: str
    #: ``name vN``, or ``None`` when the template row has since been deleted.
    template: str | None = None
    duration_s: float | None = None
    width: int | None = None
    height: int | None = None
    size_bytes: int | None = None
    #: The campaign this clip is for, for context. A clip cut from an asset
    #: that belongs to no campaign is legitimate, and shows nothing here.
    campaign_title: str | None = None
    #: Why the clip is where it is - for a clip at review, what QC concluded.
    state_reason: str | None = None
    #: True when a fetchable URL for the file was produced. False means the
    #: card carries no video, and says so rather than implying one is above it.
    has_video: bool = False
    #: The line burned over the clip's opening seconds, when there is one. The
    #: exception to this view's "everything is measured" rule, and deliberately:
    #: it is the one thing on the card the operator can judge *before* watching,
    #: and the words are what a scrolling viewer decides on.
    hook_card: str | None = None

    @property
    def frame(self) -> str | None:
        """``1080x1920``, or ``None`` when either dimension is unmeasured.

        Both or neither: half a frame size is not a frame size, and printing
        ``1080x?`` invites the reader to supply the other half themselves.
        """
        if self.width is None or self.height is None:
            return None
        return f"{self.width}x{self.height}"


@dataclass(frozen=True, slots=True)
class AccountView:
    """One publishing channel, as much as an operator needs to see on a phone.

    ``unestablished`` is the field this exists for. An unknown metric is not a
    zero: a brief that tests followers rejects an account whose follower count
    nobody has typed in (SPEC 17), so "what is still missing" is the difference
    between a channel that can satisfy a campaign and one that cannot, and it
    belongs on the card rather than behind a second command.
    """

    account_id: uuid.UUID
    platform: str
    handle: str
    health: str
    allocatable: bool
    #: Labels of the things eligibility can test and this account has not
    #: established. Empty means every testable field is filled in.
    unestablished: tuple[str, ...] = ()
    followers: int | None = None
    niches: tuple[str, ...] = ()

    @property
    def label(self) -> str:
        return f"{self.platform}:{self.handle}"


@dataclass(frozen=True, slots=True)
class ChannelChoice:
    """One channel, and whether this campaign's brief will accept a post from it.

    Two fields rather than one filtered list, because a channel that cannot
    serve a campaign is not the same as a channel that does not exist. The
    operator looking at a card with one button needs to know whether the other
    three channels are missing, unhealthy, or simply wrong for this brief - and
    only the last of those is answered here.
    """

    account: AccountView
    #: The brief requirement this channel fails, in the gate's own words.
    #: ``None`` means it fits, and only a fitting channel is offered a button.
    refusal: str | None = None

    @property
    def offered(self) -> bool:
        return self.refusal is None


@dataclass(frozen=True, slots=True)
class PostView:
    """One publication attempt, as much as an operator needs on a phone.

    Two fields carry the whole of what M7 insists on. ``last_views`` is
    ``None`` when nothing has ever been observed, and that is **not zero** - a
    post nobody has looked at is unmeasured, and a card that printed "0 views"
    would be CROS asserting a number it does not have. ``published_at`` is
    likewise ``None`` until a human confirms the post is live, because until
    then nothing is.
    """

    post_id: uuid.UUID
    state: str
    platform: str
    #: ``platform:handle`` of the channel this was prepared for.
    account_label: str
    clip_id: uuid.UUID
    campaign_title: str | None = None
    url: str | None = None
    caption: str | None = None
    published_at: datetime | None = None
    state_reason: str | None = None
    #: The most recent observation, and when it was taken. Both or neither.
    last_views: int | None = None
    last_observed_at: datetime | None = None
    #: How many observations exist at all. Zero is the honest answer for a
    #: post that has been live a week and never been looked at, and it is the
    #: number that tells an operator this card is the job.
    observations: int = 0
    #: Who the platform last said could watch it, lower-cased as the platform
    #: words it. ``None`` means no source has reported an audience, which is
    #: not the same as public.
    visibility: str | None = None

    @property
    def reachable(self) -> bool | None:
        """Whether anybody but the owner could open it, or ``None`` if unknown.

        Three-valued on purpose. A card that turned "nobody has reported an
        audience" into "it is fine" would be the same silent optimism that let
        a private post sit in the history for three days.
        """
        if self.visibility is None:
            return None
        return PostVisibility(self.visibility.upper()).reachable

    def age_days(self, now: datetime) -> int | None:
        """Whole days since it went live, or ``None`` if it has not."""
        if self.published_at is None:
            return None
        return max((now - self.published_at).days, 0)

    def measured_days_ago(self, now: datetime) -> int | None:
        if self.last_observed_at is None:
            return None
        return max((now - self.last_observed_at).days, 0)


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


@dataclass(frozen=True, slots=True)
class SourcesView:
    """What CROS may read automatically, as of one moment.

    ``today`` is carried rather than looked up when the card is rendered, for
    the reason every other view in this module carries its clock: whether a
    grant has expired is a fact about a moment, and a card that decided it at
    render time would answer a different question from the one the service was
    asked.
    """

    grants: tuple[FetchGrant, ...]
    #: The listing URLs actually swept - the active ones. A retired plan is on
    #: file and is not read, and a card that showed it would suggest otherwise.
    listings: tuple[str, ...]
    today: date
