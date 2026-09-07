"""Telling the operator what just happened, once each.

The sibling of :class:`~cros.control.nudge.Nudge`, and the difference is what
each answers. The nudge says *what is true now* - four clips waiting, a source
down - and re-sends only when that changes, so an untouched backlog escalates
daily rather than repeating hourly. This says *what happened since the last
message*, from the audit log, and never says any of it twice.

Both are needed and neither replaces the other. A payout that arrived and was
reconciled leaves no waiting state behind: the digest would never mention it,
and "we got paid" is the single most interesting thing this system can report.
Conversely a clip that has been waiting nine days generates no new events at
all, and an announcer alone would have said so once, on day one, and then gone
quiet.

**Three rules, and the third is the one that keeps it usable.**

* **Off unless somebody asked for it**, like everything else that talks to a
  person by itself.
* **Once each.** The cursor advances only after a message is delivered, so a
  crash mid-send repeats rather than loses - of the two, only a duplicate is
  recoverable by somebody who notices.
* **Batched and capped.** Ten clips finishing is one line saying ten clips
  finished, not ten messages. A catch-up after a week offline is capped and
  says how many it did not list, rather than becoming four hundred
  notifications that teach their reader to swipe them away.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from typing import Any

from cros.control.render import announcement_card
from cros.control.service import ControlPlane
from cros.core.clock import Clock, SystemClock
from cros.core.errors import CrosError, ProviderError
from cros.core.logging import get_logger
from cros.infrastructure.postgres.announcements import announcement_store
from cros.infrastructure.postgres.session import session_scope

logger = get_logger(__name__)


class Announcer:
    """Drains new notable events into one message, at most once per interval."""

    def __init__(
        self,
        control_for: Callable[[int], ControlPlane],
        *,
        recipients: Iterable[int],
        interval: timedelta,
        clock: Clock | None = None,
    ) -> None:
        self._control_for = control_for
        self._recipients = tuple(sorted(set(recipients)))
        self._interval = interval
        self._clock = clock or SystemClock()
        self._last_checked: datetime | None = None

    def tick(self) -> dict[str, Any]:
        """Look, if it is time to look, and send if anything happened.

        The interval bounds how often the *database* is asked and therefore how
        often a phone can buzz; the cursor bounds what is *in* the message. A
        short interval makes announcements prompt, not repetitive.
        """
        now = self._clock.now()
        if self._last_checked is not None and now - self._last_checked < self._interval:
            return {"checked": False, "sent": 0}
        self._last_checked = now

        if not self._recipients:
            return {"checked": True, "sent": 0, "reason": "no recipients"}

        with session_scope() as session:
            first_run = not announcement_store.has_cursor(session)
            if first_run:
                # Everything on file predates the operator asking to be told,
                # and replaying months of it would be a lot of noise about
                # things they already lived through.
                announcement_store.start_from_now(session)
                logger.info("announce.cursor_initialised")
                return {"checked": True, "sent": 0, "reason": "first run"}
            batch = announcement_store.pending(session)

        if batch.is_empty:
            return {"checked": True, "sent": 0, "reason": "nothing happened"}

        text = announcement_card(batch, now)
        sent = 0
        for user_id in self._recipients:
            try:
                self._control_for(user_id).send(text)
                sent += 1
            except (CrosError, ProviderError) as exc:
                # One unreachable recipient must not cost the others their
                # message, and a notification that fails to deliver changes
                # nothing about the work.
                logger.warning("announce.undeliverable", user_id=user_id, error=str(exc))

        if not sent:
            # The cursor stays put. These events are announced next pass rather
            # than being skipped for having been read during an outage.
            logger.warning("announce.nothing_delivered", events=len(batch.announcements))
            return {"checked": True, "sent": 0, "reason": "undeliverable"}

        with session_scope() as session:
            announcement_store.advance_past(session, batch)

        return {
            "checked": True,
            "sent": sent,
            "events": len(batch.announcements),
            "overflow": batch.overflow,
        }


__all__ = ["Announcer"]
