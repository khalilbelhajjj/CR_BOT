"""The long-poll loop and what it does with what it finds (SPEC 4, SPEC 49).

Long polling rather than a webhook, for two reasons that both come down to this
being one person's system: a webhook needs a public HTTPS endpoint and a
certificate, and every one of those is another thing that can be pointed at
CROS by somebody who is not the operator. ``getUpdates`` reaches out; nothing
reaches in.

**Authorisation is checked twice and refused in silence.** Once here, on the
sender of every update, and again inside :class:`~cros.control.ControlPlane`,
which is what actually enforces it. An unlisted user gets no reply at all - not
an error, not a "not authorised", nothing. A bot that answers strangers tells
them it exists and confirms which ids are wrong; one that says nothing is
indistinguishable from one that is not there. The attempt is still audited, so
silence to the stranger is not silence to the operator.

The one exception is a pressed button, which gets a terse refusal. Telegram
spins that button until something answers it, and leaving an operator's own UI
hung is a worse trade than the little the answer discloses to anyone who was
already in the chat.

**A command is not a token.** Buttons are one-shot and replay-proof by
construction; ``/kill`` is not. That is what the durable offset in
:mod:`cros.infrastructure.telegram.offsets` is for, and why it is written
*after* an update is handled rather than before.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Final, Protocol

from cros.control import ControlPlane
from cros.control.announce import Announcer
from cros.control.nudge import Nudge
from cros.control.render import (
    accounts_card,
    attention_card,
    broken_card,
    clip_queue_summary,
    credits_card,
    linked_line,
    live_queue_summary,
    publish_queue_summary,
    queue_summary,
    refusal_line,
    sources_card,
    status_card,
    sweep_card,
    waiting_card,
)
from cros.core.errors import CrosError, ProviderError, ProviderUnavailableError, UnauthorisedError
from cros.core.logging import get_logger
from cros.infrastructure.telegram.client import BotApi
from cros.infrastructure.telegram.provider import TelegramNotificationProvider

logger = get_logger(__name__)

#: How long Telegram holds the connection open with nothing to say. Long, so
#: an idle control plane is one open socket rather than a poll every second.
DEFAULT_POLL_TIMEOUT: Final[int] = 25

#: Only these two. Everything else Telegram can send - edits, joins, polls,
#: reactions - is ignored rather than parsed, because every parsed field is a
#: field an attacker in a shared chat gets to choose.
_WANTED_UPDATES: Final[list[str]] = ["message", "callback_query"]

#: Telegram's ceiling on what a *bot* may download, which is lower than what a
#: person may send - so an operator can watch a video in the chat that this
#: cannot fetch. The refusal names the number rather than saying "failed".
MAX_UPLOAD_BYTES: Final[int] = 20 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class _Video:
    """The parts of a Telegram media message this needs."""

    file_id: str
    size: int
    media_type: str


def _video_of(message: dict[str, Any]) -> _Video | None:
    """The video on a message, however Telegram chose to send it.

    Three shapes, and they are not interchangeable to the sender: ``video`` is
    a normal upload, ``video_note`` is the round camera bubble, and
    ``document`` is what Telegram uses when the operator ticks "send as file" -
    which is exactly what somebody does to avoid re-compression, so refusing it
    would refuse the highest-quality path.

    A document that is not a video is ignored. CROS cuts video; a PDF sent to
    the chat is not a silent failure worth an error message.
    """
    video = message.get("video") or message.get("video_note")
    if isinstance(video, dict) and video.get("file_id"):
        return _Video(
            file_id=str(video["file_id"]),
            size=int(video.get("file_size") or 0),
            media_type=str(video.get("mime_type") or "video/mp4"),
        )

    document = message.get("document")
    if isinstance(document, dict) and document.get("file_id"):
        mime = str(document.get("mime_type") or "")
        if mime.startswith("video/"):
            return _Video(
                file_id=str(document["file_id"]),
                size=int(document.get("file_size") or 0),
                media_type=mime,
            )
    return None


def _drive_outcome(outcomes: list[dict[str, Any]]) -> str:
    """One line per file, then what is left to do.

    A total would hide the case that matters on a folder: some files stored and
    some did not, and the operator needs to know which.
    """
    if not outcomes:
        return "Nothing to take from that link."

    lines: list[str] = []
    pending: list[str] = []
    for outcome in outcomes:
        name = outcome.get("name")
        asset_id = outcome.get("asset_id")
        if not asset_id:
            lines.append(f"skipped  {name}: {outcome.get('error')}")
            continue
        megabytes = int(outcome.get("bytes") or 0) / (1024 * 1024)
        state = str(outcome.get("state") or "STORED")
        lines.append(f"stored   {name}  {megabytes:.1f} MB  [{state}]")
        if state != "INDEXED":
            pending.append(str(asset_id))

    if pending:
        lines.append("")
        lines.append("Not indexed yet - transcription runs on your machine, not in Docker:")
        lines.extend(f"  python -m cros.cli.assets --advance {a}" for a in pending)
    return "\n".join(lines)


def _asset_outcome(result: dict[str, Any], *, size: int) -> str:
    """What to tell the operator once the upload has landed.

    The interesting case is the one that is *not* a failure: on the container
    stack the walk stops at STORED, because transcription runs on
    faster-whisper against the operator's own GPU and the image deliberately
    does not ship it. The video is safe, and what is left is one command on the
    machine that has the card. Saying "error" there would be wrong twice.
    """
    asset_id = result.get("asset_id")
    state = str(result.get("state") or result.get("asset_state") or "STORED")
    megabytes = size / (1024 * 1024)
    lines = [f"Stored {megabytes:.1f} MB.", f"Asset {asset_id}", f"State: {state}"]

    if state == "INDEXED":
        lines.append("")
        lines.append("Indexed and ready to cut. Cut a clip from its best moment:")
        lines.append("  python -m cros.cli.clips --from-moment <id> --template vertical-captions")
    elif result.get("error"):
        lines.append("")
        lines.append("It did not get further, and this is the usual reason:")
        lines.append("transcription runs on your machine's GPU, not in Docker.")
        lines.append("Finish it there:")
        lines.append(f"  python -m cros.cli.assets --advance {asset_id}")
    return "\n".join(lines)


HELP = """CROS control plane.

