"""Campaigns found and campaigns read, forward once, with their terms attached.

The sibling of ``announcements.py`` and built the same way - a cursor over
``events``, one row in ``system_flags`` - and the differences are all downstream
of what each message is for.

``announcements`` counts: it fetches only the allowlisted event types, turns
them into "3 new campaigns found", and never looks at the entities behind them.
This one is subscribed to two events, :data:`ALERTED`, and then goes and *reads
the campaign*: its title, its link, what the listing claimed about it, and the
``RulesSpec`` a parse produced if one has. That is what makes one message
judgeable - the operator's loop is find, judge, cut, and judging happens on the
summary, the niche and the rate.

**A pass is measured in cards, not in rows.** An event whose campaign has been
deleted produces no card, and this database holds eighty-eight of them in a
row - one sweep from 2026-09-19 whose campaigns were purged. Reading a fixed
eight *events* per pass meant eleven passes that buzzed nobody before the first
real card, with fifty-two live campaigns waiting behind them. So the scan runs
until it has a pass's worth of cards or runs out of events, bounded by
:data:`SCAN_CEILING` so one pass can never walk the whole log.

**Its own cursor, and that is not duplication.** Two channels reading the same
log for different purposes must be able to be behind by different amounts, and
switching one off must not advance the other. One shared cursor would mean
turning alerts on for a week silenced every digest for that week.

**A campaign that is on file twice is alerted once.** The cursor is over
*events*, and a re-parse of a changed brief writes a second ``CAMPAIGN_PARSED``
- which is right, because a changed rate is news. What is not news is the same
event read twice after a crash, and the ``(occurred_at, id)`` pair is what stops
that, exactly as in the announcement store.

**The spec is read at its current version, not at the event's.** The event says
a parse happened; the terms come from ``campaign_rules`` as they stand when the
message is built. Those are the same thing except in one case - a re-parse
between the event and the drain - and in that case the newer spec is the honest
one to put on a phone.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from sqlalchemy import func, or_, select, tuple_
from sqlalchemy.orm import Session

from cros.campaign.discovery.site_source import listing_facts_of
from cros.core.clock import Clock, SystemClock, ensure_utc
from cros.core.domain.events import EventType
from cros.core.notify import CampaignAlert
from cros.infrastructure.postgres.campaign_rules import campaign_rules_store
from cros.infrastructure.postgres.flags import flag_store
from cros.infrastructure.postgres.models import Campaign, Event

#: Key in ``system_flags``. Its own row - see the module docstring.
CURSOR_FLAG: Final[str] = "campaign_alert_cursor"

#: The most alerts one pass will send. A phone that buzzes thirty times because
#: a sweep found thirty campaigns is a phone whose owner stops looking, and the
#: remainder is not lost: it is the next pass's batch, minutes later.
MAX_PER_PASS: Final[int] = 8

#: How much of a parser summary travels to the phone. Long enough to judge a
#: campaign on, short enough that eight of them are not a wall.
MAX_SUMMARY: Final[int] = 400

#: The most *events* one pass will read looking for those alerts. It bounds the
#: work a single tick can do when the log ahead is full of events that produce
#: no card - a purged sweep, an ingress that was rolled back - so a pass stays
#: a pass rather than becoming a walk of the whole table. Reached rather than
#: exhausted, the batch is empty, the cursor still moves, and the next tick
#: picks up where this one stopped: progress is made either way.
SCAN_CEILING: Final[int] = 500

#: How many events a scanning round trip fetches, as a multiple of the cards
#: wanted. Four is enough that the ordinary pass - where nearly every event has
#: a campaign behind it - finishes in one query, and small enough that a pass
#: through dead history is not one query per event.
_SCAN_CHUNK: Final[int] = 4

#: **The two moments a campaign is worth a message, not one.**
#:
#: ``CAMPAIGN_PARSED`` was the only one for as long as every campaign arrived
#: by mail and was parsed on the way in. A sweep breaks that: it brings in
#: twenty-five campaigns nobody has paid to read, and under the operator's
#: standing rule a parse is a human's dispatch, so those twenty-five would sit
#: in the database being *nothing to anybody* until somebody opened a terminal
#: and ran ``cros.cli.sites --show``. That is the one thing this deployment is
#: not allowed to require. So discovery alerts too, carrying what the listing
#: claimed, and the parse alerts again with what the brief actually said.
#:
#: Two cards for one campaign is the intended shape, not a duplicate: the
#: first asks "is this worth paying to read", the second answers it. They are
#: minutes to days apart and the second only exists because the operator asked
#: for it.
ALERTED: Final[tuple[EventType, ...]] = (
    EventType.CAMPAIGN_DISCOVERED,
    EventType.CAMPAIGN_PARSED,
)


@dataclass(frozen=True, slots=True)
class AlertBatch:
    """What to send now, and where the cursor should move to afterwards."""

    alerts: tuple[CampaignAlert, ...] = ()
    #: The event this batch ends at. The cursor moves here *after* delivery.
    last_event: tuple[datetime, uuid.UUID] | None = None
    #: How many more are waiting behind the cap - the real remainder, counted,
    #: not "at least one". A number that is always 1 would be worse than no
    #: number at all: it reads as "one more campaign" when thirty are queued.
    overflow: int = 0

    @property
    def is_empty(self) -> bool:
        return not self.alerts


class CampaignAlertStore:
    """Campaigns found or read since the last alert went out."""

    def __init__(self, clock: Clock | None = None) -> None:
        self._clock = clock or SystemClock()

    def pending(self, session: Session, *, limit: int = MAX_PER_PASS) -> AlertBatch:
        """The next campaigns to alert about, oldest first.

        Reads forward in chunks until it has ``limit`` cards, runs out of
        events, or hits :data:`SCAN_CEILING`. The cursor in the returned batch
        is the last event *read*, not the last one that produced a card, so the
        events that produced nothing are passed for good rather than re-read on
        every tick for ever.
        """
        # One campaign discovered *and* parsed before either was sent is one
        # card, not two. The two-card shape is about two moments a person lives
        # through - find it, then read it - and both events arriving inside one
        # pass means the operator never saw the first. The parsed card wins: it
        # carries the brief's own terms, which the listing's claims were only
        # ever standing in for.
        by_campaign: dict[uuid.UUID, CampaignAlert] = {}
        after = self._cursor(session)
        last: tuple[datetime, uuid.UUID] | None = None
        scanned = 0
        exhausted = False

        chunk = max(1, limit) * _SCAN_CHUNK
        while len(by_campaign) < limit and scanned < SCAN_CEILING:
            rows = list(session.execute(self._events_after(after).limit(chunk)).scalars())
            if not rows:
                exhausted = True
                break
            scanned += len(rows)
            for row in rows:
                if row.entity_id is None:  # pragma: no cover - defensive
                    continue
                already = by_campaign.get(row.entity_id)
                if already is not None and row.event_type != EventType.CAMPAIGN_PARSED.value:
                    continue
                # A campaign already carded does not spend a slot a second
                # time, so the cap counts campaigns rather than cards built.
                if already is None and len(by_campaign) >= limit:
                    break
                alert = self._alert_for(session, row.entity_id, event_type=row.event_type)
                if alert is not None:
                    by_campaign[row.entity_id] = alert
                last = (ensure_utc(row.occurred_at), row.id)
                after = last

        if last is None:
            return AlertBatch()

        return AlertBatch(
            # Insertion order is event order, so the campaign found first is
            # first on the phone even where a later event replaced its card.
            alerts=tuple(by_campaign.values()),
            # The cursor advances past every event that was *read*, including
            # one whose campaign has since been deleted. Otherwise a single
            # unresolvable row would be re-read on every pass for ever, and the
            # alerts behind it would never be sent.
            last_event=last,
            overflow=0 if exhausted else self._campaigns_waiting(session, last),
        )

    def _events_after(self, cursor: tuple[datetime, uuid.UUID] | None) -> Any:
        """The alerted events past ``cursor``, oldest first."""
        statement = (
            select(Event)
            .where(Event.event_type.in_([event.value for event in ALERTED]))
            .order_by(Event.occurred_at.asc(), Event.id.asc())
        )
        if cursor is None:
            return statement
        moment, last_id = cursor
        return statement.where(
            or_(
                Event.occurred_at > moment,
                tuple_(Event.occurred_at, Event.id) > (moment, last_id),
            )
        )

    def _campaigns_waiting(self, session: Session, after: tuple[datetime, uuid.UUID]) -> int:
        """How many more campaigns are behind the cap - campaigns, not events.

        Three events about one campaign are one more message, and an event
        whose campaign was purged is none at all. Counted rather than estimated
        because this number is read by a human deciding whether to wait: told
        "80 more waiting" when every one of the eighty is a deleted row, they
        would wait for messages that are never coming.
        """
        counted = self._events_after(after).order_by(None).subquery()
        return int(
            session.execute(
                select(func.count(func.distinct(counted.c.entity_id))).where(
                    counted.c.entity_id.in_(select(Campaign.id))
                )
            ).scalar_one()
        )

    def advance_past(self, session: Session, batch: AlertBatch) -> None:
        """Move the cursor to the end of ``batch``. Called only after delivery."""
        if batch.last_event is None:
            return
        moment, event_id = batch.last_event
        self._store(session, moment, event_id)

    def start_from_now(self, session: Session) -> None:
        """Skip everything already on file.

        Used the first time alerts are switched on. Without it, turning the
        feature on would send one message per campaign ever found - which for
        this deployment is thousands, arriving eight at a time, for hours.
        """
        row = session.execute(
            select(Event)
            .where(Event.event_type.in_([event.value for event in ALERTED]))
            .order_by(Event.occurred_at.desc(), Event.id.desc())
            .limit(1)
        ).scalar_one_or_none()
        if row is None:
            # No campaign has ever been found, so there is nothing to skip -
            # and nothing to remember either. ``has_cursor`` stays False and the
            # first real parse is alerted, which is the desired behaviour on a
            # fresh install.
            return
        self._store(session, ensure_utc(row.occurred_at), row.id)

    def has_cursor(self, session: Session) -> bool:
        return self._cursor(session) is not None

    # --- One campaign -------------------------------------------------------

    def _alert_for(
        self, session: Session, campaign_id: uuid.UUID, *, event_type: str
    ) -> CampaignAlert | None:
        """One campaign as the card that answers ``event_type`` should say it.

        **The event, not the spec, decides which card this is.** A campaign
        with no ``RulesSpec`` is two entirely different situations: nobody has
        read the brief yet, which is every campaign a sweep finds and is not a
        fault; or somebody read it and could not make sense of it, which is the
        loudest thing this channel ever says. Only the event distinguishes
        them, and reading "no spec" as either one silently mislabels the other.
        """
        campaign = session.get(Campaign, campaign_id)
        if campaign is None:  # pragma: no cover - a purged campaign
            return None

        rules_row = campaign_rules_store.current(session, campaign_id)
        spec = campaign_rules_store.spec_of(rules_row) if rules_row is not None else None

        parsed = event_type == EventType.CAMPAIGN_PARSED.value
        summary = (spec.summary or "").strip() if spec is not None else ""
        return CampaignAlert(
            campaign_id=campaign_id,
            title=campaign.title,
            site_name=_site_name_of(campaign),
            summary=summary[:MAX_SUMMARY] or None,
            niches=tuple(spec.audience.niches) if spec is not None else (),
            rate=spec.payout.rate if spec is not None else None,
            currency=spec.payout.currency if spec is not None else "USD",
            payout_model=str(spec.payout.model_type) if spec is not None else "UNKNOWN",
            url=campaign.url,
            # A parse that produced no spec at all is the most incomplete a
            # campaign can be, so it needs review by definition rather than by
            # the spec's own opinion. A campaign nobody has parsed needs no
            # review: there is nothing yet to review, and saying otherwise
            # would put "the brief was not understood" on twenty-five campaigns
            # nobody has spent a cent on.
            needs_review=spec.requires_human_review() if spec is not None else parsed,
            parsed=parsed,
            # The order the board printed them in, kept: a listing leads with
            # the rate because that is what a person looks for. See
            # ``site_source.listing_facts_of``.
            listing_facts=listing_facts_of(campaign.extra),
        )

    # --- The flag -----------------------------------------------------------

    def _cursor(self, session: Session) -> tuple[datetime, uuid.UUID] | None:
        stored: dict[str, Any] = flag_store.get(session, CURSOR_FLAG) or {}
        raw_at, raw_id = stored.get("occurred_at"), stored.get("event_id")
        if not isinstance(raw_at, str) or not isinstance(raw_id, str):
            return None
        try:
            return ensure_utc(datetime.fromisoformat(raw_at)), uuid.UUID(raw_id)
        except ValueError:  # pragma: no cover - a hand-edited flag
            return None

    def _store(self, session: Session, moment: datetime, event_id: uuid.UUID) -> None:
        flag_store.set(
            session,
            CURSOR_FLAG,
            {"occurred_at": moment.isoformat(), "event_id": str(event_id)},
            reason="the last campaign alerted to the operator",
            actor="campaign_alerter",
        )


def _site_name_of(campaign: Campaign) -> str:
    """What to call the place this campaign came from, for a human.

    The ingress records a display name on the row when it has one - the site
    scraper does. Everything else falls back to the source string, which is
    ``listing:whop.com`` or ``email`` and is still the true answer to "where did
    this come from", just less pretty. Never guessed and never blank: a campaign
    whose origin the operator cannot see is one they cannot sanity-check.
    """
    extra = campaign.extra or {}
    recorded = str(extra.get("site_name") or "").strip()
    if recorded:
        return recorded
    source = campaign.source or "unknown"
    # ``site:whop`` and ``listing:whop.com`` both read better as their tail.
    return source.split(":", 1)[1] if ":" in source else source


campaign_alert_store = CampaignAlertStore()

__all__ = [
    "ALERTED",
    "CURSOR_FLAG",
    "MAX_PER_PASS",
    "AlertBatch",
    "CampaignAlertStore",
    "campaign_alert_store",
]
