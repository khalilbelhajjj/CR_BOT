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

import uuid
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Final

from cros.control.views import (
    AccountView,
    CampaignView,
    ChannelChoice,
    ClipPage,
    ClipView,
    IngressStanding,
    MarketReadingView,
    PostView,
    SourcesView,
    StatusView,
)
from cros.core.attention import Attention, Broken, Waiting
from cros.core.control import CLIP_ENTITY, POST_ENTITY, ActionSpec, PromptSpec
from cros.core.domain.enums import ConfidenceLevel, PostState, Remedy, SaturationLevel
from cros.core.domain.rules_spec import PayoutModel, payout_unit_phrase
from cros.core.economics import CampaignScore, rank_key
from cros.core.economics.market import Reachability
from cros.core.economics.runway import Runway
from cros.core.errors import (
    ActionAlreadyConsumedError,
    ActionExpiredError,
    ActionStateMismatchError,
    CrosError,
    KillSwitchActiveError,
)
from cros.core.notify import Batch, CampaignAlert
from cros.core.notify import label as announcement_label
from cros.core.ports.usage import DISPLAY_QUANT
from cros.core.services.sweep_report import SweepWorkReport

#: Kept short: Telegram truncates a message at 4096 characters, and a card that
#: needs scrolling is a card whose buttons are off screen.
_MAX_REASON = 300
#: One line about the edit. Shorter than a reason on purpose: there are up to
#: five of them and they sit above the video, which is the thing the card is
#: for. A note that wraps three times pushes the video off the screen.
_MAX_NOTE = 140
#: What one message may carry, under Telegram's 4096 with room to spare. The
#: margin is for the header a continuation gets and for the entity encoding
#: making a character cost more than one; a message over the limit is not
#: truncated by Telegram, it is rejected, and the operator sees nothing at all.
_MAX_MESSAGE = 3500
#: Campaigns shown in a sweep card. Enough to see where the work went,
#: few enough that a phone does not scroll for a minute.
_SWEEP_LINES = 6
#: How wide a packed line of listing figures may get before it wraps. Telegram
#: wraps on its own at whatever the handset's width is; this is narrower on
#: purpose, so the break falls between two figures rather than through one.
_FACT_LINE = 38
_FACT_SEPARATOR = " · "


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
_LINK_HINT = "  or at a terminal:  python -m cros.cli.accounts --add"

#: The same instruction for somebody holding a phone. The card that asks
#: for a channel is read on a phone far more often than at the terminal
#: the shell command assumes.
_LINK_TELEGRAM_HINT = "Link one with:  /link <platform> <handle>"

#: Said when the card has no video attached to it.
#:
#: The bucket is private (SPEC 39) and the video travels as a short-lived
#: presigned URL, which Telegram fetches from its own servers. On a machine
#: where the object store is bound to 127.0.0.1 there is no such URL to give -
#: Telegram cannot reach it - and the honest answer is a card that says so.
#: The alternative, making the bucket reachable to suit the transport, is the
#: one thing the provider refuses to do.
_NO_VIDEO = "No video is attached: the store is not reachable from Telegram."
_WATCH_HINT = "Watch it with:  python -m cros.cli.clips --show"

#: What a prepared post is actually asking for. Assisted publication means a
#: person uploads the file: CROS has cut it, captioned it and written down that
#: an attempt exists, and the one step it will not fake is the upload.
_PENDING_INSTRUCTION = (
    "Nothing is public yet. Download the file, post it as this channel, "
    "then press the button and reply with the link."
)

#: Where the file itself is. The card cannot carry it - Telegram fetches media
#: from its own servers, and the object store is not reachable from them on this
#: machine - so the terminal that can is named instead of left as an exercise.
_PACKAGE_HINT = "The file and the caption:  python -m cros.cli.publish --package"

#: What to do when every channel is fit to publish and none fits the brief.
#: There is no Telegram verb for editing a linked channel's figures - /link
#: creates one - so the terminal is named rather than left as an exercise.
_FIT_HINT = (
    "Link a channel that fits with /link, or correct one's figures at a terminal:\n"
    "  python -m cros.cli.accounts --set <account-id> --niche ... --followers ..."
)

#: Said when an approved clip has nowhere to go. Every channel is born at
#: UNKNOWN health and UNKNOWN may not be published as (SPEC 29, SPEC 49), so
#: this is the normal state of a new install rather than a fault.
_NO_PUBLISHABLE_ACCOUNT = (
    "No channel may be published as: a channel has to be declared HEALTHY "
    "first, and one at UNKNOWN never is by accident.\n"
    "Declare one with:  /healthy <account-id> <reason>"
)


#: What the clause message leads with. Says "still bind" rather than "were not
#: understood": the parser failing to map a sentence changes nothing about
#: whether the advertiser will pay on it, and an operator who reads these as
#: parser noise is the failure mode this whole message exists to prevent.
_CLAUSE_HEADER = (
    "{count} clause(s) in this brief could not be mapped onto the spec.\n"
    "CROS is not enforcing them anywhere. They are the brief's own words and\n"
    "they still bind - releasing the campaign is a claim to have read them:"
)


#: How a reachability verdict is marked, so an operator scanning a phone can
#: stop reading at the first token. The same four words the market CLI prints.
_REACHABILITY: Final[dict[Reachability, str]] = {
    Reachability.CLEARED: "OK",
    Reachability.MARGINAL: "??",
    Reachability.UNREACHABLE: "NO",
    Reachability.UNKNOWN: "--",
}


def campaign_alert_card(alert: CampaignAlert) -> str:
    """One newly parsed campaign, as the operator asked to be told about it.

    The one card in this module whose labels are French, because it is the one
    the operator dictated word for word and it is their phone. Everything else
    here answers a command they typed; this arrives unasked, and the format they
    recognise at a glance is the format they wrote.

    **Emoji and no markup, which is not a compromise.** This module's rule is
    plain text with ``parse_mode`` unset, because every value interpolated here
    is attacker-adjacent - a campaign title from a scraped page. Emoji are
    characters, not markup: they survive an unescaped ``<`` in a title, where
    bold would break the message or, worse, change what the operator reads.

    **Three fields can be absent and each says so differently.** A missing rate
    is the loud one: an unquantified payout is the single best reason to skip a
    campaign, and printing "0.00" for it would invert that. A missing niche
    means the brief named no audience, which is normal. A missing summary means
    the parser could not read the brief at all, which is not.

    **And one card is two cards.** A campaign a sweep just found has no brief
    read and no spec, so four of those five lines would be "nobody could read
    it" - which is false and, worse, is the exact sentence a genuinely failed
    parse prints. So an unparsed campaign gets its own shorter card, built out
    of what the *listing* claimed, and it says plainly that nothing has been
    read yet. See :func:`_unparsed_alert_card`.

    **The listing's figures stay on the card after the parse.** A brief states
    the terms; it does not state that 96% of the pool is already spent and $83
    is left, and that is decisive for the question this card asks. So what the
    board claimed rides along under the terms, still labelled as the board's
    word and still read by nothing that decides.
    """
    if not alert.parsed:
        return _unparsed_alert_card(alert)

    site = alert.site_name or "source inconnue"
    lines = [
        f"🚀 Nouvelle Campagne ({site})",
        f"Titre : {alert.title}",
        f"📝 Résumé : {_summary_of(alert)}",
        f"🎯 Niche : {_niches_of(alert)}",
        f"💰 CPM : {_payout_of(alert)}",
    ]
    if alert.url:
        lines.append(f"🔗 Lien : {alert.url}")

    if alert.listing_facts:
        lines.append("")
        lines.append("📋 Ce que le site annonçait (non vérifié) :")
        lines.extend(_listing_lines(alert.listing_facts))

    if alert.needs_review:
        lines.append("")
        lines.append(
            "⚠ À lire à la main : le brief n'a pas été compris en entier, "
            "donc rien ne part automatiquement."
        )

    lines.append("")
    lines.append(f"id {alert.campaign_id}")
    return "\n".join(lines)


