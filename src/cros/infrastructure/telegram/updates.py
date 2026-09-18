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

import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Final, Protocol
from urllib.parse import urlsplit

from cros.campaign.discovery.screenshot import MAX_IMAGES
from cros.control import ControlPlane
from cros.control.alert import CampaignAlerter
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
    market_card,
    publish_queue_summary,
    queue_summary,
    refusal_line,
    sources_card,
    status_card,
    sweep_card,
    waiting_card,
)
from cros.core.economics.market import MarketSnapshot, approval_fraction
from cros.core.errors import CrosError, ProviderError, ProviderUnavailableError, UnauthorisedError
from cros.core.logging import get_logger
from cros.core.ports.llm import IMAGE_MEDIA_TYPES, LLMImage
from cros.core.ports.usage import Money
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


@dataclass(frozen=True, slots=True)
class _Photo:
    """The parts of a Telegram photo message this needs."""

    file_id: str
    size: int
    media_type: str


@dataclass(slots=True)
class _Album:
    """Screenshots of one campaign, arriving as several Telegram updates.

    Held only between the update that starts it and the end of that poll batch,
    so nothing here outlives a crash - which is correct: a lost album is a
    resend, and a persisted one would be a half-read campaign waking up hours
    later with no context.
    """

    chat_id: int
    user_id: int
    caption: str
    photos: list[_Photo] = field(default_factory=list)


def _photo_of(message: dict[str, Any]) -> _Photo | None:
    """The screenshot on a message, however Telegram chose to send it.

    Two shapes and one trap. ``photo`` is an array of the *same* picture at
    several sizes, smallest first, and the last is the one to take: the others
    are thumbnails, and a model asked to read a 90-pixel-wide thumbnail of a
    campaign page will confidently transcribe numbers that are not there.

    ``document`` with an image mime type is what Telegram sends when the
    operator ticks "send as file", which is exactly what somebody does to avoid
    the re-compression that makes small text unreadable - so it is the better
    path, not an edge case.

    A document that is not an image falls through to :func:`_video_of`. This
    only claims pictures.
    """
    photos = message.get("photo")
    if isinstance(photos, list) and photos:
        largest = max(
            (p for p in photos if isinstance(p, dict) and p.get("file_id")),
            key=lambda p: int(p.get("file_size") or p.get("width") or 0),
            default=None,
        )
        if largest is not None:
            return _Photo(
                file_id=str(largest["file_id"]),
                size=int(largest.get("file_size") or 0),
                # Telegram re-encodes ``photo`` to JPEG whatever was sent.
                media_type="image/jpeg",
            )

    document = message.get("document")
    if isinstance(document, dict) and document.get("file_id"):
        mime = str(document.get("mime_type") or "")
        if mime in IMAGE_MEDIA_TYPES:
            return _Photo(
                file_id=str(document["file_id"]),
                size=int(document.get("file_size") or 0),
                media_type=mime,
            )
    return None


#: Hosts whose links CROS knows what to do with unaided. ``docs.google.com``
#: carries Docs, Sheets and Slides alike, so all three arrive here already.
_DRIVE_HOSTS: Final[tuple[str, ...]] = ("drive.google.com", "docs.google.com")

#: How many words may sit beside a link before the message is a person talking
#: rather than somebody handing something over.
_MAX_CAPTION_WORDS: Final[int] = 6

