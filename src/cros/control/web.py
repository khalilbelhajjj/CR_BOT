"""The browser in front of the control plane, and now the only thing there.

Telegram was the first transport and the CLI the second, and the rule all three
obeyed is the one this module exists to keep: **a transport decides nothing.**
That rule is what let the phone be deleted on 2026-09-29 without the pipeline
noticing: every gate, token, audit row and refusal underneath is the code the
phone ran, unchanged, because none of it was ever the phone's. It renders
what :class:`~cros.control.service.ControlPlane` hands it and hands back which
button a human pressed. Every gate, every token, every audit row and every
refusal is the same code the phone runs - which is why a board that shows
fifty-seven campaigns took a notifier and a factory rather than a second
implementation of the pipeline.

**Why a browser at all, when the phone worked.** The phone works for *a*
campaign; it does not work for a market. One message per campaign is the right
shape for news and the wrong shape for a catalogue - fifty-seven of them is a
scroll nobody can compare across, and the operator asked for a board because
that is the artefact the job actually needs: every campaign at once, sorted,
with the rate visible without opening anything.

**The notifier collects instead of sending.** A page is not a chat: the reply
to a press is the HTTP response, and there is nowhere for an unsolicited
message to go. So :class:`WebNotifier` records what the control plane said and
the route returns it. That keeps two things honest - the control plane still
believes it is talking to somebody, so its ordering rules (mint, commit, then
talk) are unchanged, and a question it asks still gets a real
``(chat_id, message_id)`` to be answered against.

**Its message ids are real, not decorative.** A prompt is routed back by the
pair the question was delivered under, so the ids this notifier mints are
handed to the page and come back with the answer. They are per-process and
monotonic, which is all the router needs: the row it matches against holds the
expected state, and a stale pair matches nothing.
"""

from __future__ import annotations

import itertools
import threading
from dataclasses import dataclass, field
from datetime import timedelta

from cros.control.dispatch import (
    CeleryDispatcher,
    Dispatcher,
    TaskBriefIntake,
    TaskClipDecider,
    TaskEthicalReleaser,
    TaskMediaIntake,
    TaskPostRecorder,
    TaskProductionStarter,
    TaskScreenshotIntake,
)
from cros.control.service import ControlPlane
from cros.core.config import Settings, get_settings
from cros.core.logging import get_logger
from cros.core.ports.notification import DeliveredMessage, OutboundMessage
from cros.core.ports.storage import StorageProvider

logger = get_logger(__name__)

#: The chat every web message is delivered to. Not a real chat id and never
#: sent anywhere: it exists so a prompt routed by ``(chat_id, message_id)`` can
#: tell one transport's question from another's. Negative because the chat ids
#: the phone used were positive, so a prompt row minted before 2026-09-29
#: cannot be matched against a browser's even by accident.
WEB_CHAT_ID: int = -777


@dataclass
class WebNotifier:
    """A notification provider that keeps what it was given.

    Every ``send`` returns a delivered pair with a fresh message id, so the
    control plane's prompt rows point at something the page can answer
    against. ``edit`` replaces a recorded message in place, which is what
    stripping a spent keyboard does - and here it means the page is told the
    buttons are gone rather than being left drawing them.
    """

    #: Messages in the order they were produced, newest last.
    sent: list[tuple[DeliveredMessage, OutboundMessage]] = field(default_factory=list)

    #: **A browser fetches its own media.** The phone could not - the object
    #: store is on loopback and its servers were not - so a clip card had to
    #: upload the bytes. The operator's browser is on this machine, so a
    #: presigned link resolves for it, and shipping a 20 MB video through the
    #: control plane to hand it back over HTTP would be paying twice to arrive
    #: at the same frame.
    fetches_media_urls: bool = True

    _ids: itertools.count[int] = field(default_factory=lambda: itertools.count(1), repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def send(self, message: OutboundMessage) -> DeliveredMessage:
        with self._lock:
            delivered = DeliveredMessage(chat_id=WEB_CHAT_ID, message_id=next(self._ids))
            self.sent.append((delivered, message))
        return delivered

    def edit(self, delivered: DeliveredMessage, message: OutboundMessage) -> DeliveredMessage:
        with self._lock:
            for index, (existing, _) in enumerate(self.sent):
                if existing == delivered:
                    self.sent[index] = (delivered, message)
                    break
            else:
                # An edit of a message this process never sent - the ordinary
                # case for a board pressing a button whose card was drawn by
                # an earlier request. Recorded rather than dropped so the page
                # can still show what the control plane said about it.
                self.sent.append((delivered, message))
        return delivered

    @property
    def last(self) -> OutboundMessage | None:
        return self.sent[-1][1] if self.sent else None

    def texts(self) -> tuple[str, ...]:
        return tuple(message.text for _, message in self.sent if message.text)


def board_user_id(settings: Settings | None = None) -> int | None:
    """Who the board acts as, or ``None`` when nobody is configured.

    The board has no login of its own and deliberately does not grow one. The
    fence is the bind address - this service listens on loopback and on the
    tailnet - and ``control_operator_ids`` is not a password but a name: it is
    who an audit row gets stamped with. Empty authorises nobody and the routes
    that change something refuse, which is the same fail-closed rule the list
    enforced back when it also guarded a phone.

    Where several ids are listed the lowest is used, which is arbitrary and
    only matters for what an audit row is stamped with. It is recorded in that
    row either way, so "who approved this" always has an answer; what it cannot
    do is distinguish two people sharing one browser on one laptop, and this
    deployment has one operator.
    """
    settings = settings or get_settings()
    allowed = sorted(settings.control_operator_ids)
    return allowed[0] if allowed else None


def board_control(
    *,
    settings: Settings | None = None,
    notifier: WebNotifier | None = None,
    dispatcher: Dispatcher | None = None,
    storage: StorageProvider | None = None,
) -> tuple[ControlPlane, WebNotifier]:
    """A control plane wired for one browser request.

    Cheap to build - it holds no connections of its own - so one per request is
    the right lifetime, and it means the messages a request produced belong to
    that request rather than to a notifier shared across them.

    The dispatcher is Celery's by default, not the inline one. A press that
    advances a campaign kicks off a parse that takes minutes on this machine,
    and an HTTP request is not the place to wait for it: the board records the
    decision and the worker carries it out, exactly as the phone does.
    """
    settings = settings or get_settings()
    notifier = notifier or WebNotifier()

    if storage is None:
        try:
            from cros.infrastructure.storage.s3_storage import S3Storage

            storage = S3Storage(settings)
        except Exception as exc:  # pragma: no cover - a misconfigured bucket
            # Same posture as the Telegram composition root: a clip card
            # without its video still carries the decision, and it says on its
            # face that there is no video rather than implying one is above it.
            logger.warning("board.no_object_store", error=str(exc))
            storage = None

    control = ControlPlane(
        notifier,
        allowed_user_ids=settings.control_operator_ids,
        action_ttl=timedelta(seconds=settings.control_action_ttl_seconds),
        dispatcher=dispatcher or CeleryDispatcher(),
        clip_decider=TaskClipDecider(),
        post_recorder=TaskPostRecorder(),
        ethical_releaser=TaskEthicalReleaser(),
        brief_intake=TaskBriefIntake(),
        media_intake=TaskMediaIntake(),
        screenshot_intake=TaskScreenshotIntake(),
        storage=storage,
        production=TaskProductionStarter(),
    )
    return control, notifier


__all__ = ["WEB_CHAT_ID", "WebNotifier", "board_control", "board_user_id"]