def _unparsed_alert_card(alert: CampaignAlert) -> str:
    """A campaign a sweep found, before anybody has paid to read its brief.

    **The question this card asks is not the other one's.** The parsed card
    asks "cut this or not"; this one asks "is this worth reading", and the only
    honest material for that is what the board itself printed. So every figure
    here is labelled as the site's claim, once, at the top - not per line,
    which would be a wall - and none of it has been through the parser, the
    score or the payout model. A rate here is a rate *the site says*.

    **All of them, and not one per line.** Rendered against the real sweep on
    2026-09-21 a contentrewards campaign carries eleven figures, and eight of
    those cards arrive in one pass: one label per line is ninety lines to
    scroll past on a phone. Dropping some of them is the other wrong answer -
    which eleven is a judgement about a site this module has no business
    making. So they are packed, in the site's own order. See
    :func:`_listing_lines`.

    **Why it does not borrow the CPM line.** The parsed card's CPM line is a
    figure CROS read and checked the unit of. The listing's "rate per 1k" is a
    string off a page, and printing it on that line would make the two
    indistinguishable on a phone - which is the one place they must not be.
    """
    site = alert.site_name or "source inconnue"
    lines = [
        f"🔎 Campagne repérée ({site})",
        f"Titre : {alert.title}",
        "",
    ]
    if alert.listing_facts:
        lines.append("📋 Ce que le site annonce (non vérifié) :")
        lines.extend(_listing_lines(alert.listing_facts))
    else:
        # A listing that printed nothing beside the campaign. Said out loud,
        # because the alternative is a card with a title and a link on it that
        # reads like the sweeper losing half its work.
        lines.append("📋 Le site n'annonce aucun chiffre à côté de cette campagne.")

    if alert.url:
        lines.append("")
        lines.append(f"🔗 Lien : {alert.url}")

    lines.append("")
    lines.append("⏸ Brief pas encore lu - personne n'a payé pour le parser.")
    lines.append("")
    lines.append(f"id {alert.campaign_id}")
    return "\n".join(lines)


def _listing_lines(facts: tuple[tuple[str, str], ...]) -> list[str]:
    """A board's figures packed onto as few lines as a phone can read.

    The order is the site's and is never re-sorted: a board leads with the rate
    because that is what somebody is looking for, and that ordering is the only
    ranking this card has. Packing keeps it while spending three lines on
    eleven figures instead of eleven.

    ``textwrap`` is not used: it breaks on spaces, and a label like "rate per
    1k" has two. A figure split across two lines is worse than a long line.
    """
    lines: list[str] = []
    current = ""
    for label, value in facts:
        piece = f"{label} {value}"
        if not current:
            current = piece
        elif len(current) + len(_FACT_SEPARATOR) + len(piece) <= _FACT_LINE:
            current = f"{current}{_FACT_SEPARATOR}{piece}"
        else:
            lines.append(f"   {current}")
            current = piece
    if current:
        lines.append(f"   {current}")
    return lines


def _summary_of(alert: CampaignAlert) -> str:
    if alert.summary:
        return _clip(alert.summary)
    return "le parseur n'a rien pu lire du brief"


def _niches_of(alert: CampaignAlert) -> str:
    if alert.niches:
        return ", ".join(alert.niches)
    return "aucune précisée dans le brief"


#: What each payout model's rate is a rate *of*, in the words the operator
#: uses. The CPM line on the alert card is only honest for the first one, and
#: this table is why the others cannot quietly borrow its label: a flat fee per
#: post printed as a CPM reads as an extraordinary campaign, and a ladder's
#: entry rate printed as a CPM reads as a campaign that pays that for every
#: view. Both are numbers somebody would act on.
_PAYOUT_UNITS: Final[dict[PayoutModel, str]] = {
    PayoutModel.PER_THOUSAND_VIEWS: "/ 1k vues",
    PayoutModel.FLAT_PER_POST: "par post (forfait, pas un CPM)",
    PayoutModel.PER_ACCEPTED_SUBMISSION: "par clip accepté (pas un CPM)",
    PayoutModel.TIERED: "/ 1k vues au premier palier (paliers : voir le brief)",
}


def _payout_of(alert: CampaignAlert) -> str:
    """The rate, with its unit and its caveat - never a bare number.

    The module's standing rule, applied to the one line of this card the
    operator decides on. ``CPM`` is the label they asked for and it is right
    for the usual clipping campaign; for every other payout model the unit is
    named instead. See :data:`_PAYOUT_UNITS`.
    """
    if alert.rate is None:
        return "non chiffré dans le brief (à vérifier avant de couper)"

    amount = alert.rate.quantize(DISPLAY_QUANT, ROUND_HALF_UP)
    try:
        model = PayoutModel(str(alert.payout_model))
    except ValueError:  # pragma: no cover - a model added without a unit here
        model = PayoutModel.UNKNOWN

    unit = _PAYOUT_UNITS.get(model)
    if unit is None:
        # A rate whose model nobody read is a number with no unit. Said plainly
        # rather than assumed to be a CPM, because that assumption is what turns
        # a flat 50 USD campaign into an apparently excellent one.
        return f"{amount} {alert.currency} (unité non lue dans le brief)"
    return f"{amount} {alert.currency} {unit}"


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
        if view.score_is_estimate:
            # Said before the figures, not after them. A campaign parked short
            # of the scoring gate is priced on the spot so the operator has a
            # number to triage on at all; reading those numbers as the gate's
            # own verdict is the one wrong conclusion available here, and a
            # caveat underneath a column of money arrives too late to stop it.
            lines.append("Estimate - priced now, not scored through the gates:")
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