#: A URL, **with or without its scheme**.
#:
#: The scheme being optional is the whole point. Telegram linkifies
#: ``docs.google.com/document/d/...`` exactly as it does the ``https://`` form:
#: both render blue and underlined, and nothing on screen tells the operator
#: which one they sent. A pattern that only matched the second turned half the
#: pastes of a real brief into silence - the precise failure this path was
#: added to end, arriving through a door the fix left open.
#:
#: Three alternatives, narrowing as the evidence gets weaker:
#:
#: 1. an explicit ``http(s)://`` - unambiguous, take the rest of the token;
#: 2. a ``www.`` host - unambiguous by convention, path optional;
#: 3. a bare ``host.tld`` **only where a port or path follows it**.
#:
#: The lookahead in (3) is what keeps ordinary prose out. ``ok.merci`` and
#: ``clip.mp4`` are shaped like hosts and are not links, and a bot that
#: answered them would be chatty in exactly the way the no-slash rule exists to
#: prevent. Requiring the ``/`` costs a bare ``whop.com`` typed with no path -
#: which CROS may not fetch anyway - and buys silence on every sentence.
_URL = re.compile(
    r"""(?<![\w@.-])(?:
          https?://\S+
        | www\.[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,24}\S*
        | (?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,24}(?=[:/])\S*
    )""",
    re.IGNORECASE | re.VERBOSE,
)

#: What a sentence leaves stuck to the end of a URL. Stripped so that
#: "regarde https://docs.google.com/document/d/abc/edit." is the same link as
#: the one sent on its own - Meta and Google both 404 the trailing dot.
_TRAILING: Final[str] = ".,;:!?'\"()[]{}<>«»…"

_HAS_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*://", re.IGNORECASE)


def _normalise_link(raw: str) -> str:
    """One canonical form for a pasted URL: trimmed, and carrying a scheme.

    Both halves matter downstream. :func:`urlsplit` reads a scheme-less string
    as a *path* and reports no hostname at all, so ``docs.google.com/...``
    would not be recognised as Drive without this - it would fall through to
    the "I cannot read that page" refusal, which is a wrong answer given
    confidently rather than a silence, and worse for it.
    """
    link = raw.strip()
    while link and link[-1] in _TRAILING:
        # A closing paren that has its opener belongs to the URL; one that does
        # not was the sentence wrapping around it.
        if link[-1] == ")" and link.count("(") >= link.count(")"):
            break
        link = link[:-1]
    if link and not _HAS_SCHEME.match(link):
        link = f"https://{link}"
    return link


def _links_in(text: str) -> tuple[list[str], str]:
    """Every URL in the message, normalised and de-duplicated, and what is left.

    The remainder is built by cutting the matched spans out rather than by
    ``str.replace``: the normalised link is not always the text that was
    matched (a scheme gets added, punctuation gets trimmed), and replacing a
    string that is no longer there left the whole URL in the remainder, where
    it counted as a word and pushed the message over the caption limit.
    """
    found: list[str] = []
    kept: list[str] = []
    cursor = 0
    for match in _URL.finditer(text):
        kept.append(text[cursor : match.start()])
        cursor = match.end()
        link = _normalise_link(match.group(0))
        if link:
            found.append(link)
    kept.append(text[cursor:])
    # Order-preserving, and case-folded only on the host: the same document
    # pasted twice in one message is one instruction, not a reason for silence.
    unique = list(dict.fromkeys(found))
    return unique, "".join(kept).strip()


def _lone_link(text: str) -> str | None:
    """The one URL in a message that is essentially just a URL.

    Deliberately narrow. A message that *contains* a link among sentences is a
    person talking, and answering it would make the bot chatty in exactly the
    way the no-slash rule exists to prevent. A message that is a link, or a
    link with a few words of caption, is somebody handing something over.
    """
    links, remainder = _links_in(text.strip())
    if len(links) != 1:
        return None
    return links[0] if len(remainder.split()) <= _MAX_CAPTION_WORDS else None


def _several_drive_links(text: str) -> tuple[str, ...]:
    """Drive links in a message that is essentially just Drive links.

    The single-link rule is right, and its silence was still wrong here: an
    operator pasting two documents at once got nothing back and no way to tell
    which of the two possible bots they had - the one that ignored them, or the
    one that had stopped. They are answered rather than read, because reading N
    documents off one message multiplies a spend by a number nobody typed.

    Empty for anything else, which keeps a paragraph carrying two links exactly
    as ignored as it is today.
    """
    links, remainder = _links_in(text.strip())
    if len(links) < 2 or len(remainder.split()) > _MAX_CAPTION_WORDS:
        return ()
    if not all(_is_drive_link(link) for link in links):
        return ()
    return tuple(links)


