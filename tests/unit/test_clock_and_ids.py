"""Clock and identifier tests.

Time and identity are injected so that expiry, rate-limit windows and audit
ordering are deterministic under test rather than dependent on how fast the
suite happens to run.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from cros.core.clock import FrozenClock, SystemClock, ensure_utc
from cros.core.errors import CrosError
from cros.core.ids import (
    SequentialIdGenerator,
    Uuid7Generator,
    uuid7,
    uuid7_timestamp_ms,
)

pytestmark = pytest.mark.unit


class TestClock:
    def test_system_clock_is_utc_aware(self) -> None:
        now = SystemClock().now()
        assert now.tzinfo is not None
        assert now.utcoffset() == timedelta(0)

    def test_frozen_clock_does_not_move_on_its_own(self) -> None:
        clock = FrozenClock(datetime(2026, 1, 1, tzinfo=UTC))
        assert clock.now() == clock.now()

    def test_frozen_clock_advances_on_demand(self) -> None:
        clock = FrozenClock(datetime(2026, 1, 1, tzinfo=UTC))
        clock.advance(hours=2)
        assert clock.now() == datetime(2026, 1, 1, 2, 0, tzinfo=UTC)

    def test_frozen_clock_refuses_to_go_backwards(self) -> None:
        clock = FrozenClock(datetime(2026, 1, 1, tzinfo=UTC))
        with pytest.raises(CrosError):
            clock.advance(seconds=-1)

    def test_naive_datetime_is_refused(self) -> None:
        """An ambiguous timestamp in a system that decides deadlines is a bug."""
        with pytest.raises(CrosError, match="Naive"):
            ensure_utc(datetime(2026, 1, 1))

    def test_non_utc_is_normalised(self) -> None:
        from datetime import timezone

        moment = datetime(2026, 1, 1, 12, 0, tzinfo=timezone(timedelta(hours=5)))
        assert ensure_utc(moment) == datetime(2026, 1, 1, 7, 0, tzinfo=UTC)


class TestUuid7:
    def test_version_and_variant_are_rfc_compliant(self) -> None:
        value = uuid7()
        assert value.version == 7
        assert (value.int >> 62) & 0b11 == 0b10

    def test_embedded_timestamp_round_trips(self) -> None:
        stamp = 1_760_000_000_000
        assert uuid7_timestamp_ms(uuid7(stamp)) == stamp

    def test_ids_sort_by_creation_time(self) -> None:
        """The reason for choosing v7: index locality and natural audit order."""
        earlier = uuid7(1_000_000_000_000)
        later = uuid7(1_000_000_001_000)
        assert str(earlier) < str(later)

    def test_ids_are_unique(self) -> None:
        stamp = 1_760_000_000_000
        assert len({uuid7(stamp) for _ in range(1000)}) == 1000

    def test_out_of_range_timestamp_is_refused(self) -> None:
        with pytest.raises(ValueError):
            uuid7(1 << 48)

    def test_non_v7_timestamp_extraction_is_refused(self) -> None:
        import uuid as uuid_module

        with pytest.raises(ValueError):
            uuid7_timestamp_ms(uuid_module.uuid4())

    def test_generator_uses_the_injected_clock(self) -> None:
        clock = FrozenClock(datetime(2026, 1, 15, 12, 0, tzinfo=UTC))
        generated = Uuid7Generator(clock).new_id()
        assert uuid7_timestamp_ms(generated) == int(clock.now().timestamp() * 1000)

    def test_sequential_generator_is_deterministic(self) -> None:
        generator = SequentialIdGenerator()
        assert generator.new_id().int == 1
        assert generator.new_id().int == 2
