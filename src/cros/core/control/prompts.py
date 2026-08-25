"""Questions a card may ask, and what an answer is allowed to be (SPEC 4).

Every other decision in CROS has moved to the phone by being a button, and two
have not: confirming a publication needs the URL the post lives at, and
recording an observation needs a view count. **A button carries no free text.**
The four canned clip rejections worked because a rejection has categories; a
link and a number have none, so no keyboard can be drawn for them.

A third has joined them since, and it is the reason a question can now be
asked about a *campaign*: releasing a deterministic ethical finding. The
canned-button trick that worked for clip rejections cannot work here - the
reason is the substance of the decision, not a category of it, and a release
recorded as "released from the card" is a release nobody can check later.

This module is the other half of the control vocabulary: an action that, when
pressed, *asks* instead of transitioning. Telegram's ``force_reply`` turns the
question into a message the operator's keyboard is already aimed at, and the
answer comes back attached to it - which is what makes the reply routable
without a session, a state machine or a "what were we talking about" table.

The safety property is the one :mod:`cros.core.control.actions` already has,
kept intact rather than re-argued:

* **The reply is a value, never a decision.** The stored token names the
  action, the entity and the state the entity must still be in; the operator's
  message supplies one field, of one declared kind, which is parsed here. There
  is no text an operator can send that names a target state, so there is no
  text that can invent a transition.
* **An answer is one-shot.** The token is consumed exactly once, by the same
  atomic claim a button uses. Two replies to the same question race and the
  database picks one.
* **A typo is not an answer.** Parsing happens *before* the token is claimed,
  so a malformed URL costs a sentence and the question stays live. This is the
  one place the reply flow deliberately differs from a button: pressing the
  wrong button is a decision and spends the token, mistyping a number is not.

Nothing here talks to a database, Telegram, or the tasks that do the work.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Final
from urllib.parse import urlparse

from cros.core.control.actions import (
    CAMPAIGN_ENTITY,
    CLIP_ENTITY,
    POST_ENTITY,
    ControlAction,
)
from cros.core.domain.enums import CampaignState, ClipState, PostState
from cros.core.errors import CrosError


class ReplyKind(StrEnum):
    """What an answer has to be, and therefore how it is read."""

    #: Where a post lives. The only handle CROS has on something it did not
    #: publish itself.
    URL = "url"
    #: A whole number of things that happened - views, so far.
    COUNT = "count"
    #: A sentence for the audit log, when what went wrong has no categories.
    REASON = "reason"


@dataclass(frozen=True, slots=True)
class PromptSpec:
    """One question, fully described.

    ``expected_state`` is load-bearing for the same reason it is on
    :class:`~cros.core.control.actions.ActionSpec`: it is written onto the
    issued token and checked when the answer arrives, so a question answered
    twenty minutes after somebody confirmed the same post at a terminal is
    refused against the state it was asked in.
    """

    action: ControlAction
    entity_type: str
    expected_state: str
    kind: ReplyKind
    #: What the button on the card says.
    label: str
    #: The question itself, sent as its own message with the keyboard aimed at
    #: it. One sentence: it is read on a phone with the keyboard already up,
    #: which leaves about three lines of screen.
    question: str
    #: Greyed-out text inside the input box. Telegram caps this at 64
    #: characters and shows it only on the reply, which makes it the right
    #: place for the format and the wrong place for the reason.
    placeholder: str
    #: Plain-language WHY for the audit log; the value answered is recorded
    #: separately.
    reason: str


#: Telegram's own limit on ``input_field_placeholder``.
MAX_PLACEHOLDER: Final[int] = 64

#: Long enough for any real post URL with tracking parameters, short enough
#: that a paste of something else is refused rather than stored.
MAX_URL: Final[int] = 2048

#: A reason is read by a human later; it is not a document.
MAX_REASON: Final[int] = 1000

#: Above this, a "view count" is a typo or a paste. The largest thing anybody
#: has posted has not had a hundred billion views, and a mis-keyed extra digit
#: silently poisons every median computed from it afterwards (M7).
MAX_COUNT: Final[int] = 100_000_000_000

#: Whitespace and underscores, which no locale uses as a decimal point and
#: which are therefore always safe to drop.
_SPACING = re.compile(r"[\s_]")

#: A number whose ``.`` or ``,`` group in threes, and only in threes:
#: ``12,345``, ``12.345``, ``1,234,567``. Anything else - ``12.5`` most of all -
#: is a decimal, and a view count is not a decimal. See :func:`_parse_count`.
_GROUPED = re.compile(r"^\d{1,3}(?:([.,])\d{3})*$")

#: What a platform shows instead of a number: ``12.3K``, ``4M``, ``1,2 Mio``.
#: Recognised only to be refused with the right sentence - see
#: :func:`_parse_count`.
_ROUNDED = re.compile(r"^\d+([.,]\d+)?\s*(k|m|b|mio|mrd|tn?)$", re.IGNORECASE)


PROMPT_SPECS: Final[Mapping[ControlAction, PromptSpec]] = {
    spec.action: spec
    for spec in (
        PromptSpec(
            action=ControlAction.CONFIRM_PUBLISHED,
            entity_type=POST_ENTITY,
            expected_state=PostState.PENDING,
            kind=ReplyKind.URL,
            label="✓ It is up - I have the link",
            question=(
                "Reply to this message with the URL of the post you just made.\n"
                "It is what measurement reads and what a dispute is argued from."
            ),
            placeholder="https://…",
            reason="Confirmed live by the operator from the card.",
        ),
        PromptSpec(
            action=ControlAction.PUBLISH_FAILED,
            entity_type=POST_ENTITY,
            expected_state=PostState.PENDING,
            kind=ReplyKind.REASON,
            label="✗ Could not post it",
            question=(
                "Reply to this message with what went wrong.\n"
                "This attempt ends here, so the sentence is the only record of why."
            ),
            placeholder="what went wrong",
            reason="Reported as not posted by the operator from the card.",
        ),
        PromptSpec(
            action=ControlAction.CLEAR_ETHICAL_FLAG,
            entity_type=CAMPAIGN_ENTITY,
            expected_state=CampaignState.REVIEW_REQUIRED,
            kind=ReplyKind.REASON,
            label="I looked - this flag is a false positive",
            question=(
                "Reply with what you checked, and the flag is released for this "
                "brief only.\nEvery gate then runs again, including the model."
            ),
            placeholder="what you checked",
            reason="A deterministic ethical finding released by the operator after review.",
        ),
        PromptSpec(
            action=ControlAction.OBSERVE_VIEWS,
            entity_type=POST_ENTITY,
            expected_state=PostState.LIVE,
            kind=ReplyKind.COUNT,
            label="Record views",
            question=(
                "Reply to this message with the view count showing now.\n"
                "The exact number from the analytics view, not the rounded one on the post."
            ),
            placeholder="e.g. 12345",
            reason="Observed by the operator and typed in from the card.",
        ),
    )
}


#: Which prompt a card offers for a clip that is ready to be handed to a human.
#: Empty today and kept as the place it would go: preparing a publication needs
#: an *account*, which is a choice from a closed set already in the database
#: and therefore a button, not a question.
_CLIP_PROMPTS: Final[tuple[PromptSpec, ...]] = ()


def prompt_for(action: ControlAction | str) -> PromptSpec | None:
    """The question this action asks, or ``None`` if it asks none.

    ``None`` rather than a raise: every pressed button is looked up here first,
    and an ordinary transition action legitimately has no prompt. An action
    this build does not know at all is caught by
    :func:`~cros.core.control.actions.spec_for` afterwards, which is where
    refusing belongs.
    """
    try:
        return PROMPT_SPECS.get(ControlAction(action))
    except ValueError:
        return None


def prompts_for(entity_type: str, state: str) -> tuple[PromptSpec, ...]:
    """Every question offerable to an entity sitting in ``state``.

    Declaration order, which is the order an operator should read them in. The
    confirmation comes before the failure for the same reason "Approve" comes
    before "Reject": the common answer should be the one nearest the thumb, and
    the one that ends something should not be.
    """
    return tuple(
        spec
        for spec in (*PROMPT_SPECS.values(), *_CLIP_PROMPTS)
        if spec.entity_type == entity_type and spec.expected_state == state
    )


def parse_reply(kind: ReplyKind, text: str) -> str | int:
    """Read one answer, or refuse it with something an operator can act on.

    Raises :class:`CrosError` for anything the kind does not accept. The caller
    must do this *before* claiming the token: a refusal here is a typo, and a
    typo must leave the question standing.
    """
    stripped = text.strip()
    if not stripped:
        raise CrosError("The reply was empty.", remediation="Send the value on its own.")

    if kind is ReplyKind.URL:
        return _parse_url(stripped)
    if kind is ReplyKind.COUNT:
        return _parse_count(stripped)
    return _parse_reason(stripped)


def _parse_url(text: str) -> str:
    """A URL CROS can go back to, and nothing else.

    Deliberately not a fetch and deliberately not an SSRF check: this string is
    stored and shown, never requested, and the module that guards outbound
    fetches is the one that should keep owning that. What is checked is that
    the thing is a locatable web address, because "posted somewhere" is the one
    confirmation the publisher refuses.
    """
    if len(text) > MAX_URL:
        raise CrosError(
            f"That is {len(text)} characters long; a post URL is not.",
            remediation="Send only the link, with nothing before or after it.",
        )
    if any(character.isspace() for character in text):
        raise CrosError(
            "That has a space in it, so it is not one URL.",
            remediation="Send only the link, with nothing before or after it.",
        )

    parsed = urlparse(text)
    if parsed.scheme not in ("http", "https"):
        raise CrosError(
            f"A post URL starts with http:// or https://, not {parsed.scheme or 'nothing'}.",
            remediation="Use the platform's own share or copy-link button.",
        )
    if not parsed.netloc:
        raise CrosError(
            "That URL names no site.",
            remediation="Use the platform's own share or copy-link button.",
        )
    return text


def _parse_count(text: str) -> int:
    """A whole number, and never a rounded one.

    The refusal of ``12.3K`` is the point of this function. Every platform
    shows a rounded count on the post itself, and expanding it here would be
    CROS writing down a number nobody measured - up to fifty views invented per
    observation, into the exact table M7 exists to keep honest. The exact
    figure is one screen away in the analytics view, and asking for it costs
    the operator a tap.
    """
    if _ROUNDED.match(text):
        raise CrosError(
            f"{text} is the rounded figure the post shows, not a count.",
            remediation=(
                "Open the analytics view for the exact number. CROS will not "
                "round it back up - a guessed view count is a number nobody measured."
            ),
        )

    # Spaces and underscores go first and unconditionally; no locale uses
    # either as a decimal point, so dropping them cannot change a number's
    # value.
    compact = _SPACING.sub("", text)

    # A `.` or `,` is only ever read as *grouping*, and only where it groups in
    # threes. The alternative is the same failure the rounded case has: `12.5`
    # would silently become 125, and CROS would have written down a number
    # nobody typed. Views are whole, so the honest answer to a decimal point is
    # to refuse it rather than to pick a reading of it.
    if compact.isdigit():
        digits = compact
    elif _GROUPED.match(compact):
        digits = compact.replace(".", "").replace(",", "")
    else:
        raise CrosError(
            f"{text!r} is not a whole number.",
            remediation="Send digits only, e.g. 12345.",
        )

    value = int(digits)
    if value > MAX_COUNT:
        raise CrosError(
            f"{value} is too large to be a view count; that looks like a typo.",
            remediation="Check the number and send it again.",
        )
    return value


def _parse_reason(text: str) -> str:
    if len(text) > MAX_REASON:
        raise CrosError(
            f"That is {len(text)} characters; keep it to {MAX_REASON}.",
            remediation="A sentence or two is what a person will read later.",
        )
    return text


__all__ = [
    "MAX_COUNT",
    "MAX_PLACEHOLDER",
    "MAX_REASON",
    "MAX_URL",
    "PROMPT_SPECS",
    "PromptSpec",
    "ReplyKind",
    "parse_reply",
    "prompt_for",
    "prompts_for",
]

# Imported for the closed-vocabulary test, which asserts every prompt's
# expected state is one an entity of that type can actually be in.
_ENTITY_STATES: Final[Mapping[str, type[StrEnum]]] = {
    POST_ENTITY: PostState,
    CLIP_ENTITY: ClipState,
    CAMPAIGN_ENTITY: CampaignState,
}
