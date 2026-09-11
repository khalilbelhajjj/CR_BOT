"""The poll loop's own decisions (SPEC 4, SPEC 49).

The dispatcher decides almost nothing - that is the point of it - but the few
things it does decide are the ones that go wrong at 2am: who gets an answer,
what happens to an update that raises, and whether a restart replays a day of
commands.

No database and no network: the control plane is a stand-in that records what
it was asked, and Telegram is a list of dicts.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from cros.control.service import PressOutcome, ReplyOutcome
from cros.core.control import CAMPAIGN_ENTITY, POST_ENTITY, ControlAction
from cros.core.errors import (
    ActionAlreadyConsumedError,
    CrosError,
    ProviderUnavailableError,
    UnauthorisedError,
)
from cros.core.services.kill_switch import KillSwitchState
from cros.core.services.sweep_report import SweepWorkReport
from cros.infrastructure.telegram.offsets import MemoryOffsetStore
from cros.infrastructure.telegram.updates import (
    FIRST_BACKOFF_S,
    MAX_BACKOFF_S,
    TelegramUpdates,
    _link_fields,
    _next_backoff,
    _positive_int,
)

pytestmark = pytest.mark.unit

OPERATOR = 111
STRANGER = 999
NOW = datetime(2026, 8, 16, 12, 0, tzinfo=UTC)


BRIEF_CAMPAIGN = uuid.UUID("01a03b00-0000-7000-8000-000000000001")
ASSET = uuid.UUID("01a03b00-0000-7000-8000-000000000002")


class StubControl:
    """Records what the dispatcher asked for and answers plausibly."""

    def __init__(
        self,
        *,
        press_error: CrosError | None = None,
        answers: bool = True,
        reply_error: CrosError | None = None,
        brief_error: CrosError | None = None,
        brief_created: bool = True,
        asset_state: str = "INDEXED",
        asset_error: str | None = None,
        is_campaign: bool = True,
    ) -> None:
        self.screenshots: list[tuple[tuple[Any, ...], str]] = []
        self._is_campaign = is_campaign
        self.sent: list[str] = []
        self.presented: list[uuid.UUID] = []
        self.killed: list[str] = []
        self.resumed: list[str] = []
        self.pressed: list[uuid.UUID] = []
        self.replies: list[tuple[int, str]] = []
        self.briefs: list[str] = []
        self.media: list[tuple[bytes, str, uuid.UUID | None]] = []
        self.sweep_days: list[int] = []
        self.drive_links: list[str] = []
        self.media_links: list[str] = []
        #: The template named beside each pasted link, or None.
        self.link_templates: list[str | None] = []
        self.templates: tuple[str, ...] = ("mw4", "vertical")
        self._press_error = press_error
        self._answers = answers
        self._reply_error = reply_error
        self._brief_error = brief_error
        self._brief_created = brief_created
        self._asset_state = asset_state
        self._asset_error = asset_error

    # --- what the dispatcher calls ---
    def authorise(self, user_id: int) -> None:
        if user_id != OPERATOR:
            raise UnauthorisedError("nope", user_id=str(user_id))

    def now(self) -> datetime:
        return NOW

    def send(self, text: str, buttons: Any = ()) -> Any:
        self.sent.append(text)
        return None

    def queue(self, *, limit: int = 5) -> list[Any]:
        return []

    def present(self, campaign_id: uuid.UUID, *, to_user_id: int | None = None) -> Any:
        self.presented.append(campaign_id)
        return None

    def submit_media(
        self,
        data: bytes,
        *,
        by_user_id: int,
        media_type: str = "video/mp4",
        note: str = "",
        campaign_id: uuid.UUID | None = None,
    ) -> dict[str, Any]:
        self.media.append((data, media_type, campaign_id))
        return {"asset_id": str(ASSET), "state": self._asset_state, "error": self._asset_error}

    def submit_brief(self, raw_brief: str, *, by_user_id: int) -> dict[str, Any]:
        if self._brief_error is not None:
            raise self._brief_error
        self.briefs.append(raw_brief)
        return {"campaign_id": str(BRIEF_CAMPAIGN), "created": self._brief_created}

    def submit_screenshot(
        self, images: tuple[Any, ...], *, by_user_id: int, note: str = ""
    ) -> dict[str, Any]:
        self.screenshots.append((images, note))
        if not self._is_campaign:
            return {
                "campaign_id": None,
                "created": False,
                "transcription": "[not a campaign page]",
                "is_campaign": False,
            }
        return {
            "campaign_id": str(BRIEF_CAMPAIGN),
            "created": self._brief_created,
            "transcription": "Pays $6 per 1,000 views. Minimum payout: 2,000 views.",
            "is_campaign": True,
        }

    def template_names(self) -> tuple[str, ...]:
        return self.templates

    def submit_url(
        self,
        link: str,
        *,
        by_user_id: int,
        campaign_id: Any = None,
        clip_template: str | None = None,
    ) -> dict[str, Any]:
        self.media_links.append(link)
        self.link_templates.append(clip_template)
        return {
            "asset_id": "3f1d0c8e-0000-4000-8000-000000000001",
            "media_type": "video/mp4",
            "state": self._asset_state,
            "error": self._asset_error,
        }

    def open_drive(self, link: str, *, by_user_id: int, campaign_id: Any = None) -> dict[str, Any]:
        self.drive_links.append(link)
        return {"brief": {}, "assets": [], "campaign_id": None}

    def status(self) -> Any:
        raise AssertionError("not used in these tests")

    def sweep_work(self, *, days: int = 7) -> Any:
        self.sweep_days.append(days)
        return SweepWorkReport(days=days, work=())

    def kill(self, *, reason: str, by_user_id: int) -> KillSwitchState:
        self.killed.append(reason)
        return KillSwitchState(active=True, reason=reason, actor=str(by_user_id))

    def resume(self, *, reason: str, by_user_id: int) -> KillSwitchState:
        self.resumed.append(reason)
        return KillSwitchState.inactive()

    def press(self, action_id: uuid.UUID, *, by_user_id: int) -> PressOutcome:
        self.authorise(by_user_id)
        if self._press_error is not None:
            raise self._press_error
        self.pressed.append(action_id)
        return PressOutcome(
            action=ControlAction.APPROVE,
            entity_type=CAMPAIGN_ENTITY,
            entity_id=uuid.uuid4(),
            applied=True,
            from_state="RECOMMENDED",
            to_state="MANUAL_JOIN_REQUIRED",
            message="Approve: a campaign\nRECOMMENDED -> MANUAL_JOIN_REQUIRED",
        )

    def reply(
        self, *, chat_id: int, message_id: int, text: str, by_user_id: int
    ) -> ReplyOutcome | None:
        self.authorise(by_user_id)
        if self._reply_error is not None:
            raise self._reply_error
        self.replies.append((message_id, text))
        if not self._answers:
            return None
        return ReplyOutcome(
            action=ControlAction.OBSERVE_VIEWS,
            entity_type=POST_ENTITY,
            entity_id=uuid.uuid4(),
            applied=True,
            spent=True,
            message="Record views: recorded 12,345",
        )


class StubApi:
    """Answers getUpdates from a script and records everything else."""

    def __init__(self, *batches: list[dict[str, Any]], file_bytes: bytes = b"") -> None:
        self._batches = list(batches)
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.downloaded: list[str] = []
        self._file_bytes = file_bytes

    def download_file(self, file_id: str) -> bytes:
        self.downloaded.append(file_id)
        return self._file_bytes

    def call(self, method: str, payload: dict[str, Any] | None = None) -> Any:
        self.calls.append((method, payload or {}))
        if method == "getUpdates":
            return self._batches.pop(0) if self._batches else []
        return {"ok": True}

    def answered(self) -> list[str]:
        return [
            str(payload.get("text", ""))
            for method, payload in self.calls
            if method == "answerCallbackQuery"
        ]


def _message(text: str, *, user_id: int = OPERATOR, update_id: int = 1) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "message": {"from": {"id": user_id}, "chat": {"id": 42}, "text": text},
    }


def _answer(
    text: str, *, replying_to: int = 500, user_id: int = OPERATOR, update_id: int = 1
) -> dict[str, Any]:
    """A message sent as a reply to another - what ``force_reply`` produces."""
    return {
        "update_id": update_id,
        "message": {
            "from": {"id": user_id},
            "chat": {"id": 42},
            "text": text,
            "reply_to_message": {"message_id": replying_to, "chat": {"id": 42}},
        },
    }


def _callback(data: str, *, user_id: int = OPERATOR, update_id: int = 1) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "callback_query": {
            "id": "cb-1",
            "from": {"id": user_id},
            "message": {"chat": {"id": 42}, "message_id": 500},
            "data": data,
        },
    }


def _updates(
    api: StubApi, control: StubControl, *, offsets: MemoryOffsetStore | None = None
) -> TelegramUpdates:
    return TelegramUpdates(
        api,  # type: ignore[arg-type]
        control_for=lambda _chat_id: control,  # type: ignore[arg-type,return-value]
        allowed_user_ids=frozenset({OPERATOR}),
        offsets=offsets or MemoryOffsetStore(),
    )


# =============================================================================
# Who gets an answer
# =============================================================================


def test_a_stranger_gets_no_reply_at_all() -> None:
    """Silence, not a refusal.

    A bot that answers an unlisted user confirms it exists and confirms which
    ids are wrong. One that says nothing is indistinguishable from one that is
    not there. The attempt is still audited inside ``authorise``, so this is
    silence to the stranger and not silence to the operator.
    """
    api, control = StubApi(), StubControl()
    _updates(api, control).handle(_message("/status", user_id=STRANGER))

    assert control.sent == []
    assert api.calls == []


def test_plain_conversation_is_ignored() -> None:
    api, control = StubApi(), StubControl()
    _updates(api, control).handle(_message("morning"))
    assert control.sent == []


def test_a_command_addressed_to_the_bot_in_a_group_still_works() -> None:
    """``/help@crosbot`` is what Telegram sends in a group chat."""
    api, control = StubApi(), StubControl()
    _updates(api, control).handle(_message("/help@crosbot"))
    assert control.sent and "control plane" in control.sent[0]


def test_an_unknown_command_says_so_rather_than_failing_silently() -> None:
    api, control = StubApi(), StubControl()
    _updates(api, control).handle(_message("/deploy"))
    assert "Unknown command" in control.sent[0]


# =============================================================================
# The switch
# =============================================================================


def test_kill_without_a_reason_does_not_throw_the_switch() -> None:
    """The reason is read later by whoever decides it is safe to release.

    "No reason recorded" is not something that person can act on, and the
    switch is not the place to be lenient about a missing sentence.
    """
    api, control = StubApi(), StubControl()
    _updates(api, control).handle(_message("/kill"))

    assert control.killed == []
    assert "Usage: /kill <reason>" in control.sent[0]


def test_kill_with_a_reason_throws_it_and_says_how_to_release() -> None:
    api, control = StubApi(), StubControl()
    _updates(api, control).handle(_message("/kill account looks compromised"))

    assert control.killed == ["account looks compromised"]
    assert "/resume" in control.sent[0]


def test_resume_also_demands_a_reason() -> None:
    api, control = StubApi(), StubControl()
    _updates(api, control).handle(_message("/resume"))
    assert control.resumed == []


# =============================================================================
# Buttons
# =============================================================================


def test_a_pressed_button_reaches_the_control_plane() -> None:
    api, control = StubApi(), StubControl()
    action_id = uuid.uuid4()
    _updates(api, control).handle(_callback(str(action_id)))

    assert control.pressed == [action_id]
    assert api.answered()  # the spinner is always cleared


def test_callback_data_that_is_not_one_of_ours_is_refused() -> None:
    """Either a button from an older build or somebody typing into the API.

    Neither is actionable, and neither should reach the control plane.
    """
    api, control = StubApi(), StubControl()
    _updates(api, control).handle(_callback("approve:campaign-7"))

    assert control.pressed == []
    assert "not one CROS issued" in api.answered()[0]


def test_a_stale_button_gets_a_sentence_rather_than_a_hung_spinner() -> None:
    """The one place a refusal is spoken aloud.

    Telegram spins a pressed button until something answers it. Leaving the
    operator's own UI hung is a worse trade than the little this discloses to
    somebody already in the chat.
    """
    api = StubApi()
    control = StubControl(press_error=ActionAlreadyConsumedError("used"))
    _updates(api, control).handle(_callback(str(uuid.uuid4())))

    assert "already been used" in api.answered()[0]


def test_a_stranger_pressing_a_button_is_told_only_that() -> None:
    api, control = StubApi(), StubControl()
    _updates(api, control).handle(_callback(str(uuid.uuid4()), user_id=STRANGER))

    assert control.pressed == []
    assert api.answered() == ["Not authorised."]


# =============================================================================
# The loop
# =============================================================================


def test_the_offset_advances_past_an_update_that_failed() -> None:
    """An update that raises once raises every time.

    A loop that only advanced on success would stop at the first poisoned
    message and take the control plane with it - and the failure is logged, so
    nothing is lost but the ability to reprocess something unprocessable.
    """

    class Exploding(StubControl):
        def send(self, text: str, buttons: Any = ()) -> Any:
            raise RuntimeError("boom")

    offsets = MemoryOffsetStore()
    api = StubApi([_message("/help", update_id=77)])
    _updates(api, Exploding(), offsets=offsets).poll_once()

    assert offsets.read() == 77


def test_the_next_poll_asks_for_everything_after_the_last_update() -> None:
    """Acknowledgement is the offset, and it must be exactly one past.

    Off by one in either direction is a bug with teeth: too low replays the
    last command, too high drops one.
    """
    offsets = MemoryOffsetStore(offset=0)
    api = StubApi([_message("/help", update_id=10)], [])
    updates = _updates(api, StubControl(), offsets=offsets)

    updates.poll_once()
    updates.poll_once()

    second_poll = [payload for method, payload in api.calls if method == "getUpdates"][1]
    assert second_poll["offset"] == 11


def test_only_messages_and_callbacks_are_requested() -> None:
    """Every other update type is a field an attacker in a shared chat picks."""
    api = StubApi([])
    _updates(api, StubControl()).poll_once()
    assert api.calls[0][1]["allowed_updates"] == ["message", "callback_query"]


def test_the_memory_offset_never_rewinds() -> None:
    offsets = MemoryOffsetStore()
    offsets.write(50)
    offsets.write(20)
    assert offsets.read() == 50


# =============================================================================
# /link argument parsing
# =============================================================================


def test_link_fields_map_onto_the_account_columns() -> None:
    fields = _link_fields(["niches=fitness", "country=FR", "followers=1240"])

    assert fields == {"niches": ("fitness",), "primary_country": "FR", "followers": 1240}


def test_several_niches_can_be_named_at_once() -> None:
    """A clipper's page is routinely gaming *and* crypto *and* finance, and a
    phone is exactly where somebody says so rather than opening a terminal."""
    fields = _link_fields(["niches=gaming, crypto ,finance"])

    assert fields == {"niches": ("gaming", "crypto", "finance")}


def test_an_unknown_link_field_is_refused_rather_than_dropped() -> None:
    """The failure that matters is silent: an operator types ``follower=1200``,
    the field is quietly discarded, and the channel goes on failing every brief
    that tests followers while the person who supplied the number waits."""
    with pytest.raises(ValueError, match="Unknown field"):
        _link_fields(["follower=1200"])


def test_a_count_that_is_not_a_number_is_refused() -> None:
    with pytest.raises(ValueError, match="whole number"):
        _link_fields(["followers=lots"])


@pytest.mark.parametrize("bad", ["niche", "niche=", "=fitness"])
def test_something_that_is_not_a_pair_is_refused(bad: str) -> None:
    with pytest.raises(ValueError):
        _link_fields([bad])


def test_no_optional_fields_is_not_an_error() -> None:
    """The two positional arguments are the whole requirement; a channel with
    nothing else known about it is a legitimate thing to link, and the card
    says which metrics are still missing."""
    assert _link_fields([]) == {}


# =============================================================================
# Answering a question
# =============================================================================


def test_a_reply_reaches_the_control_plane_with_the_message_it_answers() -> None:
    """The whole routing rule.

    Telegram says which message was replied to; the control plane knows which
    question was asked in it. Nothing here remembers what the chat was last
    talking about, which is the state there is no good way to keep right.
    """
    control = StubControl()
    api = StubApi([_answer("12345", replying_to=777)])

    _updates(api, control).poll_once()

    assert control.replies == [(777, "12345")]
    assert control.sent == ["Record views: recorded 12,345"]


def test_a_message_that_is_not_a_reply_and_not_a_command_is_ignored() -> None:
    """Unchanged by any of this: plain conversation gets no answer."""
    control = StubControl()
    api = StubApi([_message("just thinking out loud")])

    _updates(api, control).poll_once()

    assert control.replies == []
    assert control.sent == []


def test_a_reply_that_answers_nothing_falls_through_to_the_command() -> None:
    """Quoting an old card and typing /help means /help.

    A reply that matches no live question is not swallowed. Swallowing it would
    make an operator's command silently do nothing, which is the failure mode
    that teaches people to stop trusting a tool.
    """
    control = StubControl(answers=False)
    api = StubApi([_answer("/help", replying_to=500)])

    _updates(api, control).poll_once()

    assert control.replies == [(500, "/help")]
    assert control.sent and control.sent[0].startswith("CROS control plane.")


def test_a_reply_that_answers_nothing_and_is_not_a_command_says_nothing() -> None:
    """Silence, not a correction.

    Somebody replying to a card to make a remark is having a conversation. A bot
    that answered would be wrong far more often than it was right.
    """
    control = StubControl(answers=False)
    api = StubApi([_answer("nice one", replying_to=500)])

    _updates(api, control).poll_once()

    assert control.sent == []


def test_a_stranger_replying_gets_no_answer_at_all() -> None:
    """The same silence a stranger's command gets, and for the same reason."""
    control = StubControl()
    api = StubApi([_answer("12345", user_id=STRANGER)])

    _updates(api, control).poll_once()

    assert control.replies == []
    assert control.sent == []