/brief <text> - hand over a campaign. Paste the brief after the command,
             newlines and all. CROS parses it and runs every gate, then
             sends you the card when it needs you.
Send a video - just send it, no command. It is stored and indexed, and
             becomes the material clips are cut from. Caption it with a
             campaign id to attach it to that campaign.
/drive <link> [campaign-id] - take the footage from a Google Drive link.
             A file link takes that file; a folder link takes every video
             in it. This is how most campaigns hand out their material.
/waiting   - everything blocked on you, and how long it has been
/broken    - everything that failed and is waiting on nobody: a clip that
             failed QC, a post the platform refused, a payout that never
             arrived. Nothing here has a button; it is what to go and look
             at
/attention - both of the above in one message. The same text the nudge
             sends by itself
/credits   - what each paid provider has left, how fast it is going, and
             how many days that is
/topup <provider> <amount> - record what the billing page says is left.
             Typed in, because no provider exposes a balance to read
/queue     - campaigns waiting on a decision, best first
/campaign <id> - one campaign in full, with its buttons
/clips     - clips waiting to be watched, oldest first
/clip <id> - one clip in full, with its buttons
/publish   - approved clips with no channel yet, and posts waiting to go up
/publish <clip-id> - choose which channel one clip goes out as
/posts     - live posts, the ones nobody has measured first
/post <id> - one post in full, with its buttons
/accounts  - the publishing channels, and what each cannot yet answer
/link <platform> <handle> [k=v ...] - link a channel. k=v may be
             followers, niches, country, language, name, max_posts_per_day
             (niches takes several: niches=gaming,crypto,finance)
/healthy <account-id> <reason> - declare a channel fit to publish.
             The reason is recorded and is not optional.
/sources   - which platforms CROS is allowed to read by itself, and what
             it reads. Nothing is read without a platform's written consent
             on file; recording one is a keyboard job (cros.cli.discover).
/stopreading <domain> <reason> - withdraw a platform's consent. Takes
             effect from the next sweep. The reason is not optional.
/status    - kill switch, and what is where
/sweep [days] - what the automation picked up by itself, per campaign, and
             whether it achieved anything. Defaults to the last 7 days.
/kill <reason>   - stop all critical work. Requires a reason.
/resume <reason> - release the kill switch. Always a human act.
/help      - this message

Buttons are single-use. A card in old scrollback is not a live button: press it
and CROS will tell you the campaign has moved on rather than act on it.

