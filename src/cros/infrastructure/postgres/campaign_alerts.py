"""Newly parsed campaigns, read forward once, with their terms attached.

The sibling of ``announcements.py`` and built the same way - a cursor over
``events``, one row in ``system_flags`` - and the differences are all downstream
of what each message is for.

``announcements`` counts: it fetches only the allowlisted event types, turns
them into "3 new campaigns found", and never looks at the entities behind them.
This one is subscribed to exactly one event, ``CAMPAIGN_PARSED``, and then goes
and *reads the campaign*: its title, its link, and the ``RulesSpec`` the parse
produced. That is what makes one message judgeable - the operator's loop is
find, judge, cut, and judging happens on the summary, the niche and the rate.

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
    """Campaigns parsed since the last alert went out."""

    def __init__(self, clock: Clock | None = None) -> None:
        self._clock = clock or SystemClock()

    def pending(self, session: Session, *, limit: int = MAX_PER_PASS) -> AlertBatch:
        """The next campaigns to alert about, oldest first."""
        statement = (
            select(Event)
            .where(Event.event_type == EventType.CAMPAIGN_PARSED.value)
            .order_by(Event.occurred_at.asc(), Event.id.asc())
        )

        cursor = self._cursor(session)
        if cursor is not None:
            moment, last_id = cursor
            statement = statement.where(
                or_(
                    Event.occurred_at > moment,
                    tuple_(Event.occurred_at, Event.id) > (moment, last_id),
                )
            )

        # One more than the cap tells us *whether* there is a remainder for
        # free. How big it is takes a count, and only when there is one - the
        # common pass reads nothing extra, and the pass that does is the one
        # whose number is about to be logged and read.
        rows = list(session.execute(statement.limit(limit + 1)).scalars())
        overflow = 0
        if len(rows) > limit:
            overflow = self._count_pending(session, statement) - limit
        rows = rows[:limit]
        if not rows:
            return AlertBatch()

        alerts: list[CampaignAlert] = []
        for row in rows:
            if row.entity_id is None:  # pragma: no cover - defensive
                continue
            alert = self._alert_for(session, row.entity_id)
            if alert is not None:
                alerts.append(alert)

        last = rows[-1]
        return AlertBatch(
            alerts=tuple(alerts),
            # The cursor advances past every event that was *read*, including
            # one whose campaign has since been deleted. Otherwise a single
            # unresolvable row would be re-read on every pass for ever, and the
            # alerts behind it would never be sent.
            last_event=(ensure_utc(last.occurred_at), last.id),
            overflow=overflow,
        )

    def _count_pending(self, session: Session, statement: Any) -> int:
        """How many events the cursor-filtered query matches, ordering dropped.

        ``ORDER BY`` on a count is work the database does for nobody, and the
        subquery is the plainest way to reuse the ``where`` this method already
        built rather than restating the cursor comparison and letting the two
        drift.
        """
        counted = statement.order_by(None).subquery()
        return int(session.execute(select(func.count()).select_from(counted)).scalar_one())

    def advance_past(self, session: Session, batch: AlertBatch) -> None:
        """Move the cursor to the end of ``batch``. Called only after delivery."""
        if batch.last_event is None:
            return
        moment, event_id = batch.last_event
        self._store(session, moment, event_id)

    def start_from_now(self, session: Session) -> None:
        """Skip everything already on file.

        Used the first time alerts are switched on. Without it, turning the
        feature on would send one message per campaign ever parsed - which for
        this deployment is thousands, arriving eight at a time, for hours.
        """
        row = session.execute(
            select(Event)
            .where(Event.event_type == EventType.CAMPAIGN_PARSED.value)
            .order_by(Event.occurred_at.desc(), Event.id.desc())
            .limit(1)
        ).scalar_one_or_none()
        if row is None:
            # No campaign has ever been parsed, so there is nothing to skip -
            # and nothing to remember either. ``has_cursor`` stays False and the
            # first real parse is alerted, which is the desired behaviour on a
            # fresh install.
            return
        self._store(session, ensure_utc(row.occurred_at), row.id)

    def has_cursor(self, session: Session) -> bool:
        return self._cursor(session) is not None

    # --- One campaign -------------------------------------------------------

    def _alert_for(self, session: Session, campaign_id: uuid.UUID) -> CampaignAlert | None:
        campaign = session.get(Campaign, campaign_id)
        if campaign is None:  # pragma: no cover - a purged campaign
            return None

        rules_row = campaign_rules_store.current(session, campaign_id)
        spec = campaign_rules_store.spec_of(rules_row) if rules_row is not None else None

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
            # No spec at all is the most incomplete a campaign can be, so it
            # needs review by definition rather than by the spec's own opinion.
            needs_review=spec.requires_human_review() if spec is not None else True,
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
            reason="the last parsed campaign alerted to the operator",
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
    "CURSOR_FLAG",
    "MAX_PER_PASS",
    "AlertBatch",
    "CampaignAlertStore",
    "campaign_alert_store",
]