def market_card(reading: MarketReadingView) -> str:
    """What the page said, what it means, and what the campaign is worth now.

    The verdict leads and the arithmetic follows, because the operator typing
    numbers into a phone is asking one question - do I spend a clip on this -
    and every line under the answer exists to let them disagree with it.

    ``UNREACHABLE`` gets a sentence of its own rather than a marker alone. It is
    the verdict that saves the money, and it is the one that looks wrong: a
    campaign paying six dollars a thousand reads like a good campaign right up
    until somebody notices nobody is clearing the threshold.
    """
    lines = [reading.title, ""]

    verdict = reading.verdict
    lines.append(f"{_REACHABILITY[verdict.reachability]} {verdict.reachability.value}")
    lines.extend(f"  {reason}" for reason in verdict.reasons)

    if reading.floor is not None:
        lines.append(f"  Judged against a floor of {reading.floor:,} views.")
    else:
        lines.append(
            "  No payout floor is on file, from the page or the brief - so this "
            "says what the field is doing, not whether it clears anything."
        )

    if not verdict.worth_attempting:
        lines.append("")
        lines.append(
            "CROS would not spend a clip on this. The threshold is not the rate - "
            "it is what the field is achieving against it."
        )

    if reading.score is not None:
        lines.append("")
        lines.append("Priced with the page's numbers:")
        lines.extend(score_lines(reading.score))
    else:
        lines.append("")
        lines.append(
            "Not priced: this campaign has no parsed rules yet. The reading is "
            "on file and scoring will use it when it runs."
        )

    if reading.moved_to:
        lines.append("")
        lines.append(f"State: {reading.moved_to}")

    lines.append("")
    lines.append(f"id {reading.campaign_id}")
    return "\n".join(lines)


def unparsed_clause_messages(view: CampaignView) -> tuple[str, ...]:
    """The clauses the parser could not map, verbatim, split to fit.

    Its own message rather than a section of the card, and that is deliberate.
    A card is read from the top and pressed at the bottom; sixteen clauses
    between the two would push every button off the screen, which is the reason
    ``_MAX_REASON`` exists. So these arrive *above* the card: the thing that has
    to be read before deciding comes before the thing that decides.

    Verbatim, and un-clipped. Everywhere else in this module a long string is
    passed through ``_clip`` because the detail is a nicety beside a decision
    already made. Here the detail *is* the decision - "MUST add link in bio",
    "REQUIRED FOR PAYOUT ONLY IF YOUR VIDEO REACHES 100K+ VIEWS" - and half a
    clause is worse than none, because a half-read obligation still reads like
    a whole one. Splitting across messages is what a limit costs; dropping the
    ends of sentences is what it must not.

    Empty when there are none, so the caller sends nothing rather than a
    message announcing that there is nothing to say.
    """
    if not view.unparsed_clauses:
        return ()

    bullets = [f"- {' '.join(clause.split())}" for clause in view.unparsed_clauses]
    pages = _paginate(bullets, budget=_MAX_MESSAGE - len(_CLAUSE_HEADER) - 32)
    total = len(pages)
    return tuple(
        "\n".join(
            [
                _CLAUSE_HEADER.format(count=len(view.unparsed_clauses))
                if index == 0
                else f"...continued ({index + 1} of {total}):",
                "",
                *page,
            ]
        )
        for index, page in enumerate(pages)
    )


def _paginate(bullets: list[str], *, budget: int) -> list[list[str]]:
    """Group lines into pages no longer than ``budget``, keeping each whole.

    A bullet longer than a whole page is the one case a split is unavoidable,
    and it gets a page to itself rather than being dropped: the message is then
    over budget by whatever that clause is over it, and a brief with a single
    3,500-character sentence is a brief nobody was going to read on a phone
    anyway. Clipping it here would be this function quietly re-introducing the
    thing the caller's docstring promises not to do.
    """
    pages: list[list[str]] = []
    current: list[str] = []
    used = 0
    for bullet in bullets:
        cost = len(bullet) + 1
        if current and used + cost > budget:
            pages.append(current)
            current, used = [], 0
        current.append(bullet)
        used += cost
    if current:
        pages.append(current)
    return pages


def clip_card(view: ClipView) -> str:
    """One clip, everything needed to approve or reject it.

    No ``now``: a clip has no window that closes. The urgency on a campaign
    card comes from a deadline in the brief, and inventing a clock for a clip
    would add a number that means nothing.

    The line that matters most is the one about the video. Approving a clip is
    a claim that a person watched it, so a card that carries no video has to
    say so plainly and name the way to watch it - otherwise it invites exactly
    the decision the state exists to prevent.
    """
    lines = [f"Clip {_short(view.clip_id)}", f"State: {view.state}"]

    if view.campaign_title:
        lines.append(f"Campaign: {view.campaign_title}")

    made_of = [view.content_type]
    if view.template:
        made_of.append(view.template)
    lines.append(f"Made as: {' - '.join(made_of)}")

    measured = [
        f"{view.duration_s:.1f}s" if view.duration_s is not None else None,
        view.frame,
        _size(view.size_bytes),
    ]
    shown = [part for part in measured if part]
    lines.append(f"File: {' - '.join(shown)}" if shown else "File: nothing was measured.")

    if view.hook_card:
        # Above the video line rather than below it, because it is the one part
        # of the card that can be judged without watching anything - and because
        # a viewer scrolling past decides on these words before they hear a
        # syllable of the clip they are attached to.
        lines.append("")
        lines.append(f'Opens with: "{_clip(view.hook_card)}"')

    if view.edit_notes:
        # Above the video line and below the hook, which is the order they are
        # used in: the hook is judged without watching, this says what to watch
        # *for*, and then comes the video or the reason there is none.
        lines.append("")
        lines.append("How it was cut:")
        lines.extend(f"- {_clip(note, limit=_MAX_NOTE)}" for note in view.edit_notes)

    if not view.has_video:
        lines.append("")
        lines.append(_NO_VIDEO)
        lines.append(f"{_WATCH_HINT} {view.clip_id}")

    if view.state_reason:
        lines.append("")
        lines.append(_clip(view.state_reason))

    lines.append("")
    lines.append(f"id {view.clip_id}")
    return "\n".join(lines)