def _several_links_reply(links: tuple[str, ...]) -> str:
    """Name what arrived and ask for one. Answering beats being silent."""
    listed = "\n".join(f"  {link}" for link in links)
    return (
        f"That is {len(links)} Drive links in one message, and I take them"
        f" one at a time:\n\n{listed}\n\n"
        "Send whichever is the campaign on its own. Reading all of them would "
        "spend on documents you did not choose."
    )


def _is_media_link(link: str) -> bool:
    """Whether the URL names a media file CROS can ingest.

    By extension, and deliberately: asking the server what it holds would mean
    a request to a page somebody pasted, which is the thing consent governs.
    """
    from cros.infrastructure.workers.asset_tasks import media_type_of_url

    return media_type_of_url(link) is not None


def _url_outcome(outcome: dict[str, Any]) -> str:
    """What landed, and what is left to do with it."""
    state = str(outcome.get("state") or "REGISTERED")
    asset_id = str(outcome.get("asset_id") or "")
    error = outcome.get("error")

    lines = [f"stored   {outcome.get('media_type') or 'media'}  [{state}]"]
    if error:
        lines.append(f"         {error}")
    if state != "INDEXED" and asset_id:
        lines.append("")
        lines.append("Not indexed yet - transcription runs on your machine, not in Docker:")
        lines.append(f"  python -m cros.cli.assets --advance {asset_id}")
    return "\n".join(lines)


def _is_drive_link(link: str) -> bool:
    return (urlsplit(link).hostname or "").lower().removeprefix("www.") in _DRIVE_HOSTS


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


def _drive_brief_outcome(brief: dict[str, Any]) -> str:
    """What the link's paperwork turned out to be.

    Reported separately from the footage because the two answer different
    questions - "what will I cut from" and "what does this campaign pay" - and
    a single combined line would let the more interesting half disappear into
    a list of filenames.
    """
    if brief.get("error"):
        return f"Could not read the instructions in that link: {brief['error']}"

    read = [str(name) for name in brief.get("read") or []]
    skipped = brief.get("skipped") or []
    lines: list[str] = []

    if not read:
        lines.append("No instructions in that link - only footage, or nothing readable.")
    elif not brief.get("is_campaign"):
        lines.append(f"Read {len(read)} file(s), and none of them is a campaign page.")
    else:
        lines.append(f"Instructions read from: {', '.join(read)}")

    lines.extend(f"skipped  {s.get('name')}: {s.get('reason')}" for s in skipped)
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
Send a screenshot - just send it, no command. The campaign page is read off
             the picture and goes through every gate as if you had pasted it.
             Send the pages as one album and they are read as one campaign.
             I show you what I read before anything is priced off it, and a
             number I cannot see clearly comes back as [illegible] rather than
             as a guess. Caption it with anything the page does not show.
Send a video - just send it, no command. It is stored and indexed, and
             becomes the material clips are cut from. Caption it with a
             campaign id to attach it to that campaign.
/drive <link> [campaign-id] - take everything behind a Google Drive link.
             The videos become the material to cut from. A Doc, a PDF or a
             screenshot of the terms becomes the campaign itself - which is
             how organisers actually share one: the clips and the rules in
             the same folder. Add a campaign id to attach the footage to a
             campaign you already have.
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
/market <campaign-id> <k=v ...> - type in what the campaign's page says, and
             hear what it is worth. k=v may be approval (a percentage),
             top (views on the best submission shown), min (the payout
             floor), subs, views, pool, spent, note. The rate is in the
             brief; whether anybody is clearing the threshold is only ever
             on the page, and it decides more than the rate does
/template <campaign-id> <name> - which template this campaign's clips are cut
             with; the one decision between an accepted campaign and clips
             that appear by themselves. No name lists what there is
/clips     - clips waiting to be watched, oldest first (a few at a time)
/clips <n> - the same, skipping the first n; the summary names the next page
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