def test_a_refused_answer_is_explained_rather_than_raised() -> None:
    """A refusal is an ordinary event on this path.

    The post moved on, or the question expired; either way the operator is owed
    a sentence, and the poll loop is owed no exception.
    """
    control = StubControl(reply_error=ActionAlreadyConsumedError("already used"))
    api = StubApi([_answer("12345")])

    _updates(api, control).poll_once()

    assert control.sent and "already been used" in control.sent[0]


# =============================================================================
# Handing over a brief
# =============================================================================
#
# The gap these cover was the plainest one in the system: briefs could arrive
# from a mailbox or a Drive folder, and the operator could not hand one over at
# all. "Here is a campaign, go" - the most obvious thing a person wants from
# this - had no command.


def test_a_pasted_brief_becomes_a_campaign_and_a_card() -> None:
    control = StubControl()
    api = StubApi([_message("/brief We pay $2 per 1000 views on Shorts.")])

    _updates(api, control).poll_once()

    assert control.briefs == ["We pay $2 per 1000 views on Shorts."]
    assert control.presented == [BRIEF_CAMPAIGN]


def test_the_whole_message_is_the_brief_newlines_and_all() -> None:
    """A brief is a paragraph, not a word.

    Everything after the command is the brief - the command parser must not
    stop at the first line, or a multi-line campaign arrives as its title.
    """
    body = "Clipping campaign\nWe pay $2 per 1000 views.\nVertical only."
    control = StubControl()
    api = StubApi([_message(f"/brief {body}")])

    _updates(api, control).poll_once()

    assert control.briefs == [body]


