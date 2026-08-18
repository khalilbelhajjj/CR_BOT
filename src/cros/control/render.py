"""Turning decisions into messages a human can act on at 2am (SPEC 4).

Pure functions over :mod:`cros.control.views`. No database, no Telegram, no
clock of its own - the caller passes ``now``, so a rendered card is reproducible
and testable.

**Plain text, no parse mode.** Telegram's HTML and Markdown modes require every
piece of interpolated text to be escaped, and the text interpolated here is an
advertiser's campaign title - attacker-adjacent input that arrives from a
scraped page. An unescaped ``<`` breaks the message; a well-chosen one changes
what the operator reads. Bold text is not worth either, so nothing here emits
markup and :class:`OutboundMessage.parse_mode` stays ``None``.

**Every number keeps its unit and its caveat.** ``break_even_views`` is rendered
as "needs N views to break even", never as "N views", because the whole engine
is careful to distinguish a threshold from a forecast and a message that dropped
the distinction would undo that carefulness at the only point a human reads it.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from cros.control.views import CampaignView, StatusView
from cros.core.control import ActionSpec
from cros.core.domain.enums import ConfidenceLevel, Remedy, SaturationLevel
from cros.core.economics import CampaignScore, rank_key
from cros.core.errors import (
    ActionAlreadyConsumedError,
    ActionExpiredError,
    ActionStateMismatchError,
    CrosError,
    KillSwitchActiveError,
)

#: Kept short: Telegram truncates a message at 4096 characters, and a card that
#: needs scrolling is a card whose buttons are off screen.
_MAX_REASON = 300


#: The instruction a parked campaign gets, one per remedy, verbatim.
#:
#: Constants rather than text built from the state reason, and that is the
#: point of them. ``state_reason`` is prose assembled at the gate and clipped
#: to fit a card; the one sentence telling an operator what to actually do must
#: not be the sentence at risk of losing its ending. So the *instruction* is
#: fixed here and the *detail* - which platform, which niche, whose follower
#: count - arrives underneath it in the reason, where a clip costs nothing.
_REMEDY_HEADLINES: dict[Remedy, str] = {
    Remedy.NEW_CHANNEL: (
        "This campaign requires a new dedicated channel. Please create one, link "
        "it to the system, and press [RE-EVALUATE] to continue."
    ),
    Remedy.RESOLVE_UNKNOWNS: (
        "An account you already own may qualify - CROS cannot tell, because a "
        "figure the brief tests is missing. Refresh the account, then press "
        "[RE-EVALUATE] to continue."
    ),
    Remedy.ESTABLISHED_CHANNEL: (
        "No new channel would qualify either: this brief asks for account "
        "history that takes time, not setup."
    ),
}

#: How to link a channel, named on the card rather than left as an exercise.
#: An instruction whose next step is undocumented is an instruction nobody can
#: follow at 2am.
_LINK_HINT = "Link one with:  python -m cros.cli.accounts --add"


def campaign_card(view: CampaignView, now: datetime) -> str:
    """One campaign, everything needed to approve or reject it."""
    lines = [view.title]

    if view.advertiser:
        lines.append(f"Advertiser: {view.advertiser}")

    lines.append(f"State: {view.state}")

    days = view.days_left(now)
    if days is not None:
        lines.append(f"Window closes in {days} day(s).")
    else:
        lines.append("Window: no end date was parsed from the brief.")

    lines.extend(remedy_lines(view.remedy))

    if view.score is not None:
        lines.append("")
        lines.extend(score_lines(view.score))
    elif view.state_reason:
        lines.append("")
        lines.append(_clip(view.state_reason))

    if view.score is not None and view.state_reason:
        lines.append("")
        lines.append(f"Why here: {_clip(view.state_reason)}")

    if view.url:
        lines.append("")
        lines.append(view.url)

    lines.append("")
    lines.append(f"id {view.campaign_id}")
    return "\n".join(lines)


def remedy_lines(remedy: Remedy | None) -> list[str]:
    """The one thing to do about a parked campaign, or nothing at all.

    Empty for a campaign that is not waiting on anything nameable, and empty
    for :data:`Remedy.NONE` - "nothing would help" is already in the state
    reason and repeating it under a heading would dress an absence up as an
    instruction.
    """
    if remedy is None or remedy is Remedy.NONE:
        return []
    headline = _REMEDY_HEADLINES.get(remedy)
    if headline is None:  # pragma: no cover - a remedy added without its copy
        return []
    lines = ["", headline]
    if remedy is Remedy.NEW_CHANNEL:
        lines.append(_LINK_HINT)
    return lines


def score_lines(score: CampaignScore) -> list[str]:
    """The economics, spelled out rather than summarised.

    ``CampaignScore.explain()`` already produces one line for a log or a CLI.
    This is the same content over several lines, because a phone screen is
    narrow and because the caveats matter more than the compactness.
    """
    cost = (
        "unpriceable - no recipe for this content type"
        if score.cost_per_clip is None
        else f"{_amount(score.cost_per_clip.amount)} {score.currency} per clip"
    )
    lines = [f"As {score.content_type.value}: {cost}"]

    if score.revenue_per_unit is not None:
        lines.append(
            f"Pays {_amount(score.revenue_per_unit.amount)} {score.currency} "
            f"per {score.payout_model.value.lower()} unit"
        )

    if score.margin_per_unit is not None:
        lines.append(f"Margin {_amount(score.margin_per_unit.amount)} {score.currency} per unit")

    if score.required_views is not None:
        floor = (
            "the brief's own minimum"
            if score.binding_floor == "brief_minimum"
            else "the cost of a clip"
        )
        lines.append(
            f"Needs {score.required_views:,} views to break even, set by {floor}. "
            "That is a threshold, not a forecast."
        )
    else:
        lines.append("No break-even figure could be derived.")

    lines.append(
        "Capacity: not stated in the brief"
        if score.capacity_posts is None
        else f"Capacity: {score.capacity_posts} clip(s)"
    )

    if score.saturation is not SaturationLevel.UNKNOWN:
        lines.append(f"Saturation: {score.saturation.value}")

    lines.append(expected_value_line(score))

    deciding = score.deciding_factors
    if deciding:
        lines.append("")
        lines.append("Because:")
        lines.extend(f"- {factor.label}: {_clip(factor.detail)}" for factor in deciding)

    return lines


def expected_value_line(score: CampaignScore) -> str:
    """The one line that must never read as a prediction.

    With no post history there is no views forecast, so there is no expected
    value - and the honest rendering of that is the word UNKNOWN plus the
    reason, not a blank space where a number would go.
    """
    if score.expected_value is None:
        return (
            "Expected value: UNKNOWN - no posts have been measured yet "
            f"({score.confidence.value} confidence from {score.observation_count} posts)."
        )
    confidence = (
        f"{score.confidence.value} confidence from {score.observation_count} posts"
        if score.confidence is not ConfidenceLevel.NO_DATA
        else "no data"
    )
    return (
        f"Expected value: {_amount(score.expected_value.amount)} {score.currency} ({confidence})."
    )


def queue_summary(views: list[CampaignView], now: datetime) -> str:
    """The ranked list, one line each.

    Ordered by ``cros.core.economics.rank_key`` - the same key the CLI uses -
    so the operator's queue and ``python -m cros.cli.score`` can never disagree
    about which campaign is best. Unscored campaigns sort last: they are in the
    list because they are waiting on a human, not because they won anything.
    """
    if not views:
        return "Nothing is waiting for a decision."

    ordered = sorted(views, key=_queue_key)
    lines = [f"{len(ordered)} campaign(s) waiting on you:", ""]
    for position, view in enumerate(ordered, start=1):
        lines.append(f"{position}. {view.title}")
        lines.append(f"   {_one_line(view, now)}")
    lines.append("")
    lines.append("Send /campaign <number> to see one in full.")
    return "\n".join(lines)


def status_card(status: StatusView) -> str:
    switch = status.kill_switch
    if switch.active:
        head = [
            "KILL SWITCH ACTIVE - no critical work will run.",
            f"Reason: {switch.reason or 'not recorded'}",
            f"Thrown by: {switch.actor or 'unknown'}",
        ]
        if switch.changed_at is not None:
            head.append(f"At: {switch.changed_at.isoformat()}")
        head.append("Release it with /resume <reason>.")
    else:
        head = ["Kill switch: off. Critical work may run."]

    lines = [*head, "", f"{status.total} campaign(s) on file:"]
    lines.extend(f"  {state}: {count}" for state, count in sorted(status.counts.items()))

    if status.awaiting_human:
        waiting = sum(status.awaiting_human.values())
        lines.append("")
        lines.append(f"{waiting} waiting on a human decision:")
        lines.extend(
            f"  {state}: {count}" for state, count in sorted(status.awaiting_human.items())
        )
    return "\n".join(lines)


def applied_line(spec: ActionSpec, view: CampaignView, from_state: str, to_state: str) -> str:
    """Confirmation of an action that landed."""
    return f"{spec.label}: {view.title}\n{from_state} -> {to_state}"


def refusal_line(error: CrosError) -> str:
    """Why a press did nothing, in words rather than in an error code.

    Each of these is a real thing that happens to a real operator, and the
    difference between them is what they should do next: press the other
    button, ask for a fresh card, or release the kill switch.
    """
    if isinstance(error, ActionAlreadyConsumedError):
        return "That button has already been used. Ask for a fresh card with /queue."
    if isinstance(error, ActionExpiredError):
        return "That button has expired. Ask for a fresh card with /queue."
    if isinstance(error, ActionStateMismatchError):
        actual = error.context.get("actual", "another state")
        return f"Too late - the campaign has moved on and is now in {actual}. Nothing was changed."
    if isinstance(error, KillSwitchActiveError):
        return (
            "The kill switch is active, so nothing may advance. "
            "Release it with /resume <reason> first."
        )
    return f"Refused: {error}"


# =============================================================================
# Helpers
# =============================================================================


def _queue_key(view: CampaignView) -> tuple[object, ...]:
    """Scored campaigns first, in the domain's own order; then the rest."""
    if view.score is None:
        return (1, view.title)
    return (0, rank_key(view.score))