#: ``key=value`` keys ``/market`` accepts. Short on purpose: these are typed on
#: a phone with the campaign's page open in the other app, and ``approval=14``
#: is the difference between recording the number and not bothering.
#:
#: Closed, like ``_LINK_FIELDS``, and for the harder version of the same
#: reason. A dropped account field makes a channel fail briefs until somebody
#: notices; a dropped ``min=30000`` makes CROS score the campaign against no
#: threshold at all and call it worth attempting - a silent yes, which is the
#: expensive direction to be wrong in.
_MARKET_INTS: Final[dict[str, str]] = {
    "top": "top_submission_views",
    "min": "minimum_views",
    "subs": "submissions",
    "views": "total_views",
}

#: The amounts, both in the policy currency. ``pool`` and ``spent`` are only
#: meaningful together - what is left is the subtraction - but either alone is
#: still recorded rather than refused, because a page that publishes one and
#: not the other is common and half a reading beats none.
_MARKET_MONEY: Final[frozenset[str]] = frozenset({"pool", "spent"})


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


def _market_reading(pairs: list[str]) -> tuple[MarketSnapshot, str | None]:
    """Parse ``/market`` arguments into a snapshot and its note.

    ``note=`` is taken last and takes the rest of the line, because a note is a
    sentence and a sentence has spaces in it. Everything before it is
    ``key=value`` and is refused if it is not - a mistyped key here would be
    recorded as nothing and change the verdict, so it is worth a refusal the
    operator can see rather than a snapshot quietly missing its floor.
    """
    fields: dict[str, object] = {}
    currency = "USD"
    note: str | None = None

    for index, pair in enumerate(pairs):
        key, sep, value = pair.partition("=")
        key = key.lower()
        if key == "note":
            # Everything from here on, spaces included.
            rest = " ".join([value, *pairs[index + 1 :]]).strip()
            note = rest or None
            break
        if not sep or not value:
            raise ValueError(f"Could not read {pair!r}; expected key=value.")
        if key == "currency":
            currency = value.upper()
            continue
        if key == "approval":
            fields["approval_rate"] = approval_fraction(value)
            continue
        if key in _MARKET_INTS:
            try:
                fields[_MARKET_INTS[key]] = int(value.replace(",", "").replace("_", ""))
            except ValueError:
                raise ValueError(f"{key} must be a whole number, got {value!r}.") from None
            continue
        if key in _MARKET_MONEY:
            try:
                fields["pool_total" if key == "pool" else "pool_spent"] = Money.of(value, currency)
            except (ArithmeticError, ValueError):
                raise ValueError(f"{key} must be an amount, got {value!r}.") from None
            continue
        raise ValueError(f"Unknown field {key!r}.")

    # The currency may arrive after the amounts, and an operator typing on a
    # phone should not have to know that. Restamped rather than refused.
    for name in ("pool_total", "pool_spent"):
        amount = fields.get(name)
        if isinstance(amount, Money) and amount.currency != currency:
            fields[name] = Money.of(str(amount.amount), currency)

    return MarketSnapshot(**fields), note  # type: ignore[arg-type]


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
        alerter: CampaignAlerter | None = None,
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
        #: And the third: one card per new campaign, carrying enough of it to
        #: be judged. See :mod:`cros.control.alert`.
        self._alerter = alerter
        #: Screenshots of one campaign, by Telegram's ``media_group_id``, held
        #: between the updates that carry them and the end of the poll batch.
        #: See :meth:`_receive_photo` - reading them one at a time would make
        #: three campaigns out of one, each priced off a third of its terms.
        self._albums: dict[str, _Album] = {}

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
            self._alert_quietly()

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

    def _alert_quietly(self) -> None:
        """Offer the campaign alerter a pass, between polls.

        Beside the other two and for the same reasons: this is the process
        holding the Telegram connection, and a failure here must never stop the
        loop. Separate from them because the three answer different questions
        and one being broken should not silence the others.
        """
        if self._alerter is None:
            return
        try:
            self._alerter.tick()
        except Exception as exc:
            logger.error(
                "telegram.alert_failed",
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

        self._flush_albums()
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

        # A picture and a video are both messages with no text at all, so they
        # have to be recognised before the "no text, nothing to do" rule below
        # throws them away. The screenshot is asked about first: a campaign page
        # sent as a file is an image document, and ``_video_of`` would not claim
        # it, but the order is what makes that obvious rather than incidental.
        photo = _photo_of(message)
        if photo is not None:
            control = self._control_for(chat_id)
            try:
                control.authorise(user_id)
            except UnauthorisedError:
                return
            self._receive_photo(control, photo, message, chat_id=chat_id, user_id=user_id)
            return

        media = _video_of(message)
        if media is not None:
            control = self._control_for(chat_id)
            try:
                control.authorise(user_id)
            except UnauthorisedError:
                return
            self._receive_video(control, media, message, user_id=user_id)
            return

        # **A pasted link is an instruction, and silence is the wrong answer to
        # one.** The rule below - no leading slash, no reply, nothing happens -
        # is right for somebody talking in the chat and wrong for the operator
        # sending the thing the system exists to read. They sent a Drive
        # document, got nothing back, and had no way to tell "ignored" from
        # "broken". Recognised links are routed to the command they obviously
        # mean; anything else that is only a URL is answered rather than
        # dropped.
        pasted = text and not text.startswith("/") and not answering
        bare = _lone_link(text) if pasted else None
        several = _several_drive_links(text) if pasted and bare is None else ()
        if bare is not None or several:
            control = self._control_for(chat_id)
            try:
                control.authorise(user_id)
            except UnauthorisedError:
                return
            if bare is not None:
                self._receive_link(control, bare, text, user_id=user_id)
            else:
                control.send(_several_links_reply(several))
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
        elif command == "/market":
            self._record_market(control, argument, user_id=user_id)
        elif command == "/template":
            self._choose_template(control, argument, user_id=user_id)
        elif command == "/clips":
            self._send_clip_queue(control, argument)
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

    def _send_clip_queue(self, control: ControlPlane, argument: str) -> None:
        """The summary, then a card per clip - the campaign queue's shape.

        Capped by the same ``queue_limit``. A card carrying video is far
        heavier than a campaign card, so an uncapped clip queue is a way to
        send a hundred videos to a phone on a train.

        ``argument`` is where to start, and it exists because the cap on its
        own is a trap. With ninety-nine clips waiting, ``/clips`` sent the
        oldest five and said "5 clip(s) waiting"; running it again sent the
        same five. There was no way to reach the sixth from a phone and nothing
        said one existed - the operator's words were that this is "pas normal",
        and they were right.

        A number rather than a stored cursor. The queue's whole purpose is to
        shrink, so an offset means "skip this many of what is waiting *now*",
        which is what somebody typing it expects; a remembered position would
        drift every time a clip was decided and would have to be reset by a
        command nobody would think to run.
        """
        offset = 0
        if argument:
            try:
                offset = max(0, int(argument.strip()))
            except ValueError:
                control.send("Usage: /clips, or /clips <n> to skip the first n.")
                return

        page = control.clip_queue(limit=self._queue_limit, offset=offset)
        control.send(clip_queue_summary(page))
        for view in page.views:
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
                "Paste the Drive share link. I take everything behind it: the videos "
                "become the material to cut from, and a Doc, a PDF or a screenshot of "
                "the terms becomes the campaign.\n"
                "Give a campaign id as well to attach the footage to a campaign you "
                "already have."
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

        control.send(
            "Reading the Drive link - the instructions first, then the footage. "
            "This can take a few minutes for a folder."
        )
        try:
            outcome = control.open_drive(link, by_user_id=user_id, campaign_id=campaign_id)
        except CrosError as exc:
            control.send(refusal_line(exc))
            return

        brief = outcome.get("brief") or {}
        if brief:
            control.send(_drive_brief_outcome(brief))
            transcription = str(brief.get("transcription") or "")
            if brief.get("is_campaign") and transcription:
                control.send(f"This is what I read:\n\n{transcription}")

        skipped = outcome.get("skipped_footage")
        if skipped:
            control.send(
                f"I have not downloaded the footage: {skipped}.\n"
                "Nothing was stored. Send the link again with a campaign id if you "
                "want the material anyway."
            )
        else:
            control.send(_drive_outcome(outcome.get("assets") or []))

        found = outcome.get("campaign_id")
        # The card last, so it is the message left on screen: the file list is
        # a receipt and the campaign is the decision.
        if found and brief.get("is_campaign"):
            control.present(uuid.UUID(str(found)), to_user_id=user_id)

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

    def _receive_link(self, control: ControlPlane, link: str, text: str, *, user_id: int) -> None:
        """Do the obvious thing with a pasted link, or say why there isn't one.

        A Drive or Docs link is ``/drive`` - the operator typing the command
        would have changed nothing about what happens next, so requiring it
        only meant the message did nothing.

        Any other link gets an explanation rather than an attempt. CROS reads a
        web page only where a platform has given written consent
        (:mod:`cros.campaign.discovery.consent`), and fetching this one because
        somebody pasted it would route around that. The reply says the thing
        that actually works instead, which is a screenshot.
        """
        if _is_drive_link(link):
            # The caption, if any, is not a campaign id here: somebody pasting
            # a link with a word beside it is describing it, not addressing it.
            self._ingest_drive(control, link, user_id=user_id)
            return

        # **Footage does not only live in Drive.** The campaign that prompted
        # this keeps its material on a review platform and forbids using any
        # other source, so "paste a Drive link" was not a workflow the operator
        # could follow, and the only answer here was that the page could not be
        # read. A link that *names a media file* is a file they handed over,
        # and is fetched through the same guarded path `cli.assets --url` uses.
        # A link that names a page is still refused: reading one needs the
        # platform's written consent, and that has not changed.
        if _is_media_link(link):
            self._ingest_url(control, link, text, user_id=user_id)
            return

        control.send(
            "I cannot read that page. CROS only reads a site that has given it "
            "written permission, and this one has not - so fetching it would be "
            "the one thing this system does not do.\n\n"
            "Two things that work:\n"
            "- send a screenshot of the page, and I read the campaign off it\n"
            "- or paste the terms after /brief"
        )

    def _template_named(self, control: ControlPlane, link: str, text: str) -> str | None:
        """An active template's name written beside the link, or ``None``.

        Matched against what actually exists rather than parsed: the operator
        types a word, and the only words that mean anything are the names of
        templates this deployment has. Anything else is a note about the video.
        """
        words = {word.strip(" .,;:\"'").lower() for word in text.replace(link, " ").split()}
        if not words:
            return None
        try:
            available = control.template_names()
        except CrosError:  # pragma: no cover - defensive; a card must not die for this
            return None
        return next((name for name in available if name.lower() in words), None)

    def _ingest_url(self, control: ControlPlane, link: str, text: str, *, user_id: int) -> None:
        """Fetch one media file the operator linked, and index what lands.

        **A word beside the link is the template to cut it with.** Everything
        after ingestion is automatic except that one choice, and requiring a
        campaign id for it would mean holding a UUID in your head to hand over
        a video. Pasting "<link> mw4" says the whole thing in one message.

        An unrecognised word is ignored rather than refused: people write
        things next to links, and a note that is not a template name is a note.
        The clip step says what is missing if nothing named one.
        """
        template = self._template_named(control, link, text)
        control.send("Fetching that file - a large video takes a few minutes.")
        try:
            outcome = control.submit_url(link, by_user_id=user_id, clip_template=template)
        except CrosError as exc:
            control.send(refusal_line(exc))
            return
        control.send(_url_outcome(outcome))

    def _receive_photo(
        self,
        control: ControlPlane,
        photo: _Photo,
        message: dict[str, Any],
        *,
        chat_id: int,
        user_id: int,
    ) -> None:
        """Take a screenshot of a campaign page and read the campaign out of it.

        **Albums are held, not read one at a time.** Telegram sends a multi-page
        screenshot as several separate updates tied together by
        ``media_group_id``, and reading each on its own would create three
        campaigns out of one - each priced off a third of its terms. So a photo
        carrying a group id is buffered and the group is read once, at the end
        of the poll batch it arrived in (see :meth:`_flush_albums`).

        A lone photo is read immediately: there is nothing to wait for, and
        making the common case wait on a timer to serve the rarer one is the
        wrong trade.
        """
        group = message.get("media_group_id")
        caption = str(message.get("caption") or "").strip()

        if group:
            album = self._albums.setdefault(
                str(group), _Album(chat_id=chat_id, user_id=user_id, caption=caption)
            )
            album.photos.append(photo)
            if caption and not album.caption:
                # Telegram puts the caption on one item of the album, not
                # always the first.
                album.caption = caption
            return

        self._read_photos(control, (photo,), caption=caption, user_id=user_id)

    def _flush_albums(self) -> None:
        """Read every buffered album, once the batch that carried it is done.

        **The limitation, said out loud.** An album split across two
        ``getUpdates`` batches is read as two submissions. That is rare - a
        client sends an album's items together and they come back together -
        and the reply names how many screenshots were read, so an operator who
        sent four and is told three knows to resend rather than finding out
        from a campaign priced off half its terms.
        """
        pending, self._albums = self._albums, {}
        for album in pending.values():
            control = self._control_for(album.chat_id)
            try:
                self._read_photos(
                    control,
                    tuple(album.photos),
                    caption=album.caption,
                    user_id=album.user_id,
                )
            # Broad on purpose, like the poll loop: one album must not stop it.
            except Exception as exc:
                logger.error(
                    "telegram.album_failed",
                    error=str(exc),
                    error_type=type(exc).__name__,
                )

    def _read_photos(
        self,
        control: ControlPlane,
        photos: tuple[_Photo, ...],
        *,
        caption: str,
        user_id: int,
    ) -> None:
        """Download the pictures, transcribe them, and say what came back.

        The transcription is sent to the operator *before* the campaign card.
        It is what CROS believes the page says, it is what everything after
        this is priced off, and the only person who can tell whether it is
        right is the one who took the screenshot. Sending only the verdict
        would ask them to trust a reading they never saw.
        """
        too_big = [p for p in photos if p.size and p.size > MAX_UPLOAD_BYTES]
        if too_big:
            control.send(
                f"One of those images is {too_big[0].size // (1024 * 1024)} MB. Telegram only "
                f"lets a bot download up to {MAX_UPLOAD_BYTES // (1024 * 1024)} MB.\n"
                "Send it as a photo rather than as a file, or crop it."
            )
            return

        if len(photos) > MAX_IMAGES:
            control.send(
                f"That is {len(photos)} images. I read at most {MAX_IMAGES} as one campaign - "
                "send the campaign's pages, not the whole album."
            )
            return

        control.send(f"Reading {len(photos)} screenshot(s).")
        images: list[LLMImage] = []
        for photo in photos:
            try:
                data = self._api.download_file(photo.file_id)
            except (ProviderError, ProviderUnavailableError) as exc:
                control.send(refusal_line(exc))
                return
            images.append(LLMImage(data=data, media_type=photo.media_type))

        try:
            result = control.submit_screenshot(tuple(images), by_user_id=user_id, note=caption)
        except CrosError as exc:
            control.send(refusal_line(exc))
            return
        # **Broad, and it is the fix for a real silence.** The first real
        # screenshot raised a ValueError deep in cost accounting - not a
        # ``CrosError``, so it fell past the clause above, out to the poll
        # loop, which logged it and moved on. The operator saw "Reading 1
        # screenshot(s)." and then nothing, for ever, with no way to tell a
        # crash from a slow model. Anything that reaches here has already cost
        # money and the operator is already waiting; the one unacceptable
        # outcome is saying nothing.
        except Exception as exc:
            logger.error(
                "telegram.screenshot_failed",
                error=str(exc),
                error_type=type(exc).__name__,
                images=len(images),
            )
            control.send(
                "Something went wrong reading that, and it was not the picture: "
                f"{type(exc).__name__}. Nothing was ingested.\n"
                "The detail is in the control plane's log - this is a fault in CROS, "
                "not something you can fix by sending it again."
            )
            return

        transcription = str(result.get("transcription") or "")
        if not result.get("is_campaign"):
            spent = str(result.get("cost") or "")
            lines = [
                "That does not look like a campaign page, so I have not ingested it.",
                "Nothing is in the queue. Send the page with its terms on it - what it "
                "pays, for what, and by when.",
            ]
            if spent:
                # Said out loud because it is the operator's money and because
                # nothing else will say it: a read that produces no campaign
                # has nothing to book the spend against.
                lines.append(f"That read cost {spent} USD and bought nothing.")
            control.send("\n".join(lines))
            return

        control.send(f"This is what I read, from {len(photos)} screenshot(s):\n\n{transcription}")
        campaign_id = result.get("campaign_id")
        if not campaign_id:
            return
        if not result.get("created", True):
            control.send("I already have this campaign - here is where it got to.")
        control.present(uuid.UUID(str(campaign_id)), to_user_id=user_id)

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

    def _choose_template(self, control: ControlPlane, argument: str, *, user_id: int) -> None:
        """Say which template a campaign's clips are cut with.

        **The one decision standing between an accepted campaign and clips that
        appear by themselves.** Everything after it is automatic: the footage is
        transcribed, the moments are ranked, the best of them are joined and
        rendered, and the finished clip arrives in ``/clips``. But two templates
        are two different products - one carries an advertiser's watermark and
        the other does not - so cutting with either is a decision, and a machine
        that picked one would eventually publish a clip that breaks a brief.

        Named on the campaign rather than chosen per clip, because it is a fact
        about the deal and not about any one video. Stored in the campaign's
        ``extra`` rather than in a column of its own: it is a preference an
        operator sets and changes, not something CROS derives.

        With no template named it lists what there is, because "no template was
        chosen" is only actionable next to the names to choose from.
        """
        head, _, name = argument.strip().partition(" ")
        try:
            campaign_id = uuid.UUID(head)
        except ValueError:
            control.send(
                "Usage: /template <campaign-id> <name>\nRun it with no name to see what there is."
            )
            return
        control.send(control.choose_template(campaign_id, name.strip(), by_user_id=user_id))

    def _record_market(self, control: ControlPlane, argument: str, *, user_id: int) -> None:
        """Take the campaign's page numbers from the phone and re-price it.

        The command that closes the gap between "CROS knows how to judge a
        campaign" and "CROS judged this campaign": the inputs that decide it
        are on a web page the operator is looking at on the same device, and
        until this the only way to hand them over was a terminal.

        The reply is the verdict and the new price, not a receipt. Recording a
        number and saying nothing about what it changed is how a person stops
        recording numbers.
        """
        head, _, rest = argument.strip().partition(" ")
        try:
            campaign_id = uuid.UUID(head)
        except ValueError:
            control.send(
                "Usage: /market <campaign-id> <k=v ...>\n"
                "Example: /market 3f2a... approval=14 top=205 min=30000 pool=2000 spent=63\n\n"
                "approval is a percentage. top is the best submission the page shows - "
                "the single most informative number on it. min is the payout floor, "
                "which is routinely on the page and absent from the brief.\n"
                "The id is on the last line of each card."
            )
            return

        try:
            snapshot, note = _market_reading(rest.split())
        except ValueError as exc:
            control.send(str(exc))
            return

        try:
            reading = control.record_market(campaign_id, snapshot, note=note, by_user_id=user_id)
        except CrosError as exc:
            control.send(refusal_line(exc))
            return

        control.send(market_card(reading))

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
        stopped = control.stop_reading(domain=domain, reason=reason.strip(), by_user_id=user_id)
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