def test_brief_with_no_text_explains_itself_rather_than_ingesting_nothing() -> None:
    control = StubControl()
    api = StubApi([_message("/brief")])

    _updates(api, control).poll_once()

    assert control.briefs == []
    assert control.presented == []
    assert any("Usage: /brief" in line for line in control.sent)


def test_a_refused_brief_is_reported_and_creates_nothing() -> None:
    control = StubControl(brief_error=CrosError("An empty brief is not a campaign"))
    api = StubApi([_message("/brief   ")])

    _updates(api, control).poll_once()

    assert control.presented == []


def test_the_same_brief_twice_says_so_and_still_shows_where_it_got_to() -> None:
    """Duplicate submission is a normal outcome, not an error.

    The operator gets the campaign either way - being told "already known" and
    then shown nothing would leave them wondering whether it worked.
    """
    control = StubControl(brief_created=False)
    api = StubApi([_message("/brief the same words as before")])

    _updates(api, control).poll_once()

    assert control.presented == [BRIEF_CAMPAIGN]
    assert any("already have this exact brief" in line for line in control.sent)


def test_a_stranger_cannot_put_a_campaign_into_the_system() -> None:
    """Submitting is a decision like any other, and the allowlist covers it."""
    control = StubControl()
    api = StubApi([_message("/brief we pay well", user_id=999)])

    _updates(api, control).poll_once()

    assert control.briefs == []
    assert control.sent == []


