"""When a live post is due to be measured again.

Pure, so every case here is checkable without a clock, a database or an API.

The two properties worth holding down are the ones that would otherwise
corrupt the record this exists to build: a post is never measured twice for
the same moment, and a machine that was switched off for a week does not come
back and manufacture a week of history in one second.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from cros.core.measurement.cadence import (
    DEFAULT_OFFSETS_MINUTES,
    due_offset,
    is_due,
    parse_offsets,
)

pytestmark = pytest.mark.unit

PUBLISHED = datetime(2026, 8, 26, 12, 0, tzinfo=UTC)
OFFSETS = (10, 60, 1440)


def _at(minutes: int) -> datetime:
    return PUBLISHED + timedelta(minutes=minutes)


class TestWhenNothingHasBeenMeasured:
    def test_a_post_younger_than_the_first_offset_is_not_due(self) -> None:
        assert not is_due(
            published_at=PUBLISHED,
            now=_at(9),
            observed_at=(),
            offsets_minutes=OFFSETS,
        )

    def test_the_first_offset_falls_due_when_its_moment_passes(self) -> None:
        assert (
            due_offset(
                published_at=PUBLISHED,
                now=_at(10),
                observed_at=(),
                offsets_minutes=OFFSETS,
            )
            == 10
        )

    def test_a_clock_behind_the_publication_measures_nothing(self) -> None:
        """A machine whose clock disagrees with the database is not a reason to
        record an observation of something that has not happened."""
        assert not is_due(
            published_at=PUBLISHED,
            now=PUBLISHED - timedelta(minutes=5),
            observed_at=(),
            offsets_minutes=OFFSETS,
        )


class TestCatchingUp:
    def test_a_week_of_missed_offsets_produces_one_observation(self) -> None:
        """The property that keeps a restart from manufacturing history.

        Nine offsets are behind this post. Recording nine snapshots would put
        nine rows in the record bearing the same instant and the same counter,
        which the median in ``measurement.history`` would then read as nine
        posts' worth of evidence rather than one reading.
        """
        offset = due_offset(
            published_at=PUBLISHED,
            now=_at(9 * 1440),
            observed_at=(),
            offsets_minutes=DEFAULT_OFFSETS_MINUTES,
        )

        assert offset == max(DEFAULT_OFFSETS_MINUTES)

    def test_the_largest_passed_offset_wins_not_the_smallest(self) -> None:
        assert (
            due_offset(
                published_at=PUBLISHED,
                now=_at(120),
                observed_at=(),
                offsets_minutes=OFFSETS,
            )
            == 60
        )


class TestWhatIsAlreadyRecorded:
    def test_an_observation_after_the_moment_covers_it(self) -> None:
        assert not is_due(
            published_at=PUBLISHED,
            now=_at(15),
            observed_at=(_at(11),),
            offsets_minutes=OFFSETS,
        )

    def test_a_later_observation_covers_the_offsets_it_overtook(self) -> None:
        """Measured late, but measured: the number read at T+70 includes
        everything up to T+60, so the earlier offset is satisfied rather than
        owed."""
        assert not is_due(
            published_at=PUBLISHED,
            now=_at(70),
            observed_at=(_at(70),),
            offsets_minutes=OFFSETS,
        )

    def test_the_next_offset_falls_due_after_the_last_observation(self) -> None:
        assert (
            due_offset(
                published_at=PUBLISHED,
                now=_at(1440),
                observed_at=(_at(70),),
                offsets_minutes=OFFSETS,
            )
            == 1440
        )

    def test_order_of_observations_does_not_matter(self) -> None:
        shuffled = (_at(1500), _at(11), _at(70))

        assert not is_due(
            published_at=PUBLISHED,
            now=_at(1600),
            observed_at=shuffled,
            offsets_minutes=OFFSETS,
        )


class TestReadingASchedule:
    def test_a_schedule_is_sorted_and_deduplicated(self) -> None:
        assert parse_offsets("60, 10,60 ,1440") == (10, 60, 1440)

    @pytest.mark.parametrize("bad", ["0", "-5", "soon", ""])
    def test_a_schedule_that_is_not_one_is_refused(self, bad: str) -> None:
        """Refused rather than repaired: silently dropping a bad entry leaves
        an operator believing they configured something they did not."""
        with pytest.raises(ValueError):
            parse_offsets(bad)

    def test_the_default_is_dense_early_and_sparse_late(self) -> None:
        """A short earns most of what it will earn on its first day. An even
        cadence would spend most of its requests learning nothing."""
        first_day = [m for m in DEFAULT_OFFSETS_MINUTES if m <= 1440]
        after = [m for m in DEFAULT_OFFSETS_MINUTES if m > 1440]

        assert len(first_day) > len(after)
        assert tuple(sorted(DEFAULT_OFFSETS_MINUTES)) == DEFAULT_OFFSETS_MINUTES
