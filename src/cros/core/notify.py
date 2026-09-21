"""Which of the things that happened are worth telling a person about.

The digest in :mod:`cros.core.attention` answers *what is true now* - four clips
waiting, a source down, a provider a week from empty - and re-sends only when
that changes. This answers a different question: *what just happened*. A payout
arriving is not a state anybody is stuck in; it is a moment, and a moment said
once is said correctly.

**Why the audit log is the source and not a new table.** Every event below is
already written to ``events``, append-only, ordered, with the actor and the
reason. A second table recording the same facts for the purpose of announcing
them would be a second thing to write to at every call site, and the first one
somebody forgets is the one that goes quiet. A cursor over the log costs a row
in ``system_flags``.

**"Notify me about everything" cannot be taken literally.** One clip render
writes a dozen events and one metrics sweep writes one per live post per ten
minutes; a channel that carried all of it would be muted inside a day, and a
muted channel is worse than none because the operator believes they would have
been told. So :data:`ANNOUNCED` is a closed allowlist, and every exclusion below
is argued rather than assumed.

**Batched, never one message per event.** Ten clips finishing produces one line
saying ten clips finished. Telegram rate-limits, and a phone that buzzes ten
times for one pipeline run teaches its owner to stop looking.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Final

from cros.core.domain.events import EventType


@dataclass(frozen=True, slots=True)
class Announcement:
    """One notable thing that happened, reduced to what a phone should say."""

    event_type: EventType
    occurred_at: datetime
    #: Free text from the event's own reason, already clipped by the store.
    detail: str = ""

    @property
    def is_loud(self) -> bool:
        """Whether this should lead the message regardless of when it happened.

        Money and safety. Everything else is chronology.
        """
        return self.event_type in LOUD


#: What gets announced, and the sentence each one becomes.
#:
#: The plural is used when several arrive in one batch, which is the whole
#: reason both forms are here: "3 clips are ready to watch" and "1 clip is
#: ready to watch" are the same event type and different sentences, and a card
#: that said "1 clips" reads as a bug in the card.
ANNOUNCED: Final[dict[EventType, tuple[str, str]]] = {
    # --- Money. Never suppressed: this is what the system is for. ----------
    EventType.PAYOUT_RECORDED: ("payout recorded", "payouts recorded"),
    EventType.SUBMISSION_RECORDED: ("submission recorded", "submissions recorded"),
    EventType.DISPUTE_CREATED: ("dispute opened", "disputes opened"),
    # --- Distribution. A post going live is the moment work becomes real. ---
    EventType.PUBLISHED: ("post went live", "posts went live"),
    EventType.PUBLISH_FAILED: ("publication failed", "publications failed"),
    EventType.ASSISTED_PACKAGE_PREPARED: (
        "package ready for you to post",
        "packages ready for you to post",
    ),
    # A post's audience changing is the one measurement fact worth a message:
    # it is the difference between "earning nothing" and "earning nothing
    # because nobody can see it", and only the operator can fix it.
    EventType.POST_NOT_REACHABLE: ("post nobody can watch", "posts nobody can watch"),
    EventType.POST_REACHABLE_AGAIN: ("post visible again", "posts visible again"),
    # --- Campaigns. The arrivals and the verdicts, not the steps between. ---
    EventType.CAMPAIGN_DISCOVERED: ("new campaign found", "new campaigns found"),
    EventType.CAMPAIGN_RECOMMENDED: ("campaign worth doing", "campaigns worth doing"),
    EventType.CAMPAIGN_REJECTED: ("campaign refused by a gate", "campaigns refused by a gate"),
    EventType.CAMPAIGN_APPROVED: ("campaign approved", "campaigns approved"),
    EventType.CAMPAIGN_ACTIVATED: ("campaign is live", "campaigns are live"),
    EventType.CAMPAIGN_COMPLETED: ("campaign finished", "campaigns finished"),
    EventType.CAMPAIGN_EXPIRED: ("campaign window closed", "campaign windows closed"),
    EventType.MANUAL_JOIN_REQUESTED: ("campaign needs you to join", "campaigns need you to join"),
    # --- Content. The two ends, and nothing in the middle. -----------------
    EventType.VIDEO_REVIEW_REQUESTED: ("clip ready to watch", "clips ready to watch"),
    EventType.QC_FAILED: ("clip failed QC", "clips failed QC"),
    # --- Safety. Loud, always. ---------------------------------------------
    EventType.KILL_SWITCH_ACTIVATED: ("KILL SWITCH ON", "KILL SWITCH ON"),
    EventType.KILL_SWITCH_DEACTIVATED: ("kill switch released", "kill switch released"),
    EventType.ACCOUNT_QUARANTINED: ("channel quarantined", "channels quarantined"),
    EventType.ACCOUNT_RELEASED: ("channel released", "channels released"),
    # Somebody overrode a gate. The single most important line the audit log
    # carries, and the operator should see it even when they are the somebody -
    # because the day they are not is the day it matters.
    EventType.ETHICAL_FLAG_CLEARED: ("ethical finding released", "ethical findings released"),
    EventType.RISK_FACTOR_ACCEPTED: ("risk factor accepted", "risk factors accepted"),
    # --- The machine itself. Only its failures. ----------------------------
    # A backup that stops working is invisible by construction and stays that
    # way until it is needed. This project ran with no backups at all for days
    # because a required path was missing and nothing said so out loud.
    EventType.BACKUP_FAILED: ("BACKUP FAILED", "BACKUP FAILURES"),
    # Somebody who is not the operator tried to command the bot. Rare enough
    # to never be noise, and the one thing that cannot wait for a digest.
    EventType.UNAUTHORISED_ACCESS_ATTEMPT: (
        "unauthorised attempt to command CROS",
        "unauthorised attempts to command CROS",
    ),
    # A supplied URL resolved to a private address. Either a mistake worth
    # knowing about, or somebody probing the inside of the network.
    EventType.SSRF_BLOCKED: ("blocked an unsafe URL", "blocked unsafe URLs"),
}

#: Announced first, whenever they appear in a batch.
LOUD: Final[frozenset[EventType]] = frozenset(
    {
        EventType.BACKUP_FAILED,
        EventType.UNAUTHORISED_ACCESS_ATTEMPT,
        EventType.SSRF_BLOCKED,
        EventType.KILL_SWITCH_ACTIVATED,
        EventType.ACCOUNT_QUARANTINED,
        EventType.PAYOUT_RECORDED,
        EventType.DISPUTE_CREATED,
        EventType.PUBLISH_FAILED,
        EventType.ETHICAL_FLAG_CLEARED,
        EventType.RISK_FACTOR_ACCEPTED,
    }
)

#: Deliberately **not** announced, and why. Kept as data rather than as a
#: comment so a future event type is a decision somebody makes rather than a
#: silence somebody inherits - a test asserts every member of ``EventType`` is
#: in exactly one of these two maps.
NOT_ANNOUNCED: Final[dict[EventType, str]] = {
    EventType.COST_RECORDED: "one per model call; the runway warning is the useful form",
    EventType.METRIC_RECORDED: "one per live post per sweep; the numbers are on the dashboard",
    EventType.RECONCILIATION_RUN: "runs on a timer and says nothing new unless a payout moved",
    EventType.CAMPAIGN_DEDUPED: "a brief arriving twice is housekeeping, not news",
    EventType.CAMPAIGN_PARSED: "an intermediate step; the verdict is what matters",
    EventType.CAMPAIGN_SCORED: "same - RECOMMENDED is the announced end of that walk",
    EventType.ETHICAL_REVIEWED: "the gate running is not news; its refusal is",
    EventType.LEGAL_REVIEWED: "as above",
    EventType.RISK_REVIEWED: "as above",
    EventType.ELIGIBILITY_CHECKED: "as above",
    EventType.ASSET_INGESTED: "footage arriving is a step, not an outcome",
    EventType.ASSET_TRANSCRIBED: "as above",
    EventType.MOMENT_DETECTED: "as above, and there are several per asset",
    EventType.CLIP_GENERATED: "VIDEO_REVIEW_REQUESTED is the same clip, one step later",
    EventType.QC_PASSED: "success at an internal check is not a message",
    EventType.PUBLISH_REQUESTED: "PUBLISHED or PUBLISH_FAILED is the answer",
    EventType.VIDEO_APPROVED: "the operator just pressed it; telling them is an echo",
    EventType.VIDEO_REJECTED: "as above",
    EventType.ACCOUNT_HEALTH_CHANGED: "QUARANTINED and RELEASED are the halves worth hearing",
    EventType.RATE_LIMIT_BLOCKED: "by design and frequent; a ceiling working is not a fault",
    EventType.CRITICAL_TASK_BLOCKED: "the kill switch is already announced; this is its echo",
    EventType.SWEEP_ATTEMPTED: "the sweeper working is the normal case",
    EventType.SWEEP_STALLED: "surfaced as a count in /sweep, not one message per stall",
    EventType.BACKUP_COMPLETED: "daily and normal; only its failure is news",
    EventType.SYSTEM_STARTED: "containers restart for ordinary reasons",
    EventType.STATE_TRANSITIONED: "the generic form of events already announced specifically",
    EventType.DUPLICATE_OPERATION_REFUSED: "idempotency working as designed",
    EventType.ILLEGAL_TRANSITION_REFUSED: "a developer signal; it belongs in the log, not a phone",
    EventType.TELEGRAM_ACTION_ISSUED: "the operator is looking at the button as it is issued",
    EventType.TELEGRAM_ACTION_CONSUMED: "they just pressed it; telling them is an echo",
    EventType.TELEGRAM_ACTION_REFUSED: "a stale button is ordinary and answered in the chat",
}


@dataclass(frozen=True, slots=True)
class CampaignAlert:
    """One newly parsed campaign, as much of it as a phone should carry.

    **Why this is not an :class:`Announcement`.** The digest above counts
    things: "3 new campaigns found" is one line for three events, and that is
    the right shape for a channel that must survive a pipeline run writing a
    dozen events. This is the opposite shape on purpose - one message per
    campaign, carrying its summary, its niche, its rate and its link - because
    the operator's loop is *find a campaign, judge it, cut it*, and the judging
    happens on the strength of those four facts. A count cannot be judged.

    Both exist and neither replaces the other. ``CAMPAIGN_PARSED`` is
    deliberately in :data:`NOT_ANNOUNCED` - "an intermediate step; the verdict
    is what matters" - and that stays true of the *digest*. This channel is
    subscribed to the same event for a different purpose and keeps its own
    cursor, so switching one off leaves the other exactly as it was.

    Every field is what the brief said, or an absence. Nothing here is inferred
    and nothing is defaulted to something plausible: a campaign whose rate
    nobody could read says so, because "0.00" and "we could not tell" are
    different facts and only one of them is a reason to skip a campaign.
    """

    campaign_id: uuid.UUID
    title: str
    #: What the source is called for a human - "Whop", not "site:whop". Falls
    #: back to the raw source string when an ingress records no display name.
    site_name: str
    #: ``None`` when the parser produced no summary, which happens exactly when
    #: it could not read the brief at all.
    summary: str | None = None
    niches: tuple[str, ...] = ()
    #: Amount per payout unit, as the brief stated it. ``None`` means the brief
    #: quantified nothing - the single most important thing this message can
    #: say, and the reason it is nullable rather than zero.
    rate: Decimal | None = None
    currency: str = "USD"
    #: Which reading the rate is under. ``CPM`` is the usual one and the only
    #: one it is honest to label "CPM" on the card.
    payout_model: str = "UNKNOWN"
    url: str | None = None
    #: True when the spec is too incomplete to act on automatically. Carried so
    #: the alert can say "this one needs you to read it" rather than presenting
    #: a half-parsed brief as a decided one.
    needs_review: bool = False
    #: **False when the brief has not been read yet**, which is the state every
    #: campaign a sweep finds is in. It is not a degraded version of a parsed
    #: alert: it is the earlier, cheaper message, and it exists because a
    #: campaign can be *chosen* long before anybody pays to parse it. The card
    #: says which of the two it is rather than letting an absent summary imply
    #: a parser that failed.
    parsed: bool = True
    #: **What the listing claimed, in the site's own words, label first.** The
    #: figures a board prints beside a campaign - rate, budget left, platforms -
    #: carried here so the operator can judge one on a phone before spending
    #: anything on it. Strings, never numbers, and read by nothing that decides:
    #: the same rule as ``listing.*`` on the row. See ``discovery/sites.py``.
    listing_facts: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class Batch:
    """Everything notable since the last message, ready to be one message."""

    announcements: tuple[Announcement, ...] = ()
    #: How many notable events were left unread because the batch was capped.
    #: Named rather than dropped: a catch-up after a week offline must not
    #: become four hundred messages, and must not silently lose the rest.
    overflow: int = 0
    counts: dict[EventType, int] = field(default_factory=dict)

    @property
    def is_empty(self) -> bool:
        return not self.announcements and not self.overflow

    def ordered(self) -> tuple[tuple[EventType, int], ...]:
        """Event types in the order a message should read them.

        Loud first, then by how many there are, then alphabetically so the
        output is stable for a test to assert on.
        """
        return tuple(
            sorted(
                self.counts.items(),
                key=lambda item: (item[0] not in LOUD, -item[1], item[0].value),
            )
        )


def label(event_type: EventType, count: int) -> str:
    """How one line of the message reads."""
    singular, plural = ANNOUNCED[event_type]
    return f"{count} {singular if count == 1 else plural}"


__all__ = [
    "ANNOUNCED",
    "LOUD",
    "NOT_ANNOUNCED",
    "Announcement",
    "Batch",
    "CampaignAlert",
    "label",
]