# =============================================================================
# Sending a video
# =============================================================================
#
# The last hole in the loop: a campaign could be handed over and approved, and
# then there was no way to give CROS anything to cut. Media only entered from
# the terminal.


def _video_message(
    *,
    file_id: str = "BAADvideo",
    size: int = 2 * 1024 * 1024,
    caption: str | None = None,
    kind: str = "video",
    mime: str = "video/mp4",
    user_id: int = OPERATOR,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"file_id": file_id, "file_size": size, "mime_type": mime}
    message: dict[str, Any] = {"from": {"id": user_id}, "chat": {"id": 42}, kind: payload}
    if caption is not None:
        message["caption"] = caption
    return {"update_id": 1, "message": message}


def test_a_sent_video_is_downloaded_and_stored() -> None:
    control = StubControl()
    api = StubApi([_video_message()], file_bytes=b"an mp4")

    _updates(api, control).poll_once()

    assert control.media and control.media[0][0] == b"an mp4"
    assert api.downloaded == ["BAADvideo"]


def test_a_video_sent_as_a_file_still_counts() -> None:
    """Telegram calls it a document when the operator ticks 'send as file' -
    which is what somebody does to avoid re-compression, so refusing it would
    refuse the best-quality path."""
    control = StubControl()
    api = StubApi([_video_message(kind="document")], file_bytes=b"mp4")

    _updates(api, control).poll_once()

    assert len(control.media) == 1


def test_a_document_that_is_not_a_video_is_ignored() -> None:
    control = StubControl()
    api = StubApi([_video_message(kind="document", mime="application/pdf")], file_bytes=b"%PDF")

    _updates(api, control).poll_once()

    assert control.media == []
    assert control.sent == []


def test_a_video_too_large_to_fetch_says_the_number_before_downloading() -> None:
    """The size is on the message, so refusing after the download would spend
    somebody's connection to learn what was already known."""
    control = StubControl()
    api = StubApi([_video_message(size=40 * 1024 * 1024)], file_bytes=b"x")

    _updates(api, control).poll_once()

    assert control.media == []
    assert api.downloaded == []
    assert any("40 MB" in line for line in control.sent)


def test_a_caption_that_is_a_campaign_id_attaches_the_asset() -> None:
    control = StubControl()
    api = StubApi([_video_message(caption=str(BRIEF_CAMPAIGN))], file_bytes=b"mp4")

    _updates(api, control).poll_once()

    assert control.media[0][2] == BRIEF_CAMPAIGN


