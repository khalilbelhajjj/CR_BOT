"""What the operator actually reads (SPEC 4, SPEC 46).

The renderer is where the engine's carefulness either survives or is undone.
The engine computes a break-even threshold and refuses to call it a forecast;
if the card says "1,167 views" with no further words, the operator reads a
prediction and the whole discipline was for nothing. So these tests assert on
the wording, not only on the numbers.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import ClassVar

import pytest

from cros.control.render import (
    attention_card,
    broken_card,
    campaign_card,
    clip_card,
    clip_queue_summary,
    credits_card,
    expected_value_line,
    live_queue_summary,
    post_card,
    prepared_lines,
    queue_summary,
    refusal_line,
    score_lines,
    sources_card,
    status_card,
    sweep_card,
    unparsed_clause_messages,
    waiting_card,
)
from cros.control.views import CampaignView, ClipPage, ClipView, PostView, StatusView
from cros.core.attention import (
    NOTHING_BROKEN,
    NOTHING_WAITING,
    Attention,
    Broken,
    Bucket,
    Waiting,
)
from cros.core.domain.enums import (
    CampaignState,
    ClipState,
    ConfidenceLevel,
    ContentType,
    Remedy,
    SaturationLevel,
    ScoreVerdict,
)
from cros.core.domain.rules_spec import PayoutModel
from cros.core.economics.models import CampaignScore, ScoreFactor, ScoreImpact
from cros.core.economics.runway import ProviderRunway, Runway
from cros.core.errors import (
    ActionAlreadyConsumedError,
    ActionExpiredError,
    ActionStateMismatchError,
    CrosError,
    KillSwitchActiveError,
)
from cros.core.ports.usage import Money
from cros.core.services.kill_switch import KillSwitchState

pytestmark = pytest.mark.unit

NOW = datetime(2026, 8, 16, 12, 0, tzinfo=UTC)


def _score(
    *,
    verdict: ScoreVerdict = ScoreVerdict.VIABLE,
    cost: str | None = "0.42",
    break_even: int | None = 1167,
    brief_minimum: int | None = None,
    capacity: int | None = 18,
    expected_value: str | None = None,
    factors: tuple[ScoreFactor, ...] = (),
) -> CampaignScore:
    return CampaignScore(
        verdict=verdict,
        content_type=ContentType.CREATIVE_CLIP,
        payout_model=PayoutModel.PER_THOUSAND_VIEWS,
        currency="USD",
        cost_per_clip=None if cost is None else Money(Decimal(cost), "USD"),
        revenue_per_unit=Money(Decimal("2.00"), "USD"),
        margin_per_unit=None,
        break_even_views=break_even,
        brief_minimum_views=brief_minimum,
        capacity_posts=capacity,
        saturation=SaturationLevel.UNKNOWN,
        confidence=ConfidenceLevel.NO_DATA,
        observation_count=0,
        expected_value=None if expected_value is None else Money(Decimal(expected_value), "USD"),
        factors=factors,
        policy_version="test+000000000000",
        scored_at=NOW,
    )


def _view(**overrides: object) -> CampaignView:
    defaults: dict[str, object] = {
        "campaign_id": uuid.UUID("0192f2a0-0000-7000-8000-000000000001"),
        "title": "Summer skincare UGC",
        "state": CampaignState.RECOMMENDED,
        "advertiser": "GlowLabs",
        "score": _score(),
        "ends_at": NOW + timedelta(days=12),
    }
    defaults.update(overrides)
    return CampaignView(**defaults)  # type: ignore[arg-type]


# =============================================================================
# The same clauses again, on the card that publishes
# =============================================================================


def _prepared(**overrides: object) -> dict[str, object]:
    package: dict[str, object] = {
        "post_id": "0192f2a0-0000-7000-8000-0000000000aa",
        "platform": "youtube",
        "media_url": "https://example.test/clip.mp4",
        "caption": "Paid partnership with Acme.",
        "instructions": ["1. Download it.", "2. Post it."],
        "unenforced_clauses": [],
    }
    package.update(overrides)
    return package


def test_a_package_with_nothing_unenforced_says_nothing_about_it() -> None:
    card = "\n".join(prepared_lines(_prepared()))
    assert "does not do" not in card


def test_the_obligations_are_on_the_card_that_publishes() -> None:
    """Read at approval, days ago, on another screen. This is where they act."""
    card = "\n".join(
        prepared_lines(
            _prepared(
                unenforced_clauses=[
                    "MUST add link in bio: https://example.test/r?ref=AF1",
                    "PINNED COMMENT - required for payout above 100K views",
                ]
            )
        )
    )
    assert "2 thing(s) this brief requires that CROS does not do" in card
    assert "MUST add link in bio" in card
    assert "PINNED COMMENT" in card


def test_the_obligations_come_before_the_instruction_to_press() -> None:
    """A line after "press the button" is a line nobody reads before pressing."""
    lines = prepared_lines(_prepared(unenforced_clauses=["MUST pin a comment"]))
    assert lines.index("- MUST pin a comment") < lines.index(
        "When it is up, press the button on the card below."
    )


def test_what_does_not_fit_is_counted_and_its_terminal_named() -> None:
    """One button, one message, so this card cannot split - but it must not end
    early in silence either."""
    clauses = [f"Clause {index}: " + " ".join(["obligation"] * 40) for index in range(40)]
    card = "\n".join(prepared_lines(_prepared(unenforced_clauses=clauses)))

    assert len(card) <= 4096
    assert "more, all of them here" in card
    assert "cros.cli.publish --package 0192f2a0-0000-7000-8000-0000000000aa" in card


# =============================================================================
# The clauses nothing enforces, which is why somebody has to read them
# =============================================================================


_CLAUSES = (
    "MUST add link in bio: https://example.test/register?ref=AF527550",
    "Required overlay text on reel: 20% OFF CODE: AF527550",
    "PINNED COMMENT - required for payout only if your video reaches 100K+ views",
)


def test_a_brief_with_nothing_unmapped_sends_no_message() -> None:
    """Not an empty message saying so. Silence is the correct all-clear here."""
    assert unparsed_clause_messages(_view()) == ()


def test_every_clause_arrives_whole() -> None:
    """The count was already on the card. What was missing was the words."""
    pages = unparsed_clause_messages(_view(unparsed_clauses=_CLAUSES))
    body = "\n".join(pages)
    for clause in _CLAUSES:
        assert clause in body


def test_the_message_says_that_nothing_enforces_them() -> None:
    """An operator who reads these as parser noise releases them unread."""
    page = unparsed_clause_messages(_view(unparsed_clauses=_CLAUSES))[0]
    assert "3 clause(s)" in page
    assert "not enforcing" in page
    assert "still bind" in page


def test_a_long_brief_is_split_rather_than_truncated() -> None:
    """Telegram rejects an over-long message; it does not shorten it.

    So the failure this guards against is not an unreadable card, it is a card
    that never arrives - and an operator deciding on the clauses they were
    shown, which would be none of them.
    """
    clauses = tuple(f"Clause {index}: " + " ".join(["obligation"] * 40) for index in range(30))
    pages = unparsed_clause_messages(_view(unparsed_clauses=clauses))

    assert len(pages) > 1
    assert all(len(page) <= 4096 for page in pages)
    body = "\n".join(pages)
    for clause in clauses:
        assert clause in body


def test_a_continuation_says_it_is_one() -> None:
    clauses = tuple(f"Clause {index}: " + " ".join(["obligation"] * 40) for index in range(30))
    pages = unparsed_clause_messages(_view(unparsed_clauses=clauses))
    assert "continued (2 of " in pages[1]


def test_a_single_clause_longer_than_a_message_is_kept_whole() -> None:
    """Over budget on purpose. Half an obligation still reads like a whole one."""
    monster = "MUST " + "x" * 5000
    (page,) = unparsed_clause_messages(_view(unparsed_clauses=(monster,)))
    assert monster in page


# =============================================================================
# The one sentence that must never become a prediction
# =============================================================================


def test_break_even_is_always_named_as_a_threshold() -> None:
    card = campaign_card(_view(), NOW)
    assert "break even" in card
    assert "threshold, not a forecast" in card


def test_expected_value_says_unknown_rather_than_nothing() -> None:
    """With no post history there is no EV, and a blank is not an answer.

    The absent figure has to be *said*, because a card with no EV line reads as
    a card whose EV was too boring to print.
    """
    line = expected_value_line(_score())
    assert "UNKNOWN" in line
    assert "no posts have been measured" in line


def test_a_measured_expected_value_is_printed_with_its_confidence() -> None:
    line = expected_value_line(_score(expected_value="12.50"))
    assert "12.50 USD" in line
    assert "confidence" in line or "no data" in line


def test_an_unpriceable_clip_is_not_a_free_one() -> None:
    card = campaign_card(_view(score=_score(cost=None)), NOW)
    assert "unpriceable" in card
    assert "0.00" not in card


def test_unstated_capacity_is_not_unlimited() -> None:
    card = campaign_card(_view(score=_score(capacity=None)), NOW)
    assert "not stated in the brief" in card


def test_a_missing_deadline_is_stated_rather_than_implied() -> None:
    card = campaign_card(_view(ends_at=None), NOW)
    assert "no end date was parsed" in card


def test_sub_cent_costs_keep_their_precision() -> None:
    """Most recipes cost a fraction of a cent.

    Rounding them all to two decimals would render every content type as
    ``0.01`` and hide the difference the engine exists to compute.
    """
    card = campaign_card(_view(score=_score(cost="0.005238")), NOW)
    assert "0.005238" in card


# =============================================================================
# Cards and queues
# =============================================================================


class TestTheCardTellsTheOperatorWhatToDo:
    """ "No eligible accounts" is true and useless.

    A card that reports a failure without naming the next step is a dead end
    with a scroll bar. These tests hold the wording that replaces it.
    """

    #: The reason each remedy actually arrives with, as the engine writes it.
    #: Pairing a remedy with another remedy's prose would make these tests pass
    #: on a card no operator will ever see.
    _REASONS: ClassVar[dict[Remedy, str]] = {
        Remedy.NEW_CHANNEL: (
            "None of the 2 account(s) meet the brief's requirements. This campaign "
            "requires a new dedicated channel: no account currently qualifies. "
            "Platform: youtube; Niche: cooking"
        ),
        Remedy.RESOLVE_UNKNOWNS: (
            "None of the 2 account(s) meet the brief's requirements. An account on "
            "file may already qualify - CROS cannot tell, because the brief tests "
            "facts that are not established: tiktok:@a: followers is not established."
        ),
        Remedy.ESTABLISHED_CHANNEL: (
            "None of the 2 account(s) meet the brief's requirements. This brief needs "
            "an account with history, so a new channel would not qualify either: the "
            "brief needs at least 50,000 followers."
        ),
        Remedy.NONE: "None of the 2 account(s) meet the brief's requirements.",
    }

    def _parked(self, remedy: Remedy) -> str:
        return campaign_card(
            _view(
                state=CampaignState.REVIEW_REQUIRED,
                score=None,
                remedy=remedy,
                state_reason=self._REASONS[remedy],
            ),
            NOW,
        )

    def test_a_missing_channel_asks_for_one_and_names_the_button(self) -> None:
        card = self._parked(Remedy.NEW_CHANNEL)
        assert "This campaign requires a new dedicated channel." in card
        assert "create one, link it to the system" in card
        assert "[RE-EVALUATE]" in card

    def test_the_instruction_names_how_to_link_a_channel(self) -> None:
        """An instruction whose next step is undocumented is not an instruction.

        Both routes, and the dashboard one first. This card is read in a
        browser far more often than at a terminal, and for a long time it
        named only the shell command - the one thing the reader could not run
        from where they were standing. It named a Telegram command until
        2026-09-29, which was the same mistake pointed the other way once the
        phone was gone.
        """
        card = self._parked(Remedy.NEW_CHANNEL)

        assert "Accounts -> Add channel" in card
        assert "python -m cros.cli.accounts --add" in card
        assert card.index("Accounts ->") < card.index("python -m")

    def test_the_headline_survives_a_clipped_reason(self) -> None:
        """The instruction is a constant; the detail is the part that may clip.

        ``state_reason`` is prose assembled at the gate and trimmed to fit. If
        the sentence telling the operator what to do were built from it, the
        ending - which is the instruction - would be the part at risk.
        """
        card = campaign_card(
            _view(
                state=CampaignState.REVIEW_REQUIRED,
                score=None,
                remedy=Remedy.NEW_CHANNEL,
                state_reason="detail. " * 200,
            ),
            NOW,
        )
        assert "press [RE-EVALUATE] to continue." in card

    def test_a_refresh_is_not_confused_with_a_new_channel(self) -> None:
        """The account may already exist; do not send anybody shopping."""
        card = self._parked(Remedy.RESOLVE_UNKNOWNS)
        assert "may qualify" in card
        assert "Refresh the account" in card
        assert "requires a new dedicated channel" not in card

    def test_a_brief_needing_history_offers_no_button(self) -> None:
        """Nothing to press, so nothing that looks pressable."""
        card = self._parked(Remedy.ESTABLISHED_CHANNEL)
        assert "No new channel would qualify either" in card
        assert "[RE-EVALUATE]" not in card

    def test_a_campaign_with_no_remedy_gains_no_extra_words(self) -> None:
        """Most parked campaigns are not waiting on an account."""
        plain = campaign_card(
            _view(state=CampaignState.REVIEW_REQUIRED, score=None, remedy=None), NOW
        )
        assert "RE-EVALUATE" not in plain
        assert "channel" not in plain

    def test_none_is_an_absence_not_an_instruction(self) -> None:
        """``NONE`` means nothing would help, which the reason already says.

        Dressing it up under a heading would make an absence look like a task.
        """
        card = self._parked(Remedy.NONE)
        assert "RE-EVALUATE" not in card

    def test_the_queue_flags_the_cheapest_campaign_to_unblock(self) -> None:
        """One account away is the best reason to open a campaign first."""
        summary = queue_summary(
            [
                _view(
                    title="Needs a channel",
                    state=CampaignState.REVIEW_REQUIRED,
                    score=None,
                    remedy=Remedy.NEW_CHANNEL,
                )
            ],
            NOW,
        )
        assert "needs a new channel" in summary


def test_the_card_carries_the_id_needed_to_ask_for_it_again() -> None:
    view = _view()
    assert str(view.campaign_id) in campaign_card(view, NOW)


def test_the_card_never_emits_markup() -> None:
    """Plain text only: titles come from scraped pages.

    An advertiser called ``<b>Glow`` would either break a formatted message or
    quietly restyle it. Nothing here opens that door.
    """
    card = campaign_card(_view(title="<b>Glow</b> & Co", advertiser="A & B <Ltd>"), NOW)
    assert "<b>Glow</b> & Co" in card
    assert "&amp;" not in card


def test_a_parked_campaign_shows_why_it_is_parked() -> None:
    card = campaign_card(
        _view(
            state=CampaignState.REVIEW_REQUIRED,
            score=None,
            state_reason="The parsed spec is incomplete: payout terms are not quantified.",
        ),
        NOW,
    )
    assert "payout terms are not quantified" in card


def test_the_deciding_factors_are_shown_for_a_refusal() -> None:
    parked = _score(
        verdict=ScoreVerdict.UNSCOREABLE,
        factors=(
            ScoreFactor(
                code="cost_ceiling_exceeded",
                label="Cost per clip exceeds the policy ceiling",
                impact=ScoreImpact.REFUSAL,
                detail="0.523750 USD against a ceiling of 0.50 USD.",
            ),
        ),
    )
    card = campaign_card(_view(score=parked), NOW)
    assert "Cost per clip exceeds the policy ceiling" in card
    assert "0.523750" in card


def test_the_queue_is_ordered_by_the_domain_key_not_by_arrival() -> None:
    cheap = _view(title="Cheap", score=_score(break_even=200))
    dear = _view(title="Dear", score=_score(break_even=9000))
    summary = queue_summary([dear, cheap], NOW)
    assert summary.index("Cheap") < summary.index("Dear")


def test_unscored_campaigns_sort_after_scored_ones() -> None:
    """Being unscoreable is not a way to reach the top of the list."""
    scored = _view(title="Scored")
    unscored = _view(title="Unscored", score=None, state=CampaignState.REVIEW_REQUIRED)
    summary = queue_summary([unscored, scored], NOW)
    assert summary.index("Scored") < summary.index("Unscored")


def test_an_empty_queue_says_so() -> None:
    assert "Nothing is waiting" in queue_summary([], NOW)


# =============================================================================
# Status and refusals
# =============================================================================


def test_an_active_kill_switch_leads_the_status_card() -> None:
    card = status_card(
        StatusView(
            kill_switch=KillSwitchState(
                active=True, reason="Suspicious account activity", actor="khalil"
            ),
            counts={"RECOMMENDED": 2},
            awaiting_human={"RECOMMENDED": 2},
            generated_at=NOW,
        )
    )
    assert card.startswith("KILL SWITCH ACTIVE")
    assert "Suspicious account activity" in card
    assert "/resume" in card


def test_an_inactive_switch_still_says_which_way_it_is() -> None:
    card = status_card(
        StatusView(
            kill_switch=KillSwitchState.inactive(),
            counts={"ACTIVE": 1},
            awaiting_human={},
            generated_at=NOW,
        )
    )
    assert "Kill switch: off" in card


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (ActionAlreadyConsumedError("used"), "already been used"),
        (ActionExpiredError("gone"), "expired"),
        (
            ActionStateMismatchError("moved", actual="HUMAN_APPROVED"),
            "HUMAN_APPROVED",
        ),
        (KillSwitchActiveError(reason="halted"), "kill switch is active"),
        (CrosError("something else"), "Refused"),
    ],
)
def test_each_refusal_tells_the_operator_what_to_do_next(error: CrosError, expected: str) -> None:
    assert expected in refusal_line(error)


# =============================================================================
# Clip cards
# =============================================================================


def _clip_view(**overrides: object) -> ClipView:
    fields: dict[str, object] = {
        "clip_id": uuid.UUID("4f2a1b3c-0000-4000-8000-000000000001"),
        "state": ClipState.VIDEO_REVIEW_REQUIRED.value,
        "content_type": ContentType.CREATIVE_CLIP.value,
        "template": "vertical-a1b2 v1",
        "duration_s": 29.5,
        "width": 1080,
        "height": 1920,
        "size_bytes": 2_516_582,
        "has_video": True,
    }
    fields.update(overrides)
    return ClipView(**fields)  # type: ignore[arg-type]


def test_a_clip_card_shows_what_was_measured_not_what_was_planned() -> None:
    """QC has already compared the file with the plan by the time a clip is
    reviewable, so the numbers on the card are the file's. A card quoting the
    plan beside a video that does not match it would be worse than no numbers.
    """
    card = clip_card(_clip_view())

    assert "29.5s" in card
    assert "1080x1920" in card
    assert "2.4 MB" in card


def test_a_card_without_a_video_says_so_and_says_where_to_watch() -> None:
    """The failure this exists to prevent: a card that quietly drops the video
    is a card asking somebody to approve a clip they were never shown, and
    approving a clip is precisely the claim that a person watched it."""
    card = clip_card(_clip_view(has_video=False))

    assert "No video is attached" in card
    assert "cros.cli.clips --show" in card


def test_a_card_with_a_video_does_not_explain_its_absence() -> None:
    card = clip_card(_clip_view(has_video=True))

    assert "No video is attached" not in card
    assert "--show" not in card


def test_an_unmeasured_file_says_nothing_was_measured() -> None:
    """Rather than printing a line of blanks and dashes. A clip with no
    measurements is unusual enough that the card should name the fact."""
    card = clip_card(_clip_view(duration_s=None, width=None, height=None, size_bytes=None))

    assert "File: nothing was measured." in card


def test_half_a_frame_size_is_not_a_frame_size() -> None:
    """One dimension without the other invites the reader to supply the rest."""
    view = _clip_view(width=1080, height=None)

    assert view.frame is None
    assert "1080" not in clip_card(view).split("File:")[1].split("\n")[0]


def test_a_zero_byte_clip_is_reported_rather_than_hidden() -> None:
    """A rendered clip of zero bytes is a fact worth putting in front of
    somebody, and a falsy-check would swallow it."""
    assert "0.0 MB" in clip_card(_clip_view(size_bytes=0))


def test_the_full_clip_id_is_on_the_card() -> None:
    """The heading carries a short id to recognise the card by; the full one
    is what /clip takes, so it has to be present and complete."""
    view = _clip_view()

    card = clip_card(view)

    assert f"id {view.clip_id}" in card
    assert "Clip 4f2a1b3c" in card


def test_an_empty_clip_queue_says_so() -> None:
    assert (
        clip_queue_summary(ClipPage(views=[], total=0, offset=0))
        == "No clips are waiting for a decision."
    )


def test_the_clip_queue_counts_what_is_waiting() -> None:
    page = ClipPage(views=[_clip_view(), _clip_view()], total=2, offset=0)

    assert clip_queue_summary(page).startswith("2 clip(s) waiting")


def test_a_capped_queue_counts_the_backlog_and_not_the_page() -> None:
    """The defect the operator hit, pinned where it was invisible.

    The cards are capped because each one carries a video, and the summary used
    to count the clips it had just sent. With ninety-nine waiting it said "5
    clip(s) waiting to be watched" - not a rounding error but the backlog made
    invisible from the one place decisions are made.
    """
    page = ClipPage(views=[_clip_view() for _ in range(5)], total=99, offset=0)

    summary = clip_queue_summary(page)

    assert "of 99 waiting" in summary
    assert "5 clip(s) waiting" not in summary


def test_a_capped_queue_names_the_command_that_moves_forward() -> None:
    """Without this line the operator re-runs the only command they know and is
    handed the same five clips, for ever - which is exactly what happened."""
    page = ClipPage(views=[_clip_view() for _ in range(5)], total=99, offset=0)

    assert "/clips 5" in clip_queue_summary(page)


def test_the_last_page_offers_no_next() -> None:
    """A "next" pointing past the end is a command that returns nothing, and an
    operator who runs it has no way to tell that from a queue that emptied."""
    page = ClipPage(views=[_clip_view() for _ in range(4)], total=99, offset=95)

    summary = clip_queue_summary(page)

    assert "Clips 96-99 of 99" in summary
    assert "/clips" not in summary.split("oldest first:")[1]


def test_a_page_past_the_end_says_the_queue_shrank_rather_than_emptied() -> None:
    """Clips decided between two pages. "No clips are waiting" here would be a
    lie about the queue rather than a fact about the page."""
    summary = clip_queue_summary(ClipPage(views=[], total=7, offset=50))

    assert "shrunk to 7" in summary
    assert "No clips are waiting" not in summary


def test_a_clip_refusal_names_the_clip_and_the_clip_command() -> None:
    """The refusal used to call every entity a campaign and send the operator
    to /queue, which has no clip cards in it."""
    line = refusal_line(
        ActionStateMismatchError(
            "moved on", entity_type="clip", actual=ClipState.HUMAN_REJECTED.value
        )
    )

    assert "the clip has moved on" in line
    assert "campaign" not in line


def test_a_tiered_card_never_shows_the_entry_rate_as_a_flat_rate() -> None:
    """A ladder's entry band is the *lowest* thing a clip can earn.

    Printed the way a flat rate is printed, it invites the operator to multiply
    it by a view count and believe the answer - which is the same class of
    misreading as taking break-even for a forecast, and this renderer exists to
    refuse both.
    """
    score = CampaignScore(
        verdict=ScoreVerdict.VIABLE,
        content_type=ContentType.CREATIVE_CLIP,
        payout_model=PayoutModel.TIERED,
        currency="USD",
        cost_per_clip=Money(Decimal("0.0135")),
        revenue_per_unit=Money(Decimal("0.50")),
        margin_per_unit=None,
        break_even_views=27,
        brief_minimum_views=None,
        capacity_posts=3,
        saturation=SaturationLevel.UNKNOWN,
        confidence=ConfidenceLevel.NO_DATA,
        observation_count=0,
        expected_value=None,
        factors=(
            ScoreFactor(
                code="payout_tiered",
                label="Paid on a ladder - from 0: 0.50, from 100000: 1.50 "
                "(per 1000 views, MARGINAL)",
                impact=ScoreImpact.DISCLOSURE,
                detail="the rungs and how they are read",
            ),
        ),
        policy_version="test",
        scored_at=NOW,
    )

    lines = score_lines(score)
    text = "\n".join(lines)

    assert "entry band" in text
    assert "Paid on a ladder" in text
    assert "from 100000: 1.50" in text
    # The flat-rate phrasing every other payout model gets must not appear.
    assert "per tiered unit" not in text


# =============================================================================
# The sweep card
# =============================================================================


def _work(**kwargs):
    from cros.core.services.sweep_report import CampaignWork

    base = {
        "campaign_id": uuid.uuid4(),
        "title": "AiXFunded",
        "worth": None,
        "attempts": 3,
        "stalls": 0,
        "entities": 1,
        "last_stall": None,
        "earned": None,
    }
    return CampaignWork(**{**base, **kwargs})


def _report(*work, days: int = 7):
    from cros.core.services.sweep_report import SweepWorkReport

    return SweepWorkReport(days=days, work=work)


class TestSweepCard:
    """What an operator reads on a phone to decide whether to leave the
    automation running - which is the most expensive decision in this file and
    the one with the least to look at."""

    def test_an_idle_sweeper_says_so_rather_than_printing_an_empty_table(self) -> None:
        assert "picked nothing up" in sweep_card(_report(days=3))

    def test_a_campaign_that_never_moves_shows_what_is_stopping_it(self) -> None:
        """The one line the card exists for."""
        card = sweep_card(
            _report(_work(attempts=6, stalls=6, last_stall="No transcription client is configured"))
        )

        assert "6 attempt(s), 0 moved, 6 stalled" in card
        assert "No transcription client is configured" in card

    def test_an_unmeasured_campaign_is_not_reported_as_having_earned_zero(self) -> None:
        card = sweep_card(_report(_work()))

        assert "not measured" in card
        assert "0.00" not in card

    def test_a_recorded_payout_replaces_that_sentence(self) -> None:
        from decimal import Decimal

        from cros.core.ports.usage import Money

        card = sweep_card(_report(_work(earned=Money(Decimal("12.50"), "USD"))))

        assert "12.50" in card
        assert "not measured" not in card

    def test_a_window_with_no_stall_at_all_says_the_number_is_inferred(self) -> None:
        """Found by reading a real card. The first one said "53 moved, 0
        stalled" over a window containing 21 attempts that had all failed -
        before the sweeper started writing stalls down. With nothing subtracted
        from anything, the whole column is the inference."""
        card = sweep_card(_report(_work(attempts=27, stalls=0)))

        assert "every 'moved' above is inferred" in card

    def test_a_window_that_recorded_stalls_is_not_lectured(self) -> None:
        """One sentence on a phone has to earn its place. Where a stall was
        actually subtracted, the number is a reading and needs no caveat."""
        card = sweep_card(_report(_work(attempts=27, stalls=4)))

        assert "inferred" not in card

    def test_an_idle_window_is_not_lectured_either(self) -> None:
        """Zero attempts and zero stalls is not an inference about anything."""
        assert "inferred" not in sweep_card(_report())

    def test_a_long_list_is_cut_and_says_how_much_it_cut(self) -> None:
        """A phone, not a terminal: a card nobody scrolls to the end of is a
        card nobody reads."""
        card = sweep_card(_report(*[_work(title=f"Campaign {n}") for n in range(20)]))

        assert "... and 14 more." in card


NOW_LIVE = datetime(2026, 8, 27, 16, 0, tzinfo=UTC)


def _post(**overrides: object) -> PostView:
    fields: dict[str, object] = {
        "post_id": uuid.UUID("01a03aa4-a292-7631-a6da-76b5d58adb6c"),
        "state": "LIVE",
        "platform": "youtube",
        "account_label": "youtube:@channel",
        "clip_id": uuid.UUID("01a03aa4-0000-7631-a6da-000000000000"),
        "url": "https://www.youtube.com/shorts/2LNBnd6Y8jI",
        "published_at": NOW_LIVE - timedelta(days=2),
        "last_views": 5,
        "last_observed_at": NOW_LIVE,
        "observations": 3,
    }
    fields.update(overrides)
    return PostView(**fields)  # type: ignore[arg-type]


class TestAPostNobodyCanWatch:
    """Five views on a private post is not a small audience.

    The card's job is to stop the operator reading it as one - without hiding
    the counter, which is a true reading and the only way to tell a post that
    went private yesterday from one nobody ever saw.
    """

    def test_the_queue_names_it_and_says_where_the_remedy_is(self) -> None:
        card = live_queue_summary([_post(visibility="private")], NOW_LIVE)

        assert "(private)" in card
        assert "nobody can watch" in card
        assert "on the platform" in card

    def test_a_reachable_queue_says_nothing_extra(self) -> None:
        card = live_queue_summary([_post(visibility="public")], NOW_LIVE)

        assert "nobody can watch" not in card

    def test_an_unreported_audience_is_not_an_accusation(self) -> None:
        """Every observation taken before this existed carries no audience, and
        a card that read that as "private" would flag the whole back catalogue
        on the strength of a column that had not been filled in yet."""
        card = live_queue_summary([_post(visibility=None)], NOW_LIVE)

        assert "nobody can watch" not in card

    def test_unlisted_is_not_flagged(self) -> None:
        card = live_queue_summary([_post(visibility="unlisted")], NOW_LIVE)

        assert "nobody can watch" not in card

    def test_the_card_keeps_the_count_and_says_what_it_is_a_count_of(self) -> None:
        card = post_card(_post(visibility="private"), NOW_LIVE)

        assert "5 views" in card
        assert "nobody but you can open it" in card
        assert "counts for nothing" in card

    def test_a_public_post_gets_the_plain_measurement_line(self) -> None:
        card = post_card(_post(visibility="public", last_views=33), NOW_LIVE)

        assert "33 views" in card
        assert "counts for nothing" not in card


class TestTheWaitingCard:
    def test_a_quiet_system_says_what_quiet_means(self) -> None:
        """ "Nothing waiting" is not "nothing to do", and a card that let the
        operator read it as the second would be telling them the pipeline is
        empty when it is merely unblocked."""
        card = waiting_card(NOTHING_WAITING, NOW_LIVE)

        assert "Nothing is waiting for you" in card
        assert "not the same as nothing to do" in card

    def test_only_the_buckets_with_something_in_them_appear(self) -> None:
        card = waiting_card(
            Waiting(clips=Bucket(count=18, since=NOW_LIVE - timedelta(days=2))), NOW_LIVE
        )

        assert "18 clip(s) to watch" in card
        assert "campaign(s) to decide" not in card

    def test_each_line_names_the_command_that_clears_it(self) -> None:
        """A count with no verb is a complaint. The operator is on a phone and
        the next thing they do should be typeable from the message itself."""
        card = waiting_card(
            Waiting(
                clips=Bucket(count=2, since=NOW_LIVE),
                unreachable=Bucket(count=1, since=NOW_LIVE - timedelta(days=3)),
            ),
            NOW_LIVE,
        )

        assert "/clips" in card
        assert "/posts" in card

    def test_how_long_it_has_been_waiting_is_on_the_line(self) -> None:
        card = waiting_card(
            Waiting(clips=Bucket(count=1, since=NOW_LIVE - timedelta(days=3))), NOW_LIVE
        )

        assert "oldest 3d" in card

    def test_something_that_arrived_today_says_so_rather_than_zero_days(self) -> None:
        card = waiting_card(Waiting(clips=Bucket(count=1, since=NOW_LIVE)), NOW_LIVE)

        assert "today" in card
        assert "0d" not in card


class TestSourcesCard:
    """What CROS is allowed to read by itself, on a phone.

    The card an operator opens to answer "why is nothing arriving", so the two
    interesting cases are both the ones where the answer is "it is not allowed
    to" - and each has to say which kind of not-allowed it is.
    """

    @staticmethod
    def _grant(**overrides):
        from datetime import date

        from cros.campaign.discovery import FetchGrant

        defaults = {
            "domain": "example.com",
            "granted_by": "legal@example.com",
            "granted_on": date(2026, 8, 30),
            "evidence": "message id <abc123@example.com>",
            "scope_prefixes": ("/campaigns",),
            "requests_per_minute": 20,
            "user_agent": "CROS/1.0 (+mailto:operator@example.org)",
        }
        defaults.update(overrides)
        return FetchGrant(**defaults)

    @staticmethod
    def _view(*grants, listings=(), today=None, ingresses=()):
        from datetime import date

        from cros.control.views import SourcesView

        return SourcesView(
            grants=tuple(grants),
            listings=tuple(listings),
            today=today or date(2026, 9, 1),
            ingresses=tuple(ingresses),
        )

    @staticmethod
    def _ingress(source_id="drive", **overrides):
        from cros.control.views import IngressStanding

        defaults = {"source_id": source_id, "watched": True, "ok": True}
        defaults.update(overrides)
        return IngressStanding(**defaults)

    def test_no_consent_explains_itself_rather_than_looking_broken(self) -> None:
        """The state this system ships in, and the operator opening this card is
        usually asking whether something is wrong. Nothing is."""
        card = sources_card(self._view())

        assert "written consent" in card
        assert "cros.cli.discover" in card

    def test_a_live_grant_shows_what_it_permits_and_what_we_promised(self) -> None:
        card = sources_card(self._view(self._grant(), listings=("https://example.com/campaigns",)))

        assert "example.com  [live]" in card
        assert "20/min" in card
        assert "/campaigns" in card

    def test_a_withdrawn_grant_says_so_instead_of_disappearing(self) -> None:
        """ "Consent was withdrawn on the 31st" is the answer to "why is nothing
        arriving"; an empty card would say the opposite of the truth."""
        from datetime import UTC, datetime

        card = sources_card(
            self._view(
                self._grant(
                    revoked_at=datetime(2026, 8, 31, 9, 0, tzinfo=UTC),
                    revoked_reason="they asked us to stop",
                )
            )
        )

        assert "withdrawn 2026-08-31" in card
        assert "they asked us to stop" in card

    def test_an_expired_grant_is_not_reported_as_live(self) -> None:
        from datetime import date

        card = sources_card(self._view(self._grant(expires_on=date(2026, 8, 31))))

        assert "[expired 2026-08-31]" in card

    def test_consent_with_no_listing_says_nothing_is_swept(self) -> None:
        """A grant on file and no plan is a real state: permission arrived and
        nobody has said which page to read."""
        card = sources_card(self._view(self._grant()))

        assert "nothing is swept" in card

    def test_the_ways_in_are_shown_even_with_no_consent_on_file(self) -> None:
        """The hole this closes. /broken names a way in that has stopped
        working and sends the operator here; until 2026-09-12 this card showed
        written consents - which are about reading other people's pages - and
        said nothing at all about the folder and the mailbox that carry almost
        every brief. With no grants on file it did not get as far as trying."""
        from datetime import UTC, datetime

        card = sources_card(
            self._view(
                ingresses=(
                    self._ingress(
                        "drive",
                        watched=False,
                        ok=False,
                        failing_since=datetime(2026, 9, 7, 18, 3, tzinfo=UTC),
                        error="Google refused the Drive refresh token",
                    ),
                )
            )
        )

        assert "drive" in card
        assert "Google refused the Drive refresh token" in card
        # and the consent explanation is still there, not replaced
        assert "written consent" in card

    def test_a_failure_on_a_source_nobody_polls_says_nothing_has_polled_since(self) -> None:
        """The difference between a fault and a leftover. Four days of digests
        said a way in had stopped working; what was true was that the last
        attempt before the timers were switched off had failed."""
        from datetime import UTC, datetime

        card = sources_card(
            self._view(
                ingresses=(
                    self._ingress(
                        "drive",
                        watched=False,
                        ok=False,
                        failing_since=datetime(2026, 9, 7, 18, 3, tzinfo=UTC),
                        error="Google refused the Drive refresh token",
                    ),
                )
            )
        )

        assert "no timer" in card
        assert "nothing has polled since" in card
        assert "2026-09-07" in card

    def test_a_source_that_has_never_worked_says_so_rather_than_showing_nothing(self) -> None:
        """ "Has this ever worked?" is the question that decides whether to
        re-authorise or to go and look at the folder."""
        card = sources_card(self._view(ingresses=(self._ingress("drive", ok=False, last_ok=None),)))

        assert "never succeeded" in card

    def test_a_working_source_shows_when_it_last_read(self) -> None:
        from datetime import UTC, datetime

        card = sources_card(
            self._view(
                ingresses=(
                    self._ingress("email", last_ok=datetime(2026, 9, 8, 22, 40, tzinfo=UTC)),
                )
            )
        )

        assert "email" in card
        assert "last read 2026-09-08 22:40" in card

    def test_a_failure_on_a_watched_source_is_not_softened(self) -> None:
        """The original fault must still read as one while a timer is on it."""
        from datetime import UTC, datetime

        card = sources_card(
            self._view(
                ingresses=(
                    self._ingress(
                        "drive",
                        watched=True,
                        ok=False,
                        failing_since=datetime(2026, 9, 7, 18, 3, tzinfo=UTC),
                        error="Google refused the Drive refresh token",
                    ),
                )
            )
        )

        assert "on a timer" in card
        assert "last attempt failed 2026-09-07" in card
        assert "nothing has polled since" not in card


