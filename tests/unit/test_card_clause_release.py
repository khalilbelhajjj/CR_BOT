"""A person's release of a brief's unparsed clauses reaches the board card.

Operator decision, 2026-10-23: the risk gate already honoured
``risk:unparsed_clauses``, the card did not, so a campaign whose clauses had
been read and released still printed SPEC_INCOMPLETE for ever. The release is
scoped to the brief's text: an edited brief has clauses nobody has read.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from cros.core.domain.rules_spec import RulesSpec
from cros.infrastructure.postgres.decisions import DecisionContext, card_for
from cros.infrastructure.postgres.models import Campaign

NOW = datetime(2026, 10, 23, 12, 0, tzinfo=UTC)


def _campaign(content_hash: str) -> Campaign:
    return Campaign(
        id=uuid.uuid4(),
        source="test",
        external_id="ext",
        title="A campaign",
        raw_brief="Clip the podcast. Put the link in your bio.",
        content_hash=content_hash,
        state="REVIEW_REQUIRED",
        extra={},
    )


SPEC = RulesSpec(unparsed_clauses=("Put the link in your bio.",))


def _codes(campaign: Campaign, context: DecisionContext) -> list[str]:
    return [blocker.code for blocker in card_for(campaign, SPEC, None, context).blockers]


def test_unread_clauses_block_the_card() -> None:
    campaign = _campaign("a" * 64)
    assert "SPEC_INCOMPLETE" in _codes(campaign, DecisionContext(now=NOW))


def test_clauses_a_person_released_no_longer_block_it() -> None:
    campaign = _campaign("a" * 64)
    context = DecisionContext(now=NOW, clauses_released=frozenset({(campaign.id, "a" * 64)}))
    assert "SPEC_INCOMPLETE" not in _codes(campaign, context)


def test_a_release_of_the_old_text_does_not_cover_an_edited_brief() -> None:
    campaign = _campaign("b" * 64)
    context = DecisionContext(now=NOW, clauses_released=frozenset({(campaign.id, "a" * 64)}))
    assert "SPEC_INCOMPLETE" in _codes(campaign, context)
