"""Identifier generation.

CROS uses UUIDv7 (RFC 9562) for every primary key: a 48-bit millisecond
timestamp followed by random bits. Unlike UUIDv4 it sorts by creation time,
which keeps B-tree indexes from fragmenting and makes audit tables naturally
ordered. Python 3.11 has no ``uuid.uuid7``, so it is implemented here.

Layout (128 bits):
    48 bits  unix_ts_ms
     4 bits  version (0b0111)
    12 bits  rand_a
     2 bits  variant (0b10)
    62 bits  rand_b
"""

from __future__ import annotations

import os
import uuid
from typing import Protocol, runtime_checkable

from cros.core.clock import Clock, SystemClock


def uuid7(timestamp_ms: int | None = None) -> uuid.UUID:
    """Generate a UUIDv7. ``timestamp_ms`` is only supplied by tests."""
    if timestamp_ms is None:
        timestamp_ms = int(SystemClock().now().timestamp() * 1000)
    if not 0 <= timestamp_ms < (1 << 48):
        raise ValueError(f"timestamp_ms out of range for UUIDv7: {timestamp_ms}")

    rand = int.from_bytes(os.urandom(10), "big")  # 80 random bits
    rand_a = (rand >> 62) & 0x0FFF  # 12 bits
    rand_b = rand & ((1 << 62) - 1)  # 62 bits

    value = timestamp_ms << 80
    value |= 0x7 << 76  # version 7
    value |= rand_a << 64
    value |= 0b10 << 62  # RFC 9562 variant
    value |= rand_b
    return uuid.UUID(int=value)


def uuid7_timestamp_ms(value: uuid.UUID) -> int:
    """Extract the embedded millisecond timestamp from a UUIDv7."""
    if value.version != 7:
        raise ValueError(f"Not a UUIDv7: version={value.version}")
    return value.int >> 80


@runtime_checkable
class IdGenerator(Protocol):
    def new_id(self) -> uuid.UUID: ...


class Uuid7Generator:
    """Production identifier generator."""

    __slots__ = ("_clock",)

    def __init__(self, clock: Clock | None = None) -> None:
        self._clock = clock or SystemClock()

    def new_id(self) -> uuid.UUID:
        return uuid7(int(self._clock.now().timestamp() * 1000))


class SequentialIdGenerator:
    """Deterministic generator for tests: 000...001, 000...002, ..."""

    __slots__ = ("_counter",)

    def __init__(self, start: int = 0) -> None:
        self._counter = start

    def new_id(self) -> uuid.UUID:
        self._counter += 1
        return uuid.UUID(int=self._counter)