def test_a_caption_that_is_not_an_id_is_not_an_error() -> None:
    """People caption videos. Treating prose as a malformed id would refuse a
    perfectly ordinary upload."""
    control = StubControl()
    api = StubApi([_video_message(caption="the good bit")], file_bytes=b"mp4")

    _updates(api, control).poll_once()

    assert control.media and control.media[0][2] is None


def test_an_indexed_asset_says_what_to_do_next() -> None:
    control = StubControl(asset_state="INDEXED")
    api = StubApi([_video_message()], file_bytes=b"mp4")

    _updates(api, control).poll_once()

    assert any("ready to cut" in line for line in control.sent)


def test_a_walk_that_stopped_names_the_reason_rather_than_erroring() -> None:
    """Storage succeeded. The card must not read as a failure just because
    transcription lives on the operator's machine and not in the container."""
    control = StubControl(asset_state="STORED", asset_error="faster-whisper is not installed")
    api = StubApi([_video_message()], file_bytes=b"mp4")

    _updates(api, control).poll_once()

    blob = "\n".join(control.sent)
    assert "Stored" in blob
    assert "cli.assets --advance" in blob


def test_a_stranger_cannot_upload() -> None:
    control = StubControl()
    api = StubApi([_video_message(user_id=999)], file_bytes=b"mp4")

    _updates(api, control).poll_once()

    assert control.media == []
    assert control.sent == []


# =============================================================================
# The poll loop, which ran twenty hours without waiting
# =============================================================================


class FailingApi:
    """Refuses ``getUpdates`` a set number of times, then answers empty."""

    def __init__(self, failures: int) -> None:
        self._left = failures
        self.attempts = 0

    def call(self, method: str, payload: dict[str, Any] | None = None) -> Any:
        self.attempts += 1
        if self._left > 0:
            self._left -= 1
            raise ProviderUnavailableError("Telegram request failed", method=method)
        return []


class Stopper:
    """Stops the loop after a fixed number of turns, so it can be run at all."""

    def __init__(self, turns: int) -> None:
        self._left = turns

    def __call__(self) -> bool:
        if self._left <= 0:
            return True
        self._left -= 1
        return False


def _loop(api: object, sleeps: list[float]) -> TelegramUpdates:
    return TelegramUpdates(
        api,  # type: ignore[arg-type]
        control_for=lambda _chat_id: None,  # type: ignore[arg-type,return-value]
        allowed_user_ids=frozenset({OPERATOR}),
        offsets=MemoryOffsetStore(),
        sleep=sleeps.append,
    )


def test_the_backoff_ladder_doubles_to_a_ceiling() -> None:
    """Pure, so the shape is checkable without waiting for it."""
    waits: list[float] = []
    current = 0.0
    for _ in range(10):
        current = _next_backoff(current)
        waits.append(current)

    assert waits[0] == FIRST_BACKOFF_S
    assert waits[1] == FIRST_BACKOFF_S * 2
    assert max(waits) == MAX_BACKOFF_S
    assert waits[-1] == MAX_BACKOFF_S


def test_a_failing_poll_waits_before_retrying() -> None:
    """The defect this exists for.

    Telegram was unreachable from the control container for about twenty hours
    and the loop retried immediately every time - 21,539 attempts, roughly
    eighteen a minute. The outage was not the fault; reconnecting that hard at
    a service that is refusing you is how a client earns a rate limit it then
    cannot tell apart from the original problem.
    """
    api = FailingApi(failures=3)
    sleeps: list[float] = []

    _loop(api, sleeps).run_forever(should_stop=Stopper(4))

    assert sleeps == [1.0, 2.0, 4.0], "each failure should wait longer than the last"


def test_a_recovered_poll_forgets_the_backoff() -> None:
    """A blip must not leave the loop crawling once Telegram is back."""
    api = FailingApi(failures=2)
    sleeps: list[float] = []

    _loop(api, sleeps).run_forever(should_stop=Stopper(5))

    # Two failures waited; the successes after them waited not at all.
    assert sleeps == [1.0, 2.0]


def test_a_healthy_poll_never_sleeps() -> None:
    """``getUpdates`` long-polls on Telegram's side. A loop that also slept
    would add its own latency to every command the operator sends."""
    sleeps: list[float] = []

    _loop(FailingApi(failures=0), sleeps).run_forever(should_stop=Stopper(3))

    assert sleeps == []


# =============================================================================
# /sweep - the automation's own record, on a phone
# =============================================================================


class TestTheSweepWindow:
    """A day count typed on a phone, and what a bad one costs.

    Nothing here is a safety limit - the query is indexed either way. The
    judgement is that a typo should cost an operator nothing: answering "7d"
    with a refusal card is a round trip that teaches them what they already
    know.
    """

    @pytest.mark.parametrize("argument", ["", "  ", "7d", "week", "-3", "3.5", "0"])
    def test_anything_that_is_not_a_day_count_falls_back(self, argument: str) -> None:
        assert _positive_int(argument) is None

    @pytest.mark.parametrize(("argument", "days"), [("1", 1), ("30", 30), (" 14 ", 14)])
    def test_a_day_count_is_taken_as_written(self, argument: str, days: int) -> None:
        assert _positive_int(argument) == days

    def test_a_window_nobody_would_read_is_refused_into_the_default(self) -> None:
        """A year of sweep history on a phone is a report nobody scrolls to the
        end of, which is the same as no report."""
        assert _positive_int("365") is None


def test_sweep_defaults_to_a_week() -> None:
    control = StubControl()
    api = StubApi([_message("/sweep")])

    _updates(api, control).poll_once()

    assert control.sweep_days == [7]
    assert control.sent


def test_sweep_takes_the_window_it_was_given() -> None:
    control = StubControl()
    api = StubApi([_message("/sweep 3")])

    _updates(api, control).poll_once()

    assert control.sweep_days == [3]