def clip_queue_summary(page: ClipPage) -> str:
    """What is waiting to be watched, before the cards arrive.

    **It counts the queue, not the page.** The cards are capped because each
    one carries a video, and for as long as this counted what it had just sent,
    an operator with ninety-nine clips waiting was told there were five.
    Nothing anywhere else contradicted it, so the backlog was invisible from
    the phone - which is the only place decisions are made.

    A capped queue is stated as "Clips 1-5 of 99" and the next page is named as
    the command that fetches it. Without that line an operator who cannot see
    how to move forward re-runs the one command they know and is handed the
    same five clips again, for ever.
    """
    if not page.views:
        if page.total and page.offset:
            # Past the end, which happens when clips were decided between two
            # pages. "No clips are waiting" here would be a lie about the queue
            # rather than a fact about the page.
            return (
                f"Nothing on this page - the queue has shrunk to {page.total} clip(s).\n"
                "Start again with /clips."
            )
        return "No clips are waiting for a decision."

    first = page.offset + 1
    last = page.offset + len(page.views)
    lines = [
        f"Clips {first}-{last} of {page.total} waiting, oldest first:"
        if page.total > len(page.views)
        else f"{page.total} clip(s) waiting to be watched:"
    ]
    lines.extend(
        f"- {_short(view.clip_id)}  {view.content_type}"
        f"{'' if view.campaign_title is None else '  ' + view.campaign_title}"
        for view in page.views
    )
    if page.next_offset is not None:
        lines.append("")
        lines.append(f"{page.total - last} more.  Next: /clips {page.next_offset}")
    return "\n".join(lines)


def _ingress_lines(standing: IngressStanding) -> list[str]:
    """One way in, in the order an operator asks about it.

    *Is anything watching it*, then *did the last look work*, then *why not*.
    The middle line carries a date rather than an age because the digest has
    already said how many days; a second arithmetic here would eventually
    disagree with the first.

    A source nobody polls is marked as such and not dressed up. What this
    replaces was a failure with no such mark, which reads as something broken
    this morning rather than as the last thing that happened before the timer
    was switched off.
    """
    timer = "on a timer" if standing.watched else "no timer - polled by hand"
    lines = [f"{standing.source_id}  [{timer}]"]

    if standing.ok:
        when = standing.last_ok.strftime("%Y-%m-%d %H:%M") if standing.last_ok else "unknown"
        lines.append(f"  last read {when}")
        return lines

    since = f" {standing.failing_since.date()}" if standing.failing_since else ""
    failed = f"  last attempt failed{since}"
    lines.append(failed if standing.watched else f"{failed}, and nothing has polled since")
    if standing.error:
        lines.append(f"  {standing.error}")
    if standing.last_ok is None:
        lines.append("  it has never succeeded")
    else:
        lines.append(f"  last worked {standing.last_ok.strftime('%Y-%m-%d %H:%M')}")
    return lines


def sources_card(view: SourcesView) -> str:
    """What CROS is permitted to read automatically, and what it reads.

    Read-only except for the one command beside it, and the split is deliberate.
    Recording a grant is transcription of a reply - six fields, copied
    carefully, at a keyboard - and a phone is the wrong instrument for it.
    *Withdrawing* one is the opposite: it is urgent, it is one word of
    justification, and the moment it is needed is the moment somebody is
    holding a phone.
    """
    lines: list[str] = []
    if view.ingresses:
        lines.append(f"{len(view.ingresses)} way(s) in:")
        for standing in view.ingresses:
            lines.append("")
            lines.extend(_ingress_lines(standing))
        lines.append("")

    if not view.grants:
        lines.append(
            "Nothing is read automatically.\n"
            "\n"
            "The platforms that list clipping campaigns prohibit automated reading "
            "of their pages without their written consent, so CROS reads none of "
            "them until that consent is on file. Asking for it is a conversation, "
            "not a setting.\n"
            "\n"
            "When a reply arrives, record it at a keyboard:\n"
            "  python -m cros.cli.discover --grant DOMAIN --by ... --evidence ..."
        )
        return "\n".join(lines)

    lines.append(f"{len(view.grants)} platform(s) on file:")
    for grant in view.grants:
        status = "live"
        if grant.revoked_at is not None:
            status = f"withdrawn {grant.revoked_at.date()}"
        elif grant.expires_on is not None and view.today > grant.expires_on:
            status = f"expired {grant.expires_on}"
        lines.append("")
        lines.append(f"{grant.domain}  [{status}]")
        lines.append(f"  by {grant.granted_by} on {grant.granted_on}")
        lines.append(f"  {grant.requests_per_minute}/min, scope {' '.join(grant.scope_prefixes)}")
        if grant.revoked_reason:
            lines.append(f"  {grant.revoked_reason}")

    lines.append("")
    if view.listings:
        lines.append(f"{len(view.listings)} listing(s) swept:")
        lines.extend(f"  {listing}" for listing in view.listings)
    else:
        lines.append("No listings are configured, so nothing is swept.")

    lines.append("")
    lines.append("Stop reading a platform: /stopreading <domain> <reason>")
    return "\n".join(lines)


def accounts_card(views: list[AccountView]) -> str:
    """Every linked channel, and what each one still cannot answer.

    The unestablished fields are on the list rather than behind a per-account
    command, because the question an operator opens this to answer is "why did
    my campaign say I have no channel for it" - and the answer is usually a
    metric nobody typed in rather than a channel nobody made.
    """
    if not views:
        return (
            "No channels are linked, so every campaign fails eligibility before "
            "its requirements are read.\n" + _LINK_TELEGRAM_HINT
        )

    lines = [f"{len(views)} linked channel(s):"]
    for view in views:
        lines.append("")
        lines.append(f"{view.label}  [{view.health}]")
        if not view.allocatable:
            lines.append(
                f"  Health is {view.health}: fails every brief before any requirement is read."
            )
        if view.followers is not None:
            lines.append(f"  followers {view.followers:,}")
        if view.niches:
            lines.append(f"  niches {', '.join(view.niches)}")
        if view.unestablished:
            lines.append(f"  not established: {', '.join(view.unestablished)}")
        lines.append(f"  id {view.account_id}")
    return "\n".join(lines)


def linked_line(view: AccountView) -> str:
    """What to say when a channel has just been linked.

    It ends by naming the next command rather than congratulating anybody. A
    freshly linked channel is at ``UNKNOWN`` health and satisfies nothing, and
    the failure this exists to prevent is an operator creating the channel the
    card asked for, pressing RE-EVALUATE, and watching the campaign park again
    for a reason that is nowhere on the screen.
    """
    lines = [f"Linked {view.label} as {view.account_id}."]
    if view.allocatable:
        lines.append(f"Health {view.health}: it will be considered for allocation.")
    else:
        lines.append(
            f"Health is {view.health}, and only HEALTHY channels are allocated "
            "(SPEC 49), so this does not satisfy a campaign yet. When you are ready:"
        )
        lines.append("")
        lines.append(f"  /healthy {view.account_id} new channel for this campaign")
    if view.unestablished:
        lines.append("")
        lines.append(
            "Still not established: "
            + ", ".join(view.unestablished)
            + ". A brief testing one of those rejects this channel - unknown is not "
            "zero, and CROS does not guess a figure to clear a threshold."
        )
    return "\n".join(lines)