class TestBrokenCard:
    """What failed, said out loud. The card that did not exist while seven
    terminal states could end a piece of work in silence."""

    def test_silence_is_stated_rather_than_left_blank(self) -> None:
        """A card that printed nothing when nothing had failed would be
        indistinguishable from a card that had stopped checking."""
        assert broken_card(NOTHING_BROKEN, NOW_LIVE) == "Nothing has failed."

    def test_only_the_faults_that_happened_appear(self) -> None:
        card = broken_card(
            Broken(clips=Bucket(count=3, since=NOW_LIVE - timedelta(days=2))), NOW_LIVE
        )

        assert "3 clip(s) that failed QC or upload" in card
        assert "payout(s)" not in card

    def test_each_line_names_where_to_look_rather_than_a_button(self) -> None:
        """The difference from the waiting card, and it is deliberate: nothing
        here is cleared by pressing anything, and offering a button that only
        marked a failure as seen would turn a fault into a chore."""
        card = broken_card(
            Broken(
                payouts=Bucket(count=2, since=NOW_LIVE - timedelta(days=9)),
                accounts=Bucket(count=1, since=NOW_LIVE),
            ),
            NOW_LIVE,
        )

        assert "cli.measure --payouts" in card
        assert "/accounts" in card

    def test_how_long_it_has_been_broken_is_on_the_card(self) -> None:
        """Nine days of an unlooked-at failure is a different fact from
        yesterday's, and it is the one that should be uncomfortable to read."""
        card = broken_card(
            Broken(posts=Bucket(count=1, since=NOW_LIVE - timedelta(days=9))), NOW_LIVE
        )

        assert "oldest 9d" in card

    def test_the_total_leads(self) -> None:
        card = broken_card(
            Broken(
                assets=Bucket(count=1, since=NOW_LIVE),
                posts=Bucket(count=2, since=NOW_LIVE),
            ),
            NOW_LIVE,
        )

        assert card.startswith("3 thing(s) failed")