def test_a_mistyped_window_still_answers() -> None:
    """The cheapest possible handling of a typo: a week, and no lecture."""
    control = StubControl()
    api = StubApi([_message("/sweep last week")])

    _updates(api, control).poll_once()

    assert control.sweep_days == [7]


def test_a_stranger_cannot_read_the_sweep_record() -> None:
    """Read-only is still the operator's business: it names their campaigns."""
    control = StubControl()
    api = StubApi([_message("/sweep", user_id=STRANGER)])

    _updates(api, control).poll_once()

    assert control.sweep_days == []


# =============================================================================
# Screenshots: the way a campaign is actually looked at
# =============================================================================


def _photo_message(
    *,
    user_id: int = OPERATOR,
    update_id: int = 1,
    group: str | None = None,
    caption: str = "",
    sizes: tuple[int, ...] = (900, 40_000),
) -> dict[str, Any]:
    """A Telegram photo message, with its several sizes of one picture."""
    message: dict[str, Any] = {
        "from": {"id": user_id},
        "chat": {"id": 42},
        "photo": [
            {"file_id": f"file-{update_id}-{index}", "file_size": size, "width": size // 100}
            for index, size in enumerate(sizes)
        ],
    }
    if group:
        message["media_group_id"] = group
    if caption:
        message["caption"] = caption
    return {"update_id": update_id, "message": message}


def test_a_screenshot_is_read_as_a_campaign() -> None:
    control = StubControl()
    api = StubApi([_photo_message()], file_bytes=b"jpeg-bytes")

    _updates(api, control).poll_once()

    assert len(control.screenshots) == 1
    images, _note = control.screenshots[0]
    assert len(images) == 1
    assert control.presented == [BRIEF_CAMPAIGN]


def test_the_largest_size_is_the_one_read() -> None:
    """The smaller entries are thumbnails, and a model asked to read a
    90-pixel-wide campaign page transcribes numbers that are not there."""
    control = StubControl()
    api = StubApi([_photo_message(sizes=(900, 12_000, 400_000))], file_bytes=b"jpeg")

    _updates(api, control).poll_once()

    assert api.downloaded == ["file-1-2"]


def test_the_transcription_is_shown_before_the_verdict() -> None:
    """Only the person who took the screenshot can tell whether CROS read it
    right, and they cannot if they never see the reading."""
    control = StubControl()
    api = StubApi([_photo_message()], file_bytes=b"jpeg")

    _updates(api, control).poll_once()

    assert any("Minimum payout: 2,000 views" in message for message in control.sent)


def test_a_caption_is_kept_as_the_operators_note() -> None:
    control = StubControl()
    api = StubApi([_photo_message(caption="expires tonight")], file_bytes=b"jpeg")

    _updates(api, control).poll_once()

    assert control.screenshots[0][1] == "expires tonight"


def test_a_picture_that_is_not_a_campaign_ingests_nothing() -> None:
    control = StubControl(is_campaign=False)
    api = StubApi([_photo_message()], file_bytes=b"jpeg")

    _updates(api, control).poll_once()

    assert control.presented == []
    assert any("not look like a campaign page" in message for message in control.sent)


def test_a_stranger_cannot_send_a_screenshot() -> None:
    control = StubControl()
    api = StubApi([_photo_message(user_id=STRANGER)], file_bytes=b"jpeg")

    _updates(api, control).poll_once()

    assert control.screenshots == []
    assert api.downloaded == []


def test_an_oversized_image_is_refused_before_it_is_downloaded() -> None:
    """Telegram reports the size on the message; spending somebody's
    connection to learn what it already said is the wrong order."""
    control = StubControl()
    api = StubApi([_photo_message(sizes=(900, 40 * 1024 * 1024))], file_bytes=b"jpeg")

    _updates(api, control).poll_once()

    assert api.downloaded == []
    assert control.screenshots == []
    assert any("MB" in message for message in control.sent)


class TestAnAlbumIsOneCampaign:
    """Three screenshots of one page must not become three campaigns.

    Each would be priced off a third of its terms - a payout table with no
    threshold, a threshold with no rate - which is worse than not reading them
    at all, because each one looks like a complete campaign.
    """

    def test_an_album_is_read_once_with_every_page(self) -> None:
        control = StubControl()
        api = StubApi(
            [
                _photo_message(update_id=1, group="album-1"),
                _photo_message(update_id=2, group="album-1"),
                _photo_message(update_id=3, group="album-1"),
            ],
            file_bytes=b"jpeg",
        )

        _updates(api, control).poll_once()

        assert len(control.screenshots) == 1
        images, _note = control.screenshots[0]
        assert len(images) == 3
        assert control.presented == [BRIEF_CAMPAIGN]

    def test_a_caption_on_any_page_of_the_album_is_kept(self) -> None:
        """Telegram puts the caption on one item, not always the first."""
        control = StubControl()
        api = StubApi(
            [
                _photo_message(update_id=1, group="album-2"),
                _photo_message(update_id=2, group="album-2", caption="second batch"),
            ],
            file_bytes=b"jpeg",
        )

        _updates(api, control).poll_once()

        assert control.screenshots[0][1] == "second batch"

    def test_two_albums_in_one_batch_are_two_campaigns(self) -> None:
        control = StubControl()
        api = StubApi(
            [
                _photo_message(update_id=1, group="album-a"),
                _photo_message(update_id=2, group="album-b"),
            ],
            file_bytes=b"jpeg",
        )

        _updates(api, control).poll_once()

        assert len(control.screenshots) == 2

    def test_the_reply_names_how_many_it_read(self) -> None:
        """The mitigation for an album split across two poll batches: an
        operator who sent four and is told three knows to resend."""
        control = StubControl()
        api = StubApi(
            [
                _photo_message(update_id=1, group="album-3"),
                _photo_message(update_id=2, group="album-3"),
            ],
            file_bytes=b"jpeg",
        )

        _updates(api, control).poll_once()

        assert any("2 screenshot(s)" in message for message in control.sent)

    def test_nothing_is_held_after_the_batch(self) -> None:
        """A half-read campaign waking up hours later with no context is worse
        than a resend."""
        control = StubControl()
        api = StubApi([_photo_message(group="album-4")], file_bytes=b"jpeg")
        updates = _updates(api, control)

        updates.poll_once()

        assert updates._albums == {}


# =============================================================================
# A pasted link is an instruction
# =============================================================================


def _link_message(text: str, *, user_id: int = OPERATOR, update_id: int = 1) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "message": {"from": {"id": user_id}, "chat": {"id": 42}, "text": text},
    }