def post_card(view: PostView, now: datetime) -> str:
    """One publication attempt, in the state it is actually in.

    Two states reach a card and they ask for opposite things, so the card says
    different things in each. A ``PENDING`` post is a job: here is the caption,
    go and post it, then say where it landed. A ``LIVE`` post is a question: it
    has been up this long and this is what was last seen of it.

    The line this card exists for is the one about measurement. "Never
    measured" is printed in full rather than shown as a zero, because those are
    different facts, only one of them is true of a post nobody has opened yet,
    and the whole of M7 rests on not confusing them.
    """
    lines = [f"Post {_short(view.post_id)}", f"State: {view.state}"]
    lines.append(f"Channel: {view.account_label}")
    if view.campaign_title:
        lines.append(f"Campaign: {view.campaign_title}")
    if view.url:
        lines.append(f"Live at: {view.url}")

    age = view.age_days(now)
    if age is not None:
        lines.append(f"Published: {age}d ago")

    if view.state == PostState.PENDING:
        lines.append("")
        lines.append(_PENDING_INSTRUCTION)
        if view.caption:
            lines.append("")
            lines.append("Caption prepared for it:")
            lines.append(_clip(view.caption))
        lines.append("")
        lines.append(f"{_PACKAGE_HINT} {view.post_id}")
    else:
        lines.append("")
        lines.append(_measurement_line(view, now))

    if view.state_reason:
        lines.append("")
        lines.append(_clip(view.state_reason))

    lines.append("")
    lines.append(f"id {view.post_id}")
    return "\n".join(lines)


def _measurement_line(view: PostView, now: datetime) -> str:
    """What is known about how this post has done, or that nothing is.

    Never a zero for an unmeasured post. Silence is not zero (M7): a post with
    no observations has not done badly, it has not been looked at, and the
    median every future forecast is computed from would be dragged down by a
    row that said otherwise.
    """
    if view.last_views is None:
        return "Never measured. Nothing is known about how it has done."

    ago = view.measured_days_ago(now)
    when = "today" if ago == 0 else f"{ago}d ago"
    seen = f"Last seen at {view.last_views:,} views ({when}, {view.observations} observation(s))."
    if view.reachable is not False:
        return seen
    # The count is still printed. It is a true reading of a counter, and
    # hiding it would leave the operator unable to tell a post that went
    # private yesterday from one that went private before anybody saw it.
    # What follows says what the count is a count of.
    return (
        f"{seen}\n"
        f"{view.platform} says it is {view.visibility}: nobody but you can open "
        "it, so those are your own views. It counts for nothing until you change "
        "that on the platform."
    )


def publish_queue_summary(clips: list[ClipView], posts: list[PostView]) -> str:
    """What publication is waiting on, split by what it is waiting for.

    Two lists and not one, because they are two different jobs: a clip needs a
    channel chosen, and a post needs somebody to go and upload a file. Merging
    them into a single "publishing" count would hide which of the two the
    operator is actually being asked for.
    """
    if not clips and not posts:
        return (
            "Nothing is waiting to be published.\n"
            "Approved clips appear here; approve one from /clips."
        )

    lines: list[str] = []
    if clips:
        lines.append(f"{len(clips)} approved clip(s) with no channel chosen yet:")
        lines.extend(
            f"- {_short(view.clip_id)}  {view.content_type}"
            f"{'' if view.campaign_title is None else '  ' + view.campaign_title}"
            for view in clips
        )
    if posts:
        if lines:
            lines.append("")
        lines.append(f"{len(posts)} prepared post(s) waiting to be uploaded:")
        lines.extend(
            f"- {_short(view.post_id)}  {view.account_label}"
            f"{'' if view.campaign_title is None else '  ' + view.campaign_title}"
            for view in posts
        )
    return "\n".join(lines)


def live_queue_summary(views: list[PostView], now: datetime) -> str:
    """Live posts, longest unmeasured first - which is how they are ordered.

    The count of never-measured posts is called out on its own because it is
    the number that decides whether the system can forecast anything at all: an
    expected value is computed from mature observations, and a post nobody has
    opened contributes none however old it is.
    """
    if not views:
        return "No posts are live.\nA post appears here once you confirm it went up, from /publish."

    never = sum(1 for view in views if view.last_views is None)
    unreachable = [view for view in views if view.reachable is False]
    lines = [f"{len(views)} live post(s):"]
    for view in views:
        parts = [_short(view.post_id), view.account_label]
        age = view.age_days(now)
        if age is not None:
            parts.append(f"{age}d old")
        parts.append("never measured" if view.last_views is None else f"{view.last_views:,} views")
        if view.reachable is False:
            # Beside the view count rather than under it, because it is the
            # word that says what that count means: 5 views on a private post
            # is not a small audience, it is the owner's own replays.
            parts.append(f"({view.visibility})")
        lines.append("- " + "  ".join(parts))

    if never:
        lines.append("")
        lines.append(
            f"{never} of these has never been measured. "
            "Nothing can be forecast from a post nobody has opened."
        )
    if unreachable:
        lines.append("")
        lines.append(
            f"{len(unreachable)} nobody can watch. Change that on the platform, "
            "not here - CROS reads the audience, it cannot set it. The next "
            "reading puts the post back in the history by itself."
        )
    return "\n".join(lines)


#: What each bucket is called on the card, and the command that clears it. The
#: order is the order the work is done in: a campaign nobody approved produces
#: no clips, and a clip nobody watched reaches no channel.
_WAITING_LABELS: Final[tuple[tuple[str, str, str], ...]] = (
    ("campaigns", "campaign(s) to decide", "/queue"),
    ("clips", "clip(s) to watch", "/clips"),
    ("channels", "approved clip(s) with no channel", "/publish"),
    ("uploads", "post(s) prepared and not up yet", "/publish"),
    ("unreachable", "live post(s) nobody can watch", "/posts"),
    ("unmeasured", "live post(s) nobody has measured", "/posts"),
)


def waiting_card(waiting: Waiting, now: datetime) -> str:
    """What is blocked on a person, and how long it has been.

    Deliberately not a to-do list with priorities on it. Every line here is a
    decision only the operator can take, and ranking them would be CROS having
    an opinion about which of their afternoons is worth more - which is exactly
    the judgement it does not have. The order is causal, not preferential.

    The days are what make this worth sending twice. A count on its own is the
    same sentence every morning, and the operator learns to stop opening it;
    "3 days" becoming "4 days" is new information about the same backlog, and
    it is the information that eventually makes them act.
    """
    if waiting.is_quiet:
        return (
            "Nothing is waiting for you.\n"
            "That is not the same as nothing to do - it means every decision "
            "CROS can only ask you for has been answered."
        )

    lines = [f"{waiting.total} thing(s) waiting for you:"]
    for name, label, command in _WAITING_LABELS:
        bucket = getattr(waiting, name)
        if not bucket.count:
            continue
        days = bucket.days_waiting(now)
        waited = "today" if days == 0 else f"oldest {days}d"
        lines.append(f"- {bucket.count} {label}  ({waited})  {command}")

    return "\n".join(lines)


