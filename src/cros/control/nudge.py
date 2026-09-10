"""Telling the operator that something needs them, without becoming noise.

Every automatic path in CROS ends at a human gate, and until this nothing said
so: eighteen finished clips sat for a day and a half while the phone stayed
silent. "Every decision from a phone" was true of every decision *the operator
thought to ask about*, which is not the same property.

**Three rules, and the second is the one that keeps this useful.**

* **It is off unless somebody asked for it.** Same as the sweeper and the
  metrics collector: nothing in CROS wakes up and talks to the world by
  default, and this one talks to a person, which is the least reversible kind
  of talking there is.
* **It repeats itself never.** The digest carries a fingerprint of what it
  says; the last one sent is on file, and an identical one is dropped. A
  reminder that arrives every morning saying the same eighteen clips is a
  reminder that gets muted, and a muted channel is worse than no channel
  because the operator believes they would have been told.
* **It goes to the people who may command it, and to nobody else.** The
  recipients are ``telegram_allowed_user_ids`` - the same allowlist the
  commands are checked against - because a second list of destinations is a
  list that drifts from the first, and the drift shows up as CROS telling
  somebody something it would not answer them about.

The fingerprint includes whole days waited (see :mod:`cros.core.attention`), so
an untouched backlog still changes once a day. That is what stops "never
repeat" turning into "said once, then silence".

**It carries faults as well as gates, since 2026-09-07.** Seven states could end
a piece of work and appear nowhere - a clip that failed QC, a post the platform
refused, a payout that never arrived - so an operator told "nothing is waiting
for you" could be looking at a system that had quietly stopped working. The
digest now sends :class:`~cros.core.attention.Attention`, which is both halves
under one fingerprint: what the message would say changes when either half
does, and two fingerprints compared apart would send two messages about one
screen.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from typing import Any, Final

from cros.control.render import attention_card
from cros.control.service import ControlPlane
from cros.core.clock import Clock, SystemClock
from cros.core.errors import CrosError, ProviderError
from cros.core.logging import get_logger
from cros.infrastructure.postgres.flags import flag_store
from cros.infrastructure.postgres.session import session_scope

logger = get_logger(__name__)

#: Key in ``system_flags``. One row, holding the last digest actually sent.
DIGEST_FLAG: Final[str] = "attention_digest"


class Nudge:
    """Sends the waiting digest, at most as often as it changes.

    ``control_for`` is the same factory the poll loop uses to answer a command,
    so a nudge is built exactly like a reply and reaches the same chat. It is
    passed in rather than constructed here because what a control plane needs
    wired is the composition root's business, and a second copy of that wiring
    is the defect this codebase has now found seven times.
    """

    def __init__(
        self,
        control_for: Callable[[int], ControlPlane],
        *,
        recipients: Iterable[int],
        interval: timedelta,
        clock: Clock | None = None,
        faults_only: bool = True,
    ) -> None:
        self._control_for = control_for
        self._recipients = tuple(sorted(set(recipients)))
        self._interval = interval
        self._clock = clock or SystemClock()
        self._last_checked: datetime | None = None
        #: Whether the digest carries the queues. Default off, and that is the
        #: operator's decision rather than a guess: they hand CROS its
        #: campaigns, so a queue is a backlog they already know about. See
        #: :meth:`Attention.faults_only`. ``/queue`` still answers in full -
        #: what changed is what CROS *interrupts them* about.
        self._faults_only = faults_only

    def tick(self) -> dict[str, Any]:
        """Look, if it is time to look, and send only if the answer is new.

        Two separate throttles and they answer different questions. The
        interval bounds how often the *database* is asked; the fingerprint
        bounds how often the *operator* is. Collapsing them into one would
        either query on every poll or leave a real change unsaid for an hour.
        """
        now = self._clock.now()
        if self._last_checked is not None and now - self._last_checked < self._interval:
            return {"checked": False, "sent": 0}
        self._last_checked = now

        if not self._recipients:
            # Not an error and not worth a warning per tick: a deployment with
            # no allowlist has no control plane either, and the poll loop has
            # already refused to start.
            return {"checked": True, "sent": 0, "reason": "no recipients"}

        attention = self._control_for(self._recipients[0]).attention()
        if self._faults_only:
            attention = attention.faults_only()
        fingerprint = attention.fingerprint(now)
        if fingerprint == self._last_sent():
            logger.debug("nudge.unchanged", total=attention.total)
            return {"checked": True, "sent": 0, "reason": "unchanged"}

        if attention.is_quiet and self._faults_only:
            # In faults-only mode a quiet digest has nothing in it at all:
            # "nothing has failed" every time a fault clears is the noise this
            # mode exists to remove. Remembered, so the next real fault is new.
            self._remember(fingerprint, sent=False)
            return {"checked": True, "sent": 0, "reason": "nothing is broken"}

        if attention.is_quiet and self._last_sent() is None:
            # The first thing CROS ever says to somebody should not be that it
            # has nothing to say. A quiet digest is worth sending *after* a
            # busy one - it is the all-clear - and worth nothing before.
            self._remember(fingerprint, sent=False)
            return {"checked": True, "sent": 0, "reason": "quiet from the start"}

        text = attention_card(attention, now, queues=not self._faults_only)
        sent = 0
        for user_id in self._recipients:
            try:
                self._control_for(user_id).send(text)
                sent += 1
            except (CrosError, ProviderError) as exc:
                # A bot cannot open a conversation somebody has never started,
                # and one unreachable recipient must not cost the others their
                # digest. Logged rather than raised: this is a notification,
                # and failing to deliver one changes nothing about the work.
                logger.warning("nudge.undeliverable", user_id=user_id, error=str(exc))

        if sent:
            self._remember(fingerprint, sent=True)
        return {
            "checked": True,
            "sent": sent,
            "total": attention.total,
            "waiting": attention.waiting.total,
            "broken": attention.broken.total,
        }

    # --- What has already been said ----------------------------------------

    def _last_sent(self) -> str | None:
        with session_scope() as session:
            stored = flag_store.get(session, DIGEST_FLAG)
        if not stored:
            return None
        value = stored.get("fingerprint")
        return str(value) if value else None

    def _remember(self, fingerprint: str, *, sent: bool) -> None:
        with session_scope() as session:
            flag_store.set(
                session,
                DIGEST_FLAG,
                {"fingerprint": fingerprint, "sent": sent},
                reason="the last attention digest computed for this deployment",
                actor="nudge",
            )


__all__ = ["DIGEST_FLAG", "Nudge"]