class TestAttentionCard:
    """The one message the nudge sends."""

    def test_decisions_come_before_faults(self) -> None:
        """Decisions first because they are what the operator can finish from
        the phone in the next minute; a message opening with something
        unfixable is a message that gets read later."""
        card = attention_card(
            Attention(
                waiting=Waiting(clips=Bucket(count=1, since=NOW_LIVE)),
                broken=Broken(posts=Bucket(count=1, since=NOW_LIVE)),
            ),
            NOW_LIVE,
        )

        assert card.index("clip(s) to watch") < card.index("post(s) the platform refused")

    def test_both_halves_are_said_even_when_one_is_empty(self) -> None:
        """Otherwise "nothing is waiting for you" is the whole message while a
        post sits refused - which is the sentence that was true and wrong."""
        card = attention_card(
            Attention(broken=Broken(posts=Bucket(count=1, since=NOW_LIVE))), NOW_LIVE
        )

        assert "Nothing is waiting for you" in card
        assert "1 post(s) the platform refused" in card

    def test_an_all_clear_says_both(self) -> None:
        card = attention_card(Attention(), NOW_LIVE)

        assert "Nothing is waiting for you" in card
        assert "Nothing has failed." in card


class TestTheCreditsCard:
    """What an unpaid account looks like on a phone.

    The line matters more than the flag behind it: an operator reading "no
    balance on file" while every call is failing for want of payment has been
    told the truth and sent to the wrong page.
    """

    @staticmethod
    def _runway(**kwargs: object) -> Runway:
        provider = ProviderRunway(
            provider="anthropic",
            balance=kwargs.get("balance"),  # type: ignore[arg-type]
            balance_at=kwargs.get("balance_at"),  # type: ignore[arg-type]
            spent_since=Money(Decimal("0"), "USD"),
            at=NOW_LIVE,
            refused_at=kwargs.get("refused_at"),  # type: ignore[arg-type]
        )
        return Runway(at=NOW_LIVE, providers=(provider,))

    def test_a_refusal_is_shown_even_with_no_balance_on_file(self) -> None:
        card = credits_card(self._runway(refused_at=NOW_LIVE))

        assert "OUT OF CREDIT" in card
        assert "no balance on file" not in card
        assert "/topup anthropic" in card

    def test_a_refusal_outranks_a_balance_that_still_reads_healthy(self) -> None:
        card = credits_card(
            self._runway(
                balance=Money(Decimal("4.83"), "USD"),
                balance_at=NOW_LIVE - timedelta(days=2),
                refused_at=NOW_LIVE,
            )
        )

        assert "OUT OF CREDIT" in card
        assert "4.83 left" not in card

    def test_a_healthy_provider_reads_as_before(self) -> None:
        card = credits_card(
            self._runway(
                balance=Money(Decimal("4.83"), "USD"),
                balance_at=NOW_LIVE - timedelta(days=2),
            )
        )

        assert "OUT OF CREDIT" not in card
        assert "USD 4.83 left" in card