#: What each fault is called, and where to go and look at it. The order is how
#: far the work got before it stopped - an asset that never ingested cost a
#: download, a payout that never arrived cost everything upstream of it.
_BROKEN_LABELS: Final[tuple[tuple[str, str, str], ...]] = (
    ("sources", "way(s) in that have stopped working", "/sources"),
    ("assets", "asset(s) that failed to ingest", "cli.assets --list"),
    ("clips", "clip(s) that failed QC or upload", "/clips"),
    ("posts", "post(s) the platform refused", "/posts"),
    ("submissions", "submission(s) the campaign rejected", "cli.measure --submissions"),
    ("payouts", "payout(s) missing or disputed", "cli.measure --payouts"),
    ("accounts", "channel(s) in quarantine", "/accounts"),
)


def broken_card(broken: Broken, now: datetime) -> str:
    """What stopped, and how long ago it stopped.

    The counterpart of :func:`waiting_card`, and the difference is in the last
    column: a waiting line names the command that *clears* it, and a broken line
    names the command that *shows* it. Nothing here is cleared by pressing
    anything, which is the honest shape - offering a button that only marks a
    failure as seen would turn a fault into a chore.

    Days are printed for the same reason as on the waiting card, and they carry
    more here: a fault nobody has looked at for nine days is a different fact
    from the same fault yesterday, and it is the one that should be uncomfortable
    to read.
    """
    if broken.is_quiet:
        return "Nothing has failed."

    lines = [f"{broken.total} thing(s) failed and nobody has dealt with them:"]
    for name, label, where in _BROKEN_LABELS:
        bucket = getattr(broken, name)
        if not bucket.count:
            continue
        days = bucket.days_waiting(now)
        since = "today" if days == 0 else f"oldest {days}d"
        lines.append(f"- {bucket.count} {label}  ({since})  {where}")

    return "\n".join(lines)


def runway_card(runway: Runway | None) -> str:
    """What is about to run out of money, and nothing else.

    Silent when nothing needs a top-up - unlike the two cards beside it, which
    say so out loud. The difference is what an empty answer means: "nothing has
    failed" is worth reading because a failure could have happened, whereas
    "every provider has credit" is the ordinary state of a working system, and
    a line saying so every day is the noise this digest is designed against.

    A provider nobody has recorded a balance for is named separately. It is not
    an emergency, but it is the reason there is no warning to give, and an
    operator who believes they are being watched should be told they are not.
    """
    if runway is None:
        return ""

    lines: list[str] = []
    for provider in runway.needing_top_up:
        if provider.is_exhausted:
            lines.append(f"- {provider.provider}: out of credit. Calls are failing now.")
            continue
        days = provider.days_left
        left = provider.remaining
        amount = f"{left.currency} {left.amount:.2f}" if left else "?"
        when = "today" if days == 0 else f"about {days} day(s)"
        lines.append(f"- {provider.provider}: {amount} left, {when} at the current rate.")

    if not lines:
        return ""

    unknown = ", ".join(p.provider for p in runway.unknown)
    if unknown:
        lines.append(f"(No balance on file for: {unknown} - nothing is watching those.)")

    return "\n".join(["Top up before it stops:", *lines])


def announcement_card(batch: Batch, now: datetime) -> str:
    """What just happened, as one message.

    Counts rather than one line per event: ten clips finishing is "10 clips
    ready to watch", because ten identical lines is the shape a phone learns to
    swipe away. The loud ones lead - money and safety - whatever order they
    arrived in.

    A single event of a kind carries its own reason, because "1 campaign
    refused by a gate" without saying which is a message that forces a second
    command. Several of a kind do not: five reasons is a wall.
    """
    lines: list[str] = ["Since the last message:"]
    detail_by_type = {a.event_type: a.detail for a in batch.announcements}

    for event_type, count in batch.ordered():
        line = f"- {announcement_label(event_type, count)}"
        detail = detail_by_type.get(event_type, "")
        if count == 1 and detail:
            line = f"{line}: {detail}"
        lines.append(line)

    if batch.overflow:
        lines.append("")
        lines.append(
            f"({batch.overflow} more not listed - they are still on file and "
            "come in the next message.)"
        )

    return "\n".join(lines)


def credits_card(runway: Runway) -> str:
    """Every paid provider, whether or not it needs anything.

    The asked-for version of :func:`runway_card`, and it differs in one way:
    this one lists providers that are fine, because somebody who typed
    ``/credits`` wants the whole picture rather than only the alarming part of
    it. The digest is the opposite - it says nothing unless something changed.

    Local FFmpeg and local Whisper are absent by construction: the store lists
    only providers that have cost something, and a panel with four lines of
    "free, forever" above the one that matters is a panel nobody reads.
    """
    if not runway.providers:
        return (
            "Nothing has cost anything yet, so there is nothing to top up.\n"
            "This fills in the first time a paid provider is called."
        )

    lines: list[str] = []
    for provider in runway.providers:
        left = provider.remaining
        if provider.refused_at is not None:
            # **Before the balance, and regardless of it.** The provider
            # refusing outranks any figure - including no figure at all, which
            # is the case this line exists for: an account nobody ever recorded
            # a balance for would otherwise print "no balance on file" while
            # every call was failing for want of payment.
            lines.append(
                f"- {provider.provider}: OUT OF CREDIT - refused a call on "
                f"{provider.refused_at:%Y-%m-%d %H:%M} UTC. Top up, then "
                f"/topup {provider.provider} <amount> to clear this."
            )
            continue
        if left is None:
            lines.append(
                f"- {provider.provider}: no balance on file. "
                f"Record one with /topup {provider.provider} <amount>"
            )
            continue

        burn = provider.daily_burn
        rate = f"{burn.amount:.4f}/day" if burn else "rate not measurable yet"
        days = provider.days_left
        if provider.is_exhausted:
            horizon = "OUT OF CREDIT"
        elif days is None:
            horizon = "runway unknown"
        else:
            horizon = f"~{days}d left"
        flag = "  <- top up" if provider.needs_top_up else ""
        lines.append(
            f"- {provider.provider}: {left.currency} {left.amount:.2f} left, "
            f"{rate}, {horizon}{flag}"
        )

    lines.append("")
    lines.append(
        "Balances are what you last told CROS; the spend against them is measured. "
        "Update one with /topup <provider> <amount>."
    )
    return "\n".join(["What the paid providers have left:", *lines])


