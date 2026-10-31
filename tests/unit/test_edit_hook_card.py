"""The hook card the editor writes, and the two ways it is refused (SPEC 23).

The words on the card are the only text CROS burns into a video that a model
wrote. Everything else on the frame is either the transcript - what somebody
actually said - or the template's own fixed string. That makes the checks here
narrower than they look: the model is allowed to write the line, and it is not
allowed to write one nobody can read in the time it is up, or to leave it out
when the template it is cutting for burns one.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from cros.core.content.editor import PieceRole, Segment, SourceTranscript, parse_decision
from cros.core.errors import ProviderError

pytestmark = pytest.mark.unit

MIN_PIECE = Decimal("4")
MIN_TOTAL = Decimal("3")
MAX_TOTAL = Decimal("60")


def _source() -> SourceTranscript:
    """One file with four segments of six seconds each."""
    return SourceTranscript(
        number=1,
        label="funding-explainer.mp4",
        segments=tuple(
            Segment(
                index=index,
                start_s=Decimal(index * 6),
                end_s=Decimal((index + 1) * 6),
                text=f"sentence {index}",
            )
            for index in range(4)
        ),
    )


def _answer(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "premise": "The number first, then how it was reached.",
        "hook_card": "$9,650 in four days",
        "pieces": [
            {
                "source": 1,
                "first_segment": 0,
                "last_segment": 0,
                "role": PieceRole.HOOK.value,
                "why": "It opens on the number.",
            },
            {
                "source": 1,
                "first_segment": 3,
                "last_segment": 3,
                "role": PieceRole.SUBSTANCE.value,
                "why": "It says how the number was reached.",
            },
            {
                "source": 1,
                "first_segment": 2,
                "last_segment": 2,
                "role": PieceRole.PAYOFF.value,
                "why": "It closes on the consequence.",
            },
        ],
    }
    payload.update(overrides)
    return payload


def _parse(payload: dict[str, Any], *, max_hook_chars: int | None = 36) -> Any:
    return parse_decision(
        payload,
        sources=(_source(),),
        min_piece_s=MIN_PIECE,
        min_total_s=MIN_TOTAL,
        max_total_s=MAX_TOTAL,
        max_hook_chars=max_hook_chars,
    )


def test_the_hook_card_is_read_off_the_answer() -> None:
    decision = _parse(_answer())

    assert decision.hook_card == "$9,650 in four days"


def test_a_hook_longer_than_it_can_be_read_is_refused() -> None:
    """Refused rather than trimmed. The limit is a reading time expressed in
    characters, so cutting the sentence down produces a card that ends mid-word
    and the renderer burns it faithfully."""
    with pytest.raises(ProviderError, match="characters"):
        _parse(_answer(hook_card="x" * 37))


def test_the_longest_readable_hook_is_accepted() -> None:
    decision = _parse(_answer(hook_card="x" * 36))

    assert len(decision.hook_card) == 36


def test_a_missing_hook_is_refused_when_the_template_burns_one() -> None:
    """There is nowhere else to get the words: they are the clip's, and the
    model that chose the cuts is the only thing that has read the footage."""
    with pytest.raises(ProviderError, match="hook card"):
        _parse(_answer(hook_card="   "))


def test_no_card_is_asked_for_when_the_template_burns_none() -> None:
    """``None`` is not zero. A template with no card asks for no hook and
    enforces none, and an edit is not refused over a field nothing will read."""
    decision = _parse(_answer(hook_card=""), max_hook_chars=None)

    assert decision.hook_card == ""


def test_a_hook_is_still_kept_when_none_was_required() -> None:
    """Written but unenforced. The model answers the schema either way, and the
    words cost nothing to carry - a template change should not need a re-edit."""
    decision = _parse(_answer(), max_hook_chars=None)

    assert decision.hook_card == "$9,650 in four days"