class TestALinkOnItsOwn:
    """The operator sent a Drive document and got nothing back.

    The no-slash rule is right for somebody talking in the chat and wrong for
    the one message the system exists to read. They had no way to tell
    "ignored" from "broken".
    """

    def test_a_drive_link_is_taken_as_drive(self) -> None:
        control = StubControl()
        api = StubApi([_link_message("https://docs.google.com/document/d/abc123/edit")])

        _updates(api, control).poll_once()

        assert control.drive_links == ["https://docs.google.com/document/d/abc123/edit"]

    def test_a_drive_link_with_a_word_beside_it_still_counts(self) -> None:
        control = StubControl()
        api = StubApi([_link_message("https://drive.google.com/file/d/xyz/view regarde ca")])

        _updates(api, control).poll_once()

        assert control.drive_links == ["https://drive.google.com/file/d/xyz/view"]

    def test_a_link_cros_may_not_fetch_is_answered_not_dropped(self) -> None:
        """Reading a page needs the platform's written consent. Fetching it
        because somebody pasted it would route around that - but silence is
        still the wrong way to say so."""
        control = StubControl()
        api = StubApi([_link_message("https://whop.com/c/boxer-ai")])

        _updates(api, control).poll_once()

        assert control.drive_links == []
        assert any("screenshot" in message for message in control.sent)

    def test_a_sentence_that_happens_to_contain_a_link_is_still_ignored(self) -> None:
        """Otherwise the bot becomes chatty in exactly the way the no-slash
        rule exists to prevent."""
        control = StubControl()
        api = StubApi(
            [
                _link_message(
                    "i found this brief yesterday evening https://x.test/a have a look "
                    "when you get a minute please"
                )
            ]
        )

        _updates(api, control).poll_once()

        assert control.sent == []

    def test_two_links_are_not_a_command(self) -> None:
        control = StubControl()
        api = StubApi([_link_message("https://a.test/x https://b.test/y")])

        _updates(api, control).poll_once()

        assert control.sent == []

    def test_a_stranger_pasting_a_link_gets_nothing(self) -> None:
        control = StubControl()
        api = StubApi(
            [_link_message("https://docs.google.com/document/d/a/edit", user_id=STRANGER)]
        )

        _updates(api, control).poll_once()

        assert control.drive_links == []
        assert control.sent == []

    def test_an_ordinary_message_is_still_ignored(self) -> None:
        control = StubControl()
        api = StubApi([_link_message("morning")])

        _updates(api, control).poll_once()

        assert control.sent == []


class TestALinkWithoutItsScheme:
    """The shape of the paste that still produced silence.

    Telegram linkifies `docs.google.com/...` exactly as it does the `https://`
    form - same blue, same underline - so nothing on screen tells the operator
    which one they sent. The first fix only matched the second, which left the
    original failure reachable through a door it had not closed.
    """

    def test_a_scheme_less_drive_link_is_taken_as_drive(self) -> None:
        control = StubControl()
        api = StubApi([_link_message("docs.google.com/document/d/abc123/edit")])

        _updates(api, control).poll_once()

        assert control.drive_links == ["https://docs.google.com/document/d/abc123/edit"]

    def test_a_www_drive_link_is_taken_as_drive(self) -> None:
        control = StubControl()
        api = StubApi([_link_message("www.drive.google.com/file/d/xyz/view")])

        _updates(api, control).poll_once()

        assert control.drive_links == ["https://www.drive.google.com/file/d/xyz/view"]

    def test_the_host_is_read_case_insensitively(self) -> None:
        control = StubControl()
        api = StubApi([_link_message("HTTPS://DOCS.GOOGLE.COM/document/d/abc/edit")])

        _updates(api, control).poll_once()

        assert control.drive_links == ["HTTPS://DOCS.GOOGLE.COM/document/d/abc/edit"]

    def test_a_sentence_full_stop_is_not_part_of_the_link(self) -> None:
        """Google 404s the trailing dot, and the operator cannot see it."""
        control = StubControl()
        api = StubApi([_link_message("regarde ca https://docs.google.com/document/d/abc/edit.")])

        _updates(api, control).poll_once()

        assert control.drive_links == ["https://docs.google.com/document/d/abc/edit"]

    def test_a_link_wrapped_in_brackets_is_unwrapped(self) -> None:
        control = StubControl()
        api = StubApi([_link_message("(https://docs.google.com/document/d/abc/edit)")])

        _updates(api, control).poll_once()

        assert control.drive_links == ["https://docs.google.com/document/d/abc/edit"]

    def test_the_same_link_pasted_twice_is_one_instruction(self) -> None:
        """It was two matches, so it was neither one link nor none, so it was
        silence - for a message that could not be clearer about what it wants."""
        control = StubControl()
        link = "https://docs.google.com/document/d/abc/edit"
        api = StubApi([_link_message(f"{link} {link}")])

        _updates(api, control).poll_once()

        assert control.drive_links == [link]