def attention_card(attention: Attention, now: datetime, *, queues: bool = True) -> str:
    """The one message the nudge sends: decisions first, then faults.

    Decisions first because they are the ones the operator can finish from the
    phone in the next minute, and a message that opens with something unfixable
    is a message that gets read later. The faults follow under their own
    heading rather than mixed in, so a glance can tell "four things need me"
    from "four things are broken" without reading the lines.

    When one half is empty the message says so in one line rather than
    omitting the heading: "Nothing has failed" is worth reading, and a card
    that simply stopped mentioning failures would be indistinguishable from a
    card that had stopped checking.
    """
    parts = []
    if queues:
        parts.append(waiting_card(attention.waiting, now))
    # Omitted rather than rendered empty when the caller has dropped the
    # queues. "Nothing is waiting for you" beside a hundred undecided
    # campaigns would be false, and a card that lies once is a card nobody
    # trusts twice - see `Attention.faults_only`.
    parts.append(broken_card(attention.broken, now))
    money = runway_card(attention.runway)
    if money:
        # Last, and only when it has something to say. It is the least urgent
        # of the three on most days and the most urgent on one of them, which
        # is exactly what a count of days remaining is for.
        parts.append(money)
    return "\n\n".join(parts)


def publish_choice_card(clip: ClipView, choices: list[ChannelChoice]) -> str:
    """An approved clip, and the question of which channel it goes out as.

    Written as a question rather than a summary, because that is the whole of
    what the card asks. Nothing in CROS *chooses* a channel for a clip, so this
    is a decision only the operator can make - and a card that hid it behind a
    single "Publish" button would be making it for them.

    What the card does do is stop offering the wrong ones. A channel the brief
    rejects is listed with the reason rather than dropped, because a card that
    silently showed one button where the operator expected four is a card that
    looks broken; naming the three tells them whether to fix a follower count or
    pick a different channel.
    """
    offered = [choice for choice in choices if choice.offered]
    refused = [choice for choice in choices if not choice.offered]

    lines = [f"Clip {_short(clip.clip_id)} is approved and ready to go out."]
    if clip.campaign_title:
        lines.append(f"Campaign: {clip.campaign_title}")
    made_of = [clip.content_type]
    if clip.template:
        made_of.append(clip.template)
    lines.append(f"Made as: {' - '.join(made_of)}")

    lines.append("")
    if offered:
        lines.append("Which channel should it be posted as?")
    elif refused:
        # A different dead end from the one below, and it needs different words:
        # channels exist and are fit to publish, but none of them is what this
        # advertiser asked for. Saying "no channel may be published as" here
        # would send the operator to /healthy, which would change nothing.
        lines.append(
            "No linked channel meets this campaign's requirements, so there is "
            "nothing to post it as."
        )
        # Named because half of these are a data gap rather than a real
        # mismatch: a niche or a follower count nobody typed in fails a stated
        # requirement exactly as a wrong one does, and the operator cannot tell
        # which from the sentence alone without being told where to look.
        lines.append(_FIT_HINT)
    else:
        # Every channel starts at UNKNOWN health and UNKNOWN may not be
        # published as (SPEC 29, SPEC 49), so a card with no buttons and no
        # explanation would read as a bug rather than as the answer it is.
        lines.append(_NO_PUBLISHABLE_ACCOUNT)

    if refused:
        lines.append("")
        lines.append("Not offered for this campaign:")
        for choice in refused:
            lines.append(f"  {choice.account.label} - {_clip(str(choice.refusal))}")

    lines.append("")
    lines.append(f"id {clip.clip_id}")
    return "\n".join(lines)


def prepared_lines(prepared: dict[str, object]) -> list[str]:
    """The package a preparation produced, as a card an operator can work from.

    The same three things ``cros.cli.publish --prepare`` prints, in the same
    order, because they are the deliverable of assisted mode: where the file is,
    what to type under it, and what to do. A phone that showed less than the
    terminal would make the terminal the real interface and this a shortcut to
    it.

    The link is shown exactly as it was signed. It points at whatever
    ``CROS_S3_PUBLIC_ENDPOINT`` says, which on a laptop is a loopback address
    that a phone cannot open - and the honest failure is a link that plainly
    does not work rather than one rewritten into something the object store
    would refuse to sign for.
    """
    lines = [
        f"Prepared as post {_short(uuid.UUID(str(prepared['post_id'])))} "
        f"on {prepared.get('platform')}.",
        "",
        "Nothing is public yet. You post it:",
    ]

    media_url = prepared.get("media_url")
    if media_url:
        lines.extend(["", "The file:", str(media_url)])

    caption = str(prepared.get("caption") or "")
    lines.extend(["", "Caption:"])
    lines.append(
        caption
        # An empty caption is a real answer and it is said out loud. It means
        # the brief mandated no wording, not that CROS forgot to produce any -
        # and a card that showed a blank line would look like the second.
        if caption
        else "(the brief mandates none - write your own)"
    )

    instructions = prepared.get("instructions") or []
    if isinstance(instructions, list) and instructions:
        lines.append("")
        lines.extend(str(step) for step in instructions)

    tail = ["", "When it is up, press the button on the card below."]
    clauses = prepared.get("unenforced_clauses") or []
    if isinstance(clauses, list) and clauses:
        spent = len("\n".join(lines + tail)) + 2
        lines.extend(
            _obligation_lines(
                [str(clause) for clause in clauses],
                post_id=str(prepared["post_id"]),
                budget=_MAX_MESSAGE - spent,
            )
        )

    lines.extend(tail)
    return lines


def _obligation_lines(clauses: list[str], *, post_id: str, budget: int) -> list[str]:
    """What the brief demands that CROS does not do, on the card that publishes.

    The campaign card showed these when the campaign was approved. That was
    days ago and on another screen, and several of them - a link in the bio, a
    pinned comment a brief makes a condition of payout - can only be honoured
    in the minute after the post goes up. An obligation read on Tuesday is not
    an obligation met on Thursday.

    This is the one place in the module that will drop content rather than
    split it, and the reason is that it has no second message to split into:
    ``press()`` answers a button with one message. So the ones that do not fit
    are *counted* and the terminal that holds all of them is named - a card
    that silently ended early would be the failure this whole line of work
    exists to close, committed by the code closing it.
    """
    header = [
        "",
        f"{len(clauses)} thing(s) this brief requires that CROS does not do.",
        "Some are only possible now, in the minute after you post:",
    ]
    shown: list[str] = []
    used = len("\n".join(header)) + 1
    for clause in clauses:
        bullet = f"- {' '.join(clause.split())}"
        # 90 characters of headroom for the "and N more" line this may need.
        if used + len(bullet) + 1 > budget - 90:
            break
        shown.append(bullet)
        used += len(bullet) + 1

    if len(shown) == len(clauses):
        return header + shown
    return [
        *header,
        *shown,
        f"...and {len(clauses) - len(shown)} more, all of them here:",
        f"  python -m cros.cli.publish --package {post_id}",
    ]