class TestTheDigestSaysItToo:
    def test_a_refused_provider_reaches_the_attention_card(self) -> None:
        """The whole point: it lands on the same message as everything else,
        rather than in a log nobody reads."""
        runway = TestTheCreditsCard._runway(refused_at=NOW_LIVE)

        card = attention_card(Attention(runway=runway), NOW_LIVE)

        assert "out of credit" in card.lower()


class TestAnEstimatedScoreOnACard:
    """A campaign parked before the scoring gate is priced on the spot so the
    operator has something to triage on. What must not happen is the two
    reading alike: a stored score is an audited artefact pinned to the content
    hash it judged, an estimate is arithmetic on the spec as it stands.
    """

    def test_the_caveat_comes_before_the_figures(self) -> None:
        card = campaign_card(_view(score=_score(), score_is_estimate=True), NOW)

        body = card.splitlines()
        caveat = next(i for i, line in enumerate(body) if "Estimate" in line)
        figures = next(i for i, line in enumerate(body) if "break even" in line)
        assert caveat < figures

    def test_a_stored_score_carries_no_caveat(self) -> None:
        assert "Estimate" not in campaign_card(_view(score=_score()), NOW)

    def test_a_parked_campaign_now_shows_both_its_price_and_why_it_is_parked(self) -> None:
        """Before the estimate existed the reason was all a parked card had,
        because the score branch could not fire. Both, now, and in that order."""
        card = campaign_card(
            _view(
                state=CampaignState.REVIEW_REQUIRED,
                score=_score(),
                score_is_estimate=True,
                state_reason="speculative_assets [REVIEW_REQUIRED] - Crypto",
            ),
            NOW,
        )

        assert "Estimate" in card
        assert "break even" in card
        assert "Why here: speculative_assets" in card


def test_the_rate_on_a_card_says_what_it_is_per_in_words() -> None:
    """The card printed "per per_thousand_views unit" - the enum's own name, on
    the line the operator reads the money off. Fixed on the board first, which
    left the phone and the board disagreeing about the same figure; both read
    `payout_unit_phrase` now."""
    lines = score_lines(_score())

    assert any("per 1k views" in line for line in lines)
    assert not any("per_thousand_views" in line for line in lines)