class TestWhatIsStillNotALink:
    """The cost of matching a scheme-less host is prose shaped like one.

    Requiring a port or a path after a bare `host.tld` is what keeps these out,
    and each of them is a message the bot would otherwise have answered.
    """

    def test_a_word_with_a_full_stop_is_not_a_host(self) -> None:
        control = StubControl()
        api = StubApi([_link_message("ok.merci")])

        _updates(api, control).poll_once()

        assert control.sent == []
        assert control.drive_links == []

    def test_a_filename_is_not_a_host(self) -> None:
        control = StubControl()
        api = StubApi([_link_message("clip.mp4")])

        _updates(api, control).poll_once()

        assert control.sent == []

    def test_a_decimal_is_not_a_host(self) -> None:
        control = StubControl()
        api = StubApi([_link_message("le cpm est a 2.50 euros")])

        _updates(api, control).poll_once()

        assert control.sent == []

    def test_an_email_address_is_not_a_link(self) -> None:
        control = StubControl()
        api = StubApi([_link_message("khalil@polytechnicien.tn")])

        _updates(api, control).poll_once()

        assert control.sent == []


class TestSeveralDriveLinks:
    """Two documents pasted at once used to get nothing back.

    Answered rather than read: reading N documents off one message multiplies
    a spend by a number nobody typed.
    """

    def test_two_drive_links_are_answered_not_dropped(self) -> None:
        control = StubControl()
        api = StubApi(
            [
                _link_message(
                    "https://docs.google.com/document/d/one/edit "
                    "https://docs.google.com/document/d/two/edit"
                )
            ]
        )

        _updates(api, control).poll_once()

        assert control.drive_links == []
        assert any("one at a time" in message for message in control.sent)

    def test_both_links_are_named_back(self) -> None:
        control = StubControl()
        api = StubApi(
            [
                _link_message(
                    "https://docs.google.com/document/d/one/edit "
                    "https://drive.google.com/file/d/two/view"
                )
            ]
        )

        _updates(api, control).poll_once()

        sent = "\n".join(control.sent)
        assert "d/one/edit" in sent
        assert "d/two/view" in sent

    def test_a_paragraph_carrying_two_drive_links_is_still_ignored(self) -> None:
        control = StubControl()
        api = StubApi(
            [
                _link_message(
                    "j ai trouve ces deux briefs hier soir "
                    "https://docs.google.com/document/d/one/edit et aussi "
                    "https://docs.google.com/document/d/two/edit regarde quand tu peux"
                )
            ]
        )

        _updates(api, control).poll_once()

        assert control.sent == []

    def test_a_stranger_pasting_two_links_gets_nothing(self) -> None:
        control = StubControl()
        api = StubApi(
            [
                _link_message(
                    "https://docs.google.com/document/d/one/edit "
                    "https://docs.google.com/document/d/two/edit",
                    user_id=STRANGER,
                )
            ]
        )

        _updates(api, control).poll_once()

        assert control.sent == []
        assert control.drive_links == []


class TestFootageThatIsNotInDrive:
    """A campaign whose material lives anywhere else.

    The one that prompted this keeps its footage on a review platform and
    forbids using any other source, so "paste a Drive link" was not a workflow
    the operator could follow - and the only answer CROS had for the link they
    did have was that it could not read the page.
    """

    def test_a_pasted_video_url_is_fetched(self) -> None:
        control = StubControl()
        api = StubApi([_link_message("https://cdn.example.com/footage/raid.mp4")])

        _updates(api, control).poll_once()

        assert control.media_links == ["https://cdn.example.com/footage/raid.mp4"]

    def test_a_word_beside_the_link_is_the_template_to_cut_it_with(self) -> None:
        """The one decision between handing over footage and getting clips.

        Requiring a campaign id for it would mean holding a UUID in your head
        to paste a video, which nobody does from a phone.
        """
        control = StubControl()
        api = StubApi([_link_message("https://cdn.example.com/footage/raid.mp4 mw4")])

        _updates(api, control).poll_once()

        assert control.media_links == ["https://cdn.example.com/footage/raid.mp4"]
        assert control.link_templates == ["mw4"]

    def test_a_word_that_names_no_template_is_a_note(self) -> None:
        """People write things next to links. Losing an upload over a caption
        would be a worse trade than cutting it with nothing chosen."""
        control = StubControl()
        api = StubApi([_link_message("https://cdn.example.com/footage/raid.mp4 best round yet")])

        _updates(api, control).poll_once()

        assert control.media_links == ["https://cdn.example.com/footage/raid.mp4"]
        assert control.link_templates == [None]

    def test_a_scheme_less_video_url_is_fetched_too(self) -> None:
        control = StubControl()
        api = StubApi([_link_message("cdn.example.com/footage/raid.mov")])

        _updates(api, control).poll_once()

        assert control.media_links == ["https://cdn.example.com/footage/raid.mov"]

    def test_a_query_string_does_not_hide_the_extension(self) -> None:
        """A signed download link carries its signature in the query."""
        control = StubControl()
        api = StubApi([_link_message("https://cdn.example.com/a.mp4?sig=abc&expires=1")])

        _updates(api, control).poll_once()

        assert control.media_links == ["https://cdn.example.com/a.mp4?sig=abc&expires=1"]

    def test_the_operator_is_told_what_is_left_to_do(self) -> None:
        control = StubControl(asset_state="STORED")
        api = StubApi([_link_message("https://cdn.example.com/raid.mp4")])

        _updates(api, control).poll_once()

        assert any("cli.assets --advance" in message for message in control.sent)

    def test_a_page_is_still_refused_without_being_fetched(self) -> None:
        """Reading a page needs the platform's written consent. Unchanged."""
        control = StubControl()
        api = StubApi([_link_message("https://app.mediasilo.com/review/6a88a6c1")])

        _updates(api, control).poll_once()

        assert control.media_links == []
        assert any("screenshot" in message for message in control.sent)

    def test_a_drive_link_still_goes_to_drive(self) -> None:
        control = StubControl()
        api = StubApi([_link_message("https://docs.google.com/document/d/abc/edit")])

        _updates(api, control).poll_once()

        assert control.media_links == []
        assert control.drive_links == ["https://docs.google.com/document/d/abc/edit"]