def answered_line(spec: PromptSpec, value: object, entity_id: uuid.UUID) -> str:
    """Confirmation that a typed answer landed, echoing what was recorded.

    The value is echoed back deliberately. It was typed on a phone, with a
    thumb, and this is the one moment an operator can see what CROS actually
    stored before it becomes a number something is forecast from.
    """
    shown = f"{value:,}" if isinstance(value, int) else str(value)
    return f"{spec.label}: recorded {shown}\nfor {spec.entity_type} {_short(entity_id)}"


def rejected_answer_line(error: CrosError) -> str:
    """A typed answer that was not accepted, and what to send instead.

    It ends by saying the question is still open, because it is. Parsing
    happens before the token is claimed, so a mistyped number costs this
    message and nothing else - and an operator who believes they have burnt the
    card goes looking for a way to get another one, of which there is none.
    """
    lines = [f"Not recorded: {error.message}"]
    remediation = error.context.get("remediation")
    if remediation:
        lines.append(str(remediation))
    lines.append("")
    lines.append("Reply to the same message again with the right value.")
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
        # Both, deliberately. The card is read on a phone and at a terminal,
        # and an instruction naming only the other one is an instruction the
        # reader cannot follow from where they are.
        lines.append(_LINK_TELEGRAM_HINT)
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
        if score.payout_model is PayoutModel.TIERED:
            # Never as a bare rate. A ladder's entry band is the *lowest* thing
            # a clip can earn, and printing it the way a flat rate is printed
            # invites the operator to multiply it by a view count and believe
            # the answer.
            lines.append(
                f"Pays {_amount(score.revenue_per_unit.amount)} {score.currency} "
                "per thousand views in the entry band, rising with the ladder"
            )
            ladder = next((f for f in score.factors if f.code == "payout_tiered"), None)
            if ladder is not None:
                lines.append(ladder.label)
        else:
            lines.append(
                f"Pays {_amount(score.revenue_per_unit.amount)} {score.currency} "
                f"{payout_unit_phrase(score.payout_model)}"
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


def sweep_card(report: SweepWorkReport) -> str:
    """What the automation has been doing, in one screen.

    The one line worth reading is a campaign near the top of the ranking with
    attempts and no movement: the machine is spending the operator's budget on
    something that is not working, and that is a decision to take rather than a
    statistic to admire.

    Shortened for a phone. The CLI prints every campaign; this prints the ones
    that have had work spent on them, longest bar first within each tier, and
    says how many it left out.
    """
    if not report.work:
        return f"The sweeper has picked nothing up in {report.days} day(s)."

    lines = [
        f"{report.attempts} sweep attempt(s) in {report.days} day(s), "
        f"over {len(report.work)} campaign(s).",
        f"{report.moved} moved something; {report.stalls} stalled.",
        "",
    ]
    for item in report.work[:_SWEEP_LINES]:
        earned = "not measured" if item.earned is None else str(item.earned)
        lines.append(f"{item.title[:38]}")
        lines.append(
            f"  {item.verdict} - {item.attempts} attempt(s), "
            f"{item.moved} moved, {item.stalls} stalled - {earned}"
        )
        if item.last_stall:
            lines.append(f"  stuck on: {item.last_stall[:120]}")
    if len(report.work) > _SWEEP_LINES:
        lines.append(f"... and {len(report.work) - _SWEEP_LINES} more.")

    if report.every_move_inferred:
        # Found by reading a real card. Nothing here recorded a stall, so the
        # whole "moved" column is the inference and none of it is a reading -
        # and the first real report said "53 moved, 0 stalled" over a window
        # that included 21 attempts which had all failed, before the sweeper
        # started writing stalls down. A number whose derivation is invisible
        # is the one thing this system is built not to print.
        lines.append("")
        lines.append(
            "Nothing here recorded a stall, so every 'moved' above is inferred: an "
            "attempt with no stall beside it counts as movement - including any made "
            "before the sweeper began writing stalls down."
        )

    if not report.anything_measured:
        lines.append("")
        lines.append(
            "Nothing here has earned anything anybody has recorded - which is not "
            "the same as earning nothing. Record a payout and this column fills in."
        )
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


def applied_line(spec: ActionSpec, title: str, from_state: str, to_state: str) -> str:
    """Confirmation of an action that landed.

    Takes the title rather than a view: campaigns and clips are both pressed
    through this, and the only thing it ever wanted from a ``CampaignView`` was
    one string.
    """
    return f"{spec.label}: {title}\n{from_state} -> {to_state}"


def refusal_line(error: CrosError) -> str:
    """Why a press did nothing, in words rather than in an error code.

    Each of these is a real thing that happens to a real operator, and the
    difference between them is what they should do next: press the other
    button, ask for a fresh card, or release the kill switch.
    """
    noun, command = _entity_words(error)
    if isinstance(error, ActionAlreadyConsumedError):
        return f"That button has already been used. Ask for a fresh card with {command}."
    if isinstance(error, ActionExpiredError):
        return f"That button has expired. Ask for a fresh card with {command}."
    if isinstance(error, ActionStateMismatchError):
        actual = error.context.get("actual", "another state")
        return f"Too late - the {noun} has moved on and is now in {actual}. Nothing was changed."
    if isinstance(error, KillSwitchActiveError):
        return (
            "The kill switch is active, so nothing may advance. "
            "Release it with /resume <reason> first."
        )
    return f"Refused: {error}"


# =============================================================================
# Helpers
# =============================================================================


def _entity_words(error: CrosError) -> tuple[str, str]:
    """What to call the thing, and where to get another card for it.

    Defaults to the campaign wording, which is what every refusal said before
    clips had cards: an error carrying no entity type is one raised on the path
    that only ever handled campaigns.
    """
    entity_type = error.context.get("entity_type")
    if entity_type == CLIP_ENTITY:
        return "clip", "/clips"
    if entity_type == POST_ENTITY:
        # Two commands, because a post is reached from a different one either
        # side of going live, and naming only one of them sends half the
        # refusals somewhere with no answer on it.
        return "post", "/publish or /posts"
    return "campaign", "/queue"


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


def _short(entity_id: uuid.UUID) -> str:
    """The first block of a UUID, for a heading.

    Only ever beside the full id, which is on the card's last line. A shortened
    id is for a human to recognise a card by; it is never what anything is
    looked up with, and nothing is offered a way to type one.
    """
    return str(entity_id).split("-", 1)[0]


def _size(size_bytes: int | None) -> str | None:
    """Megabytes to one decimal, or ``None`` for an unmeasured file.

    Powers of 1024, matching what the operating system on the other end of a
    download will say. Zero bytes is reported rather than hidden: a rendered
    clip of zero bytes is a fact worth putting in front of somebody.
    """
    if size_bytes is None:
        return None
    return f"{size_bytes / (1024 * 1024):.1f} MB"