Two things cannot be a button - the link a post went live at, and a view count -
so those are asked as a question you reply to. Reply to the question itself; a
value typed on its own line answers nothing, because nothing says what it is
about."""


#: ``key=value`` keys ``/link`` accepts, mapped onto the account columns.
#:
#: A closed set, and unknown keys are refused rather than ignored. The failure
#: that matters is silent: an operator types ``follower=1200``, the field is
#: dropped, and the channel goes on failing every brief that tests followers
#: while the person who supplied the number waits for it to work.
_LINK_FIELDS: dict[str, str] = {
    "followers": "followers",
    # Plural on purpose, and comma-separated: a clipper's page is routinely
    # several niches at once, and a phone is exactly where somebody types
    # ``niches=gaming,crypto`` rather than opening a terminal to fix it.
    "niches": "niches",
    "country": "primary_country",
    "language": "primary_language",
    "name": "display_name",
    "max_posts_per_day": "max_posts_per_day",
}

#: The two that are counts rather than words.
#: Days a bare ``/sweep`` looks back over. A week, because the sweeper's
#: attempt budget is counted over a day and one day of history cannot show
#: whether something has been stuck since Tuesday.
_SWEEP_DAYS = 7
#: The longest window ``/sweep`` will accept. Not a safety limit - the query
#: is indexed - but a report of a year on a phone is a report nobody reads.
_SWEEP_MAX_DAYS = 90

_LINK_INTS = frozenset({"followers", "max_posts_per_day"})

#: The one that is a list rather than a word.
_LINK_LISTS = frozenset({"niches"})


def _link_fields(pairs: list[str]) -> dict[str, object]:
    """Parse ``key=value`` arguments, refusing anything unrecognised."""
    fields: dict[str, object] = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        if not sep or not value:
            raise ValueError(f"Could not read {pair!r}; expected key=value.")
        if key not in _LINK_FIELDS:
            raise ValueError(f"Unknown field {key!r}.")
        if key in _LINK_LISTS:
            fields[_LINK_FIELDS[key]] = tuple(
                part.strip() for part in value.split(",") if part.strip()
            )
            continue
        if key in _LINK_INTS:
            try:
                fields[_LINK_FIELDS[key]] = int(value)
            except ValueError:
                raise ValueError(f"{key} must be a whole number, got {value!r}.") from None
        else:
            fields[_LINK_FIELDS[key]] = value
    return fields


class OffsetStore(Protocol):
    def read(self) -> int: ...
    def write(self, offset: int) -> None: ...


#: How long the poll loop waits after a transport failure, doubling to a
#: ceiling. The first wait is short because most outages are a blip; the
#: ceiling exists because a client that keeps reconnecting hard at a service
#: that is refusing it earns a rate limit it then cannot tell apart from the
#: original fault.
FIRST_BACKOFF_S: Final[float] = 1.0
MAX_BACKOFF_S: Final[float] = 60.0


def _next_backoff(current: float) -> float:
    """The wait after one more failure. Pure, so the ladder is testable."""
    if current <= 0:
        return FIRST_BACKOFF_S
    return min(current * 2, MAX_BACKOFF_S)


class TelegramUpdates:
    """Polls for updates and turns them into control-plane calls."""

    def __init__(
        self,
        api: BotApi,
        *,
        control_for: Callable[[int], ControlPlane],
        allowed_user_ids: frozenset[int],
        offsets: OffsetStore,
        poll_timeout: int = DEFAULT_POLL_TIMEOUT,
        queue_limit: int = 5,
        sleep: Callable[[float], None] = time.sleep,
        nudge: Nudge | None = None,
        announcer: Announcer | None = None,
    ) -> None:
        self._api = api
        self._control_for = control_for
        self._allowed = allowed_user_ids
        self._offsets = offsets
        self._poll_timeout = poll_timeout
        self._queue_limit = queue_limit
        #: Injectable so a test can prove the backoff without waiting for it.
        self._sleep = sleep
        #: ``None`` means nobody asked to be told anything, which is the
        #: default. See :mod:`cros.control.nudge`.
        self._nudge = nudge
        #: The other half: what *happened*, rather than what is still true.
        #: See :mod:`cros.control.announce` for why both exist.
        self._announcer = announcer

    # --- The loop -----------------------------------------------------------

    def run_forever(self, *, should_stop: Callable[[], bool] = lambda: False) -> None:
        """Poll until told to stop.

        A transport failure is logged and the loop continues: Telegram being
        briefly unreachable is weather, not an error worth taking the control
        plane down for. A failure to *handle* an update is different - it is
        logged against that update and the offset still advances, because an
        update that raises once will raise every time and a poll loop stuck on
        one poisoned message is a control plane that has stopped.

        **The failure path waits, and it did not.** Telegram was unreachable
        from this container for about twenty hours, and the loop retried
        immediately every time: 21,539 attempts, roughly eighteen a minute,
        each one a fresh connection to a host that was refusing them. Two
        things are wrong with that and neither is the outage. A client that
        reconnects that hard is asking to be rate-limited by the service it is
        waiting for, and 21,539 identical warnings is a log nobody can read -
        the one line that mattered, "it started working again", was invisible
        because it looked exactly like silence.

        So a failure now backs off, doubling to a ceiling, and only *changes*
        in state are logged: the first failure, each new wait, and the
        recovery. A steady outage becomes a handful of lines instead of tens of
        thousands, and the recovery is a line rather than an absence.
        """
        logger.info("telegram.poll_started", timeout=self._poll_timeout)
        wait = 0.0
        while not should_stop():
            try:
                self.poll_once()
            except ProviderUnavailableError as exc:
                previous, wait = wait, _next_backoff(wait)
                if wait != previous:
                    logger.warning(
                        "telegram.poll_unavailable",
                        error=str(exc),
                        retry_in_s=wait,
                    )
                self._sleep(wait)
                continue
            except ProviderError as exc:
                logger.error("telegram.poll_refused", error=str(exc))
                raise

            if wait:
                logger.info("telegram.poll_recovered", after_backoff_s=wait)
                wait = 0.0

            self._nudge_quietly()
            self._announce_quietly()

    def _nudge_quietly(self) -> None:
        """Offer the digest a chance to go out, between polls.

        Here rather than on the Celery beat, which is where the sweeper and the
        metrics collector live, and the reason is the destination: this is the
        only scheduled thing in CROS whose output is a Telegram message, and
        Telegram is this process's business. Putting it on the beat would mean
        giving the worker a bot token, an allowlist and a chat to talk to, so
        that it could do from over there what this loop is already holding the
        connection for.

        The nudge itself decides whether it is time; the loop only offers. And
        a failure here must never stop the loop - a control plane that stopped
        answering commands because a notification failed would have traded the
        thing that matters for the thing that does not.
        """
        if self._nudge is None:
            return
        try:
            self._nudge.tick()
        # Broad on purpose, exactly as the update handler above is.
        except Exception as exc:
            logger.error(
                "telegram.nudge_failed",
                error=str(exc),
                error_type=type(exc).__name__,
            )

    def _announce_quietly(self) -> None:
        """Offer the announcer a chance to drain, between polls.

        Beside the nudge and for the same reasons: this is the process holding
        the Telegram connection, and a failure here must never stop the loop.
        Separate from it because the two answer different questions and one
        being broken should not silence the other.
        """
        if self._announcer is None:
            return
        try:
            self._announcer.tick()
        except Exception as exc:
            logger.error(
                "telegram.announce_failed",
                error=str(exc),
                error_type=type(exc).__name__,
            )

    def poll_once(self) -> int:
        """One ``getUpdates`` round. Returns how many updates were handled."""
        offset = self._offsets.read()
        updates = self._api.call(
            "getUpdates",
            {
                "offset": offset + 1 if offset else None,
                "timeout": self._poll_timeout,
                "allowed_updates": _WANTED_UPDATES,
            },
        )
        if not isinstance(updates, list):
            return 0

        handled = 0
        for update in updates:
            update_id = int(update.get("update_id", 0))
            try:
                self.handle(update)
            # Broad on purpose: one malformed update must not stop the loop.
            except Exception as exc:
                logger.error(
                    "telegram.update_failed",
                    update_id=update_id,
                    error=str(exc),
                    error_type=type(exc).__name__,
                )
            # After handling, and even after a failure: see the docstring.
            self._offsets.write(update_id)
            handled += 1
        return handled

    # --- Dispatch -----------------------------------------------------------

    def handle(self, update: dict[str, Any]) -> None:
        if "callback_query" in update:
            self._on_callback(update["callback_query"])
        elif "message" in update:
            self._on_message(update["message"])

    def _on_message(self, message: dict[str, Any]) -> None:
        """A command, or an answer to a question CROS asked.

        Answers are considered first, and only a message that *replies* to
        another message is considered at all. That is the whole routing rule:
        Telegram says which message was replied to, the control plane knows
        which question was asked in it, and nothing has to remember what this
        chat was last talking about.

        A reply that answers no live question of ours falls through to the
        command dispatch below rather than being swallowed. An operator quoting
        an old card and typing ``/status`` under it means ``/status``.
        """
        user_id = int((message.get("from") or {}).get("id", 0))
        chat_id = int((message.get("chat") or {}).get("id", 0))
        text = str(message.get("text") or "").strip()
        answering = int((message.get("reply_to_message") or {}).get("message_id", 0))

        # A video is a message with no text at all, so it has to be recognised
        # before the "no text, nothing to do" rule below throws it away.
        media = _video_of(message)
        if media is not None:
            control = self._control_for(chat_id)
            try:
                control.authorise(user_id)
            except UnauthorisedError:
                return
            self._receive_video(control, media, message, user_id=user_id)
            return

        if not text or (not text.startswith("/") and not answering):
            return

        control = self._control_for(chat_id)
        try:
            control.authorise(user_id)
        except UnauthorisedError:
            # Audited inside authorise(). Nothing is sent back.
            return

        if answering and self._answer(control, chat_id, answering, text, user_id=user_id):
            return
        if not text.startswith("/"):
            return

        command, _, argument = text.partition(" ")
        # "/status@crosbot" in a group is the same command.
        command = command.split("@", 1)[0].lower()
        argument = argument.strip()

        try:
            self._run_command(control, command, argument, user_id=user_id)
        except CrosError as exc:
            control.send(refusal_line(exc))

    def _answer(
        self,
        control: ControlPlane,
        chat_id: int,
        message_id: int,
        text: str,
        *,
        user_id: int,
    ) -> bool:
        """Try this message as an answer. Returns whether it was one.

        ``False`` means no live question was asked in the message being replied
        to, and the caller carries on as if the reply had not happened. Nothing
        is said in that case: a person quoting an old card to make a remark is
        having a conversation, not issuing a malformed command, and a bot that
        corrected them would be wrong far more often than it was right.
        """
        try:
            outcome = control.reply(
                chat_id=chat_id, message_id=message_id, text=text, by_user_id=user_id
            )
        except CrosError as exc:
            control.send(refusal_line(exc))
            return True

        if outcome is None:
            return False
        control.send(outcome.message)
        return True

    def _run_command(
        self, control: ControlPlane, command: str, argument: str, *, user_id: int
    ) -> None:
        if command in ("/start", "/help"):
            control.send(HELP)
        elif command == "/drive":
            self._ingest_drive(control, argument, user_id=user_id)
        elif command == "/brief":
            self._submit_brief(control, argument, user_id=user_id)
        elif command == "/queue":
            self._send_queue(control)
        elif command == "/campaign":
            self._send_campaign(control, argument, user_id=user_id)
        elif command == "/clips":
            self._send_clip_queue(control)
        elif command == "/clip":
            self._send_clip(control, argument, user_id=user_id)
        elif command == "/publish":
            self._send_publish_queue(control, argument, user_id=user_id)
        elif command == "/posts":
            self._send_live_posts(control)
        elif command == "/post":
            self._send_post(control, argument, user_id=user_id)
        elif command == "/accounts":
            control.send(accounts_card(control.accounts()))
        elif command == "/link":
            self._link(control, argument, user_id=user_id)
        elif command == "/healthy":
            self._assert_health(control, argument, user_id=user_id)
        elif command == "/sources":
            control.send(sources_card(control.sources()))
        elif command == "/stopreading":
            self._stop_reading(control, argument, user_id=user_id)
        elif command == "/waiting":
            control.send(waiting_card(control.waiting(), control.now()))
        elif command == "/broken":
            control.send(broken_card(control.broken(), control.now()))
        elif command == "/attention":
            control.send(attention_card(control.attention(), control.now()))
        elif command == "/credits":
            control.send(credits_card(control.runway()))
        elif command == "/topup":
            self._record_balance(control, argument, user_id=user_id)
        elif command == "/status":
            control.send(status_card(control.status()))
        elif command == "/sweep":
            self._send_sweep(control, argument)
        elif command == "/kill":
            self._kill(control, argument, user_id=user_id)
        elif command == "/resume":
            self._resume(control, argument, user_id=user_id)
        else:
            control.send(f"Unknown command {command}. Try /help.")

    def _send_sweep(self, control: ControlPlane, argument: str) -> None:
        """What the automation has been doing, and on what.

        Read-only, and the only command here that is. It carries no buttons
        because the decision it informs - whether to leave the sweeper running,
        and on which campaigns - is taken with ``CROS_SWEEPER_ENABLED`` and a
        restart, not with a press.

        A bad day count is a typo, not an error worth a refusal card: it falls
        back to a week and says nothing about it.
        """
        days = _positive_int(argument) or _SWEEP_DAYS
        control.send(sweep_card(control.sweep_work(days=days)))

    def _send_queue(self, control: ControlPlane) -> None:
        """The summary, then a card per campaign.

        Both, rather than a summary with a "show me" command: the summary is
        what an operator reads to decide what to do, and the cards are what
        they press. Splitting them across two round trips means the buttons are
        one command further away at the moment a decision has just been made.
        """
        views = control.queue(limit=self._queue_limit)
        control.send(queue_summary(views, control.now()))
        for view in views:
            control.present(view.campaign_id)

    def _send_clip_queue(self, control: ControlPlane) -> None:
        """The summary, then a card per clip - the campaign queue's shape.

        Capped by the same ``queue_limit``. A card carrying video is far
        heavier than a campaign card, so an uncapped clip queue is a way to
        send a hundred videos to a phone on a train.
        """
        views = control.clip_queue(limit=self._queue_limit)
        control.send(clip_queue_summary(views))
        for view in views:
            control.present_clip(view.clip_id)

    def _send_publish_queue(self, control: ControlPlane, argument: str, *, user_id: int) -> None:
        """What publication is waiting on, or one clip's channel choice.

        With an argument it is the choice card for that clip, which is the
        command an operator reaches for straight after approving one from
        /clips. Without, both halves of the queue and a card for each - the
        campaign queue's shape, for the same reason: the summary is what you
        read to decide, and the cards are what you press.
        """
        if argument:
            try:
                clip_id = uuid.UUID(argument)
            except ValueError:
                control.send("Usage: /publish <clip-uuid>, or /publish on its own.")
                return
            control.present_publish_choice(clip_id, to_user_id=user_id)
            return

        clips, posts = control.publish_queue(limit=self._queue_limit)
        control.send(publish_queue_summary(clips, posts))
        for clip in clips:
            control.present_publish_choice(clip.clip_id, to_user_id=user_id)
        for post in posts:
            control.present_post(post.post_id, to_user_id=user_id)

    def _send_live_posts(self, control: ControlPlane) -> None:
        """Live posts, least recently measured first."""
        views = control.live_posts(limit=self._queue_limit)
        control.send(live_queue_summary(views, control.now()))
        for view in views:
            control.present_post(view.post_id)

    def _send_post(self, control: ControlPlane, argument: str, *, user_id: int) -> None:
        try:
            post_id = uuid.UUID(argument)
        except ValueError:
            control.send("Usage: /post <uuid>. The id is on the last line of each card.")
            return
        control.present_post(post_id, to_user_id=user_id)

    def _send_clip(self, control: ControlPlane, argument: str, *, user_id: int) -> None:
        try:
            clip_id = uuid.UUID(argument)
        except ValueError:
            control.send("Usage: /clip <uuid>. The id is on the last line of each card.")
            return
        control.present_clip(clip_id, to_user_id=user_id)

    def _link(self, control: ControlPlane, argument: str, *, user_id: int) -> None:
        """``/link tiktok @handle niches=gaming,crypto country=FR``.

        Positional platform and handle, then ``key=value`` for the optional
        facts. Unknown keys are refused rather than dropped: a typo silently
        swallowed here becomes a channel that fails a brief for a metric the
        operator believes they supplied.
        """
        parts = argument.split()
        if len(parts) < 2:
            control.send(
                "Usage: /link <platform> <handle> [key=value ...]\n"
                f"Optional keys: {', '.join(sorted(_LINK_FIELDS))}"
            )
            return

        platform, handle, *rest = parts
        try:
            fields = _link_fields(rest)
        except ValueError as exc:
            control.send(f"{exc}\nOptional keys: {', '.join(sorted(_LINK_FIELDS))}")
            return

        view = control.link_account(platform=platform, handle=handle, by_user_id=user_id, **fields)
        control.send(linked_line(view))

    def _assert_health(self, control: ControlPlane, argument: str, *, user_id: int) -> None:
        """``/healthy <account-id> <reason>``.

        The reason is mandatory for the reason ``/kill``'s is: this is the act
        that lets CROS allocate work to a channel, it is a claim about the world
        that nothing here can check, and a year later somebody will want to know
        who made it.
        """
        account_id, _, reason = argument.partition(" ")
        try:
            parsed = uuid.UUID(account_id)
        except ValueError:
            control.send(
                "Usage: /healthy <account-id> <reason>. The id is on each line of "
                "/accounts, and the reason is recorded and is not optional."
            )
            return

        view = control.assert_health(parsed, reason=reason, by_user_id=user_id)
        control.send(
            f"{view.label} is now {view.health}. It will be considered for allocation.\n"
            "Press [RE-EVALUATE] on a parked campaign to try it again."
        )

    def _ingest_drive(self, control: ControlPlane, argument: str, *, user_id: int) -> None:
        """Take a Drive link and pull the footage behind it.

        This is how source material arrives on most content-reward campaigns:
        the organiser shares a folder and the operator has a link. A folder can
        be gigabytes and minutes long, so the operator is told what is starting
        before it starts - a bot that goes quiet for four minutes reads as a
        bot that has crashed.
        """
        parts = argument.split()
        if not parts:
            control.send(
                "Usage: /drive <link> [campaign-id]\n\n"
                "Paste the Drive share link. A file link takes that file; a folder "
                "link takes every video in it."
            )
            return

        link = parts[0]
        campaign_id: uuid.UUID | None = None
        if len(parts) > 1:
            try:
                campaign_id = uuid.UUID(parts[1])
            except ValueError:
                control.send(
                    f"{parts[1]!r} is not a campaign id. Send the link on its own, or with one."
                )
                return

        control.send("Reading the Drive link - this can take a few minutes for a folder.")
        try:
            outcomes = control.submit_drive(link, by_user_id=user_id, campaign_id=campaign_id)
        except CrosError as exc:
            control.send(refusal_line(exc))
            return

        control.send(_drive_outcome(outcomes))

    def _receive_video(
        self,
        control: ControlPlane,
        media: _Video,
        message: dict[str, Any],
        *,
        user_id: int,
    ) -> None:
        """Take a video the operator sent and put it into the pipeline.

        The size is checked **before** the download rather than after: Telegram
        reports it on the message, and a 40 MB video refused after being pulled
        is 40 MB of somebody's connection spent to learn the same thing.

        The caption, when there is one, is read as the campaign this material
        is for. A caption that is not an id is *not* an error - people caption
        videos - so it is kept as the note instead, where a human reading the
        asset later can see what they wrote.
        """
        if media.size and media.size > MAX_UPLOAD_BYTES:
            control.send(
                f"That video is {media.size // (1024 * 1024)} MB. Telegram only lets a bot "
                f"download up to {MAX_UPLOAD_BYTES // (1024 * 1024)} MB, so I cannot fetch it.\n"
                "Send a shorter cut, or ingest it from the terminal:\n"
                "  python -m cros.cli.assets --file <path>"
            )
            return

        caption = str(message.get("caption") or "").strip()
        campaign_id: uuid.UUID | None = None
        if caption:
            try:
                campaign_id = uuid.UUID(caption)
            except ValueError:
                campaign_id = None

        control.send("Got it - downloading and storing.")
        try:
            data = self._api.download_file(media.file_id)
        except (ProviderError, ProviderUnavailableError) as exc:
            control.send(refusal_line(exc))
            return

        note = f"Sent on Telegram by {user_id}"
        if caption and campaign_id is None:
            note = f"{note}: {caption}"
        try:
            result = control.submit_media(
                data,
                by_user_id=user_id,
                media_type=media.media_type,
                note=note,
                campaign_id=campaign_id,
            )
        except CrosError as exc:
            control.send(refusal_line(exc))
            return

        control.send(_asset_outcome(result, size=len(data)))

    def _submit_brief(self, control: ControlPlane, argument: str, *, user_id: int) -> None:
        """Accept a pasted brief and start it down the pipeline.

        The argument is everything after the command, newlines included - a
        brief is a paragraph or a page, not a word. Telegram caps a message at
        4096 characters, which is longer than most real briefs and shorter than
        some; a brief that does not fit is one to put in the mailbox or the
        Drive folder instead, and the refusal says so rather than silently
        ingesting half a campaign.

        The card is sent *after* the walk, so what arrives is the campaign as it
        actually ended up - recommended, or parked with the reason on its face -
        rather than a card saying DISCOVERED that is already out of date.
        """
        if not argument.strip():
            control.send(
                "Usage: /brief <the campaign's terms>\n\n"
                "Paste it after the command - what it pays, for what, and by when. "
                "Everything after /brief is read as the brief, newlines included."
            )
            return

        try:
            result = control.submit_brief(argument, by_user_id=user_id)
        except CrosError as exc:
            control.send(refusal_line(exc))
            return

        campaign_id = uuid.UUID(str(result["campaign_id"]))
        if not result.get("created", True):
            control.send("I already have this exact brief - here is where it got to.")
        control.present(campaign_id, to_user_id=user_id)

    def _send_campaign(self, control: ControlPlane, argument: str, *, user_id: int) -> None:
        try:
            campaign_id = uuid.UUID(argument)
        except ValueError:
            control.send("Usage: /campaign <uuid>. The id is on the last line of each card.")
            return
        control.present(campaign_id, to_user_id=user_id)

    def _kill(self, control: ControlPlane, reason: str, *, user_id: int) -> None:
        """A reason is mandatory.

        The switch is read later by whoever is deciding whether it is safe to
        release, and "no reason recorded" is not something that person can act
        on. It costs five seconds to type and it is the whole value of the
        record.
        """
        if not reason:
            control.send("Usage: /kill <reason>. The reason is recorded and is not optional.")
            return
        state = control.kill(reason=reason, by_user_id=user_id)
        control.send(
            "KILL SWITCH ACTIVE. No critical work will run.\n"
            f"Reason: {state.reason}\n"
            "Release it with /resume <reason> when the cause is resolved."
        )

    def _record_balance(self, control: ControlPlane, argument: str, *, user_id: int) -> None:
        """Record what a provider's billing page says is left.

        Typed in rather than read from an API, because Anthropic does not
        expose a balance and a balance CROS reported would be a balance CROS
        invented. The same rule as every other number in this system: a person
        supplies the observation, CROS does the arithmetic on it.

        The reply says what the figure *means* - days left at the measured burn
        - rather than acknowledging silently, because "recorded" and "recorded
        and you have four days" are different messages and only one of them
        changes what the operator does next.
        """
        provider, _, amount = argument.strip().partition(" ")
        amount = amount.strip()
        if not provider or not amount:
            control.send(
                "Usage: /topup <provider> <amount>\n"
                "Example: /topup anthropic 50\n"
                "The amount is what the provider's billing page says is left "
                "right now, not what you just paid."
            )
            return
        try:
            after = control.record_balance(provider, amount, by_user_id=user_id)
        except (CrosError, ValueError, ArithmeticError) as exc:
            control.send(f"Not recorded: {exc}")
            return

        lines = [f"{after.provider}: {amount} recorded."]
        days = after.days_left
        if days is None:
            lines.append(
                "No runway yet - it needs a few hours of spend before a burn "
                "rate means anything. Ask again with /credits."
            )
        else:
            lines.append(f"About {days} day(s) at the rate measured so far.")
        control.send("\n".join(lines))

    def _stop_reading(self, control: ControlPlane, argument: str, *, user_id: int) -> None:
        """Withdraw a platform's consent, with the reason, from a phone.

        A reason is mandatory for the kill switch's reason and this is the same
        kind of record: whoever reads it later is deciding whether it can be
        undone, and "no reason recorded" is not something that person can act
        on. "They asked us to stop" and "we are pausing while we renegotiate"
        lead to opposite decisions.
        """
        domain, _, reason = argument.partition(" ")
        if not domain or not reason.strip():
            control.send(
                "Usage: /stopreading <domain> <reason>\n"
                "The reason is recorded and is not optional - it is what tells "
                "'they asked us to stop' apart from 'paused while we renegotiate'."
            )
            return
        stopped = control.stop_reading(
            domain=domain, reason=reason.strip(), by_user_id=user_id
        )
        control.send(
            f"Consent for {stopped} is withdrawn. Nothing on that host will be read "
            "from the next sweep.\n"
            f"Reason: {reason.strip()}"
        )

    def _resume(self, control: ControlPlane, reason: str, *, user_id: int) -> None:
        if not reason:
            control.send("Usage: /resume <reason>. Say what was resolved.")
            return
        control.resume(reason=reason, by_user_id=user_id)
        control.send(f"Kill switch released. Reason: {reason}\nCritical work may run again.")

    def _on_callback(self, query: dict[str, Any]) -> None:
        query_id = str(query.get("id", ""))
        user_id = int((query.get("from") or {}).get("id", 0))
        message = query.get("message") or {}
        chat_id = int((message.get("chat") or {}).get("id", 0))
        data = str(query.get("data") or "")

        control = self._control_for(chat_id)
        answer = TelegramNotificationProvider(self._api, chat_id=chat_id)

        try:
            action_id = uuid.UUID(data)
        except ValueError:
            # Callback data that is not one of our ids: either a stale build's
            # button or somebody typing into the API. Neither is actionable.
            logger.warning("telegram.callback_unrecognised", user_id=user_id)
            answer.answer_callback(query_id, "This button is not one CROS issued.")
            return

        try:
            outcome = control.press(action_id, by_user_id=user_id)
        except UnauthorisedError:
            answer.answer_callback(query_id, "Not authorised.")
            return
        except CrosError as exc:
            answer.answer_callback(query_id, refusal_line(exc))
            return

        # The card itself has already been rewritten in place by press(); this
        # is only the little toast on the button.
        answer.answer_callback(query_id, _toast(outcome.message))


def _toast(message: str) -> str:
    """Telegram shows at most 200 characters, on one line."""
    return " ".join(message.split())[:200]


def _positive_int(argument: str) -> int | None:
    """A day count from a command argument, or ``None`` for anything else.

    Anything else, deliberately, and not an error: a mistyped day count on a
    phone is a typo, and answering a typo with a refusal card costs the
    operator a round trip to learn nothing. It falls back to the default.
    """
    text = argument.strip()
    if not text.isdigit():
        return None
    days = int(text)
    return days if 1 <= days <= _SWEEP_MAX_DAYS else None
