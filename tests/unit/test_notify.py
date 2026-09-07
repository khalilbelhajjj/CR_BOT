"""What gets announced, and what deliberately does not.

"Notify me about everything" cannot be taken literally - one clip render writes
a dozen events and a metrics sweep writes one per live post per ten minutes - so
the value of this feature is entirely in the *editing*. These tests hold the
editorial decisions down, and the first one is the important one: a new event
type has to be classified, in one direction or the other, on purpose.

That guard exists because the failure it prevents is silent. An event type
added next month and left out of both maps would simply never be announced, and
nothing would say so.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from cros.core.domain.events import EventType
from cros.core.notify import ANNOUNCED, LOUD, NOT_ANNOUNCED, Announcement, Batch, label

pytestmark = pytest.mark.unit

NOW = datetime(2026, 9, 7, 12, 0, tzinfo=UTC)


def _batch(*pairs: tuple[EventType, int], overflow: int = 0) -> Batch:
    announcements = tuple(
        Announcement(event_type=event_type, occurred_at=NOW, detail=f"about {event_type.value}")
        for event_type, count in pairs
        for _ in range(count)
    )
    return Batch(
        announcements=announcements,
        overflow=overflow,
        counts=dict(pairs),
    )


class TestEveryEventTypeIsADecision:
    def test_nothing_is_unclassified(self) -> None:
        """The guard. A type in neither map is a type nobody chose to be silent
        about, and the only symptom would be a notification that never came."""
        unclassified = set(EventType) - set(ANNOUNCED) - set(NOT_ANNOUNCED)

        assert not unclassified, f"classify these in cros.core.notify: {unclassified}"

    def test_nothing_is_in_both(self) -> None:
        assert not set(ANNOUNCED) & set(NOT_ANNOUNCED)

    def test_every_exclusion_carries_its_reason(self) -> None:
        """The map holds prose rather than a bare set so that "why is this
        silent" is answered where the silence is decided."""
        assert all(reason.strip() for reason in NOT_ANNOUNCED.values())

    def test_every_announcement_has_both_number_forms(self) -> None:
        assert all(singular and plural for singular, plural in ANNOUNCED.values())

    def test_everything_loud_is_announced_at_all(self) -> None:
        assert set(ANNOUNCED) >= LOUD


class TestWhatIsIn:
    @pytest.mark.parametrize(
        "event_type",
        [
            EventType.PAYOUT_RECORDED,
            EventType.PUBLISHED,
            EventType.CAMPAIGN_DISCOVERED,
            EventType.PUBLISH_FAILED,
            EventType.BACKUP_FAILED,
            EventType.KILL_SWITCH_ACTIVATED,
            EventType.UNAUTHORISED_ACCESS_ATTEMPT,
        ],
    )
    def test_the_things_worth_a_message(self, event_type: EventType) -> None:
        assert event_type in ANNOUNCED

    @pytest.mark.parametrize(
        "event_type",
        [
            EventType.COST_RECORDED,
            EventType.METRIC_RECORDED,
            EventType.SWEEP_ATTEMPTED,
            EventType.QC_PASSED,
            EventType.TELEGRAM_ACTION_CONSUMED,
            EventType.BACKUP_COMPLETED,
        ],
    )
    def test_the_things_that_would_be_noise(self, event_type: EventType) -> None:
        assert event_type in NOT_ANNOUNCED

    def test_a_backup_failing_is_announced_and_its_success_is_not(self) -> None:
        """Found the hard way: this project ran with no backups at all for days
        because a required path was missing and nothing said so out loud."""
        assert EventType.BACKUP_FAILED in ANNOUNCED
        assert EventType.BACKUP_FAILED in LOUD
        assert EventType.BACKUP_COMPLETED in NOT_ANNOUNCED

    def test_an_override_of_a_gate_is_announced_even_though_the_operator_did_it(
        self,
    ) -> None:
        """An echo of the operator's own action, on purpose. The day it is not
        their action is the day it matters, and a channel that only reports
        surprises cannot report that one."""
        assert EventType.ETHICAL_FLAG_CLEARED in LOUD
        assert EventType.RISK_FACTOR_ACCEPTED in LOUD


class TestHowItReads:
    def test_one_of_something_is_singular(self) -> None:
        assert label(EventType.PUBLISHED, 1) == "1 post went live"

    def test_several_is_plural(self) -> None:
        assert label(EventType.PUBLISHED, 3) == "3 posts went live"

    def test_money_and_safety_lead(self) -> None:
        """A payout arriving and a channel quarantined should not be below four
        lines about clips, whatever order they were written in."""
        batch = _batch(
            (EventType.VIDEO_REVIEW_REQUESTED, 4),
            (EventType.PAYOUT_RECORDED, 1),
            (EventType.CAMPAIGN_DISCOVERED, 2),
        )

        first = batch.ordered()[0][0]

        assert first is EventType.PAYOUT_RECORDED

    def test_within_a_tier_the_bigger_count_leads(self) -> None:
        batch = _batch(
            (EventType.CAMPAIGN_DISCOVERED, 1),
            (EventType.VIDEO_REVIEW_REQUESTED, 6),
        )

        assert batch.ordered()[0][0] is EventType.VIDEO_REVIEW_REQUESTED

    def test_the_order_is_stable(self) -> None:
        """Otherwise the same batch reads differently twice and a test cannot
        assert on it."""
        pairs = ((EventType.CAMPAIGN_DISCOVERED, 2), (EventType.PUBLISHED, 2))

        assert _batch(*pairs).ordered() == _batch(*reversed(pairs)).ordered()


class TestEmptiness:
    def test_nothing_happened_is_empty(self) -> None:
        assert Batch().is_empty

    def test_an_overflow_alone_is_not_empty(self) -> None:
        """A capped catch-up that listed nothing must still produce a message
        saying how much it did not list."""
        assert not Batch(overflow=12).is_empty
