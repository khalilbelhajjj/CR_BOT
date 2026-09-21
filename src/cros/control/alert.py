"""One message per new campaign, the moment its brief has been read.

The third thing in CROS that talks to the operator unasked, and the three
divide by the question they answer:

``nudge.py``      what is *still true* - four clips waiting, a source down -
                  re-sent only when that changes.
``announce.py``   what *happened*, as counts - "3 new campaigns found".
this module       what one campaign *is* - its summary, its niche, its rate,
                  its link - one message each.

**Why a count was not enough.** The digest was doing its job: a sweep that
finds eleven campaigns must not buzz eleven times, so it says "11 new campaigns
found" and that is correct for a channel which also carries payouts, failures
and the kill switch. But the operator's loop is *find a campaign, judge it, cut
it*, and a count cannot be judged - it is a prompt to go and type ``/queue``,
on a phone, one campaign at a time. The four facts that decide a campaign fit
in a message, so they are sent in one.

**It is off unless somebody asked for it**, like the other two, and for the
strongest version of the reason: this is the noisiest channel in the system by
construction - one message per campaign - and the market has quiet weeks and
days when forty things appear.

**Once each, capped, and delivery-gated.** The cursor advances only after a
message is actually delivered, so a crash mid-send repeats rather than loses;
of the two, only a duplicate is recoverable by somebody who notices. The cap is
per pass rather than per day, so a burst arrives as two or three quick batches
instead of forty notifications at once.

**Nothing here decides anything about the campaign.** Every campaign alerted is
already at ``PARSED`` or beyond and still walks the same gates to the same human
decision. This is a notification, and if it were switched off tomorrow every
campaign would reach the operator by ``/queue`` exactly as before.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from typing import Any

from cros.control.render import campaign_alert_card
from cros.control.service import ControlPlane
from cros.core.clock import Clock, SystemClock
from cros.core.errors import CrosError, ProviderError
from cros.core.logging import get_logger
from cros.infrastructure.postgres.campaign_alerts import MAX_PER_PASS, campaign_alert_store
from cros.infrastructure.postgres.session import session_scope

logger = get_logger(__name__)


class CampaignAlerter:
    """Sends one rich card per campaign found or read, at most once each.

    Two moments, not one. A sweep brings in campaigns nobody has paid to read
    and, under the operator's standing rule, a parse is a human's dispatch - so
    a card goes out when a campaign is *found*, carrying what the board claimed
    about it, and again when somebody has had its brief read. The first asks
    whether it is worth reading; the second answers it.

    ``control_for`` is the same factory the poll loop uses to answer a command,
    so an alert is built exactly like a reply and reaches the same chat. Passed
    in rather than constructed here because what a control plane needs wired is
    the composition root's business.
    """

    def __init__(
        self,
        control_for: Callable[[int], ControlPlane],
        *,
        recipients: Iterable[int],
        interval: timedelta,
        per_pass: int = MAX_PER_PASS,
        clock: Clock | None = None,
    ) -> None:
        self._control_for = control_for
        self._recipients = tuple(sorted(set(recipients)))
        self._interval = interval
        self._per_pass = max(1, per_pass)
        self._clock = clock or SystemClock()
        self._last_checked: datetime | None = None

    def tick(self) -> dict[str, Any]:
        """Look, if it is time to look, and send one card per new campaign.

        The interval bounds how often the *database* is asked and therefore how
        soon a campaign can reach the phone; the cursor bounds *what* is sent.
        A short interval makes alerts prompt, not repetitive - nothing here can
        send the same campaign twice.
        """
        now = self._clock.now()
        if self._last_checked is not None and now - self._last_checked < self._interval:
            return {"checked": False, "sent": 0}
        self._last_checked = now

        if not self._recipients:
            return {"checked": True, "sent": 0, "reason": "no recipients"}

        with session_scope() as session:
            if not campaign_alert_store.has_cursor(session):
                # Every campaign on file was parsed before the operator asked
                # to be told, and replaying them would be one message each for
                # thousands of campaigns they already decided about.
                campaign_alert_store.start_from_now(session)
                logger.info("alert.cursor_initialised")
                return {"checked": True, "sent": 0, "reason": "first run"}
            batch = campaign_alert_store.pending(session, limit=self._per_pass)

        if batch.is_empty:
            # A batch can be non-empty in events and empty in alerts - every
            # campaign behind it was purged. The cursor still has to move past
            # them, or this pass repeats for ever and the campaigns behind them
            # never arrive.
            if batch.last_event is not None:
                with session_scope() as session:
                    campaign_alert_store.advance_past(session, batch)
            return {"checked": True, "sent": 0, "reason": "nothing new"}

        sent = 0
        delivered_all = True
        for alert in batch.alerts:
            text = campaign_alert_card(alert)
            reached = 0
            for user_id in self._recipients:
                try:
                    self._control_for(user_id).send(text)
                    reached += 1
                except (CrosError, ProviderError) as exc:
                    # One unreachable recipient must not cost the others their
                    # message, and a notification that fails to deliver changes
                    # nothing about the campaign.
                    logger.warning(
                        "alert.undeliverable",
                        user_id=user_id,
                        campaign_id=str(alert.campaign_id),
                        error=str(exc),
                    )
            if reached:
                sent += 1
            else:
                delivered_all = False

        if not delivered_all:
            # **The cursor stays put on any failure, and that is deliberate.**
            # It is a cursor, not a set: advancing past a batch where the third
            # card failed would skip it silently. Re-sending the two that
            # arrived is the cheaper error - the operator sees a campaign twice
            # and knows why, where the other way they never learn what they
            # did not see.
            logger.warning(
                "alert.batch_incomplete",
                alerts=len(batch.alerts),
                delivered=sent,
                consequence="cursor held; this batch is retried next pass",
            )
            return {"checked": True, "sent": sent, "reason": "partly undeliverable"}

        with session_scope() as session:
            campaign_alert_store.advance_past(session, batch)

        return {
            "checked": True,
            "sent": sent,
            "campaigns": [str(a.campaign_id) for a in batch.alerts],
            "overflow": batch.overflow,
        }


__all__ = ["CampaignAlerter"]