def _one_line(view: CampaignView, now: datetime) -> str:
    parts: list[str] = []
    if view.score is not None:
        score = view.score
        if score.cost_per_clip is not None:
            parts.append(f"{_amount(score.cost_per_clip.amount)} {score.currency}/clip")
        if score.required_views is not None:
            parts.append(f"break-even {score.required_views:,} views")
        parts.append(
            "capacity unknown"
            if score.capacity_posts is None
            else f"{score.capacity_posts} clip(s)"
        )
    else:
        parts.append(view.state)

    # In the queue the remedy is the whole reason to open this one first: a
    # campaign needing one account created is the cheapest thing on the list.
    if view.remedy is Remedy.NEW_CHANNEL:
        parts.append("needs a new channel")
    elif view.remedy is Remedy.RESOLVE_UNKNOWNS:
        parts.append("needs an account refreshed")

    days = view.days_left(now)
    if days is not None:
        parts.append(f"{days}d left")
    return " - ".join(parts)


def _amount(amount: Decimal) -> str:
    """Two decimals when exact, the full figure otherwise.

    The same rule ``CampaignScore.explain`` follows, and for the same reason:
    most recipes cost a fraction of a cent, so rounding every one of them to
    two decimals would render the difference between content types - the entire
    question the engine answers - as zero.
    """
    value = amount.normalize()
    display = value.quantize(Decimal("0.01"))
    return f"{display:f}" if display == value else f"{value:f}"


def _clip(text: str, limit: int = _MAX_REASON) -> str:
    collapsed = " ".join(text.split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 1].rstrip() + "…"
