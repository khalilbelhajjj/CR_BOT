"""One local copy of a source per process, shared by the probes that read it.

Measured 2026-11-14 on a 30-minute, 2.2 GB livestream slice: every piece of a
five-piece edit had its loudness, faces, salience and on-screen text measured,
and each probe copied the whole object out of storage to read a few seconds of
it - 107-185 s per piece, most of it copying.
"""

from __future__ import annotations

import io
import os
from pathlib import Path
from typing import BinaryIO

from cros.infrastructure.fakes.storage import InMemoryStorage
from cros.infrastructure.video.staging import SourceStaging

KEY = "assets/9f1c1f9e-0f5e-4f0a-9d3a-7c2b5f6a1e11/source"
OTHER = "assets/0b6d3c1a-2f44-4e8b-9a71-5d0c9e2f7a33/source"


class CountingStorage(InMemoryStorage):
    def __init__(self) -> None:
        super().__init__()
        self.gets = 0

    def get(self, key: str) -> BinaryIO:
        self.gets += 1
        return super().get(key)


def _storage(**objects: bytes) -> CountingStorage:
    store = CountingStorage()
    for key, payload in objects.items():
        store.put(key, io.BytesIO(payload), content_type="video/mp4")
    return store


def test_the_same_source_is_copied_once_for_every_probe_that_reads_it() -> None:
    store = _storage(**{KEY: b"source bytes"})
    staging = SourceStaging()

    with staging.staged(store, KEY) as first:
        assert Path(first).read_bytes() == b"source bytes"
    with staging.staged(store, KEY) as second:
        assert second == first

    assert store.gets == 1


def test_a_replaced_object_is_copied_again_rather_than_read_stale() -> None:
    store = _storage(**{KEY: b"first take"})
    staging = SourceStaging()
    with staging.staged(store, KEY):
        pass

    store.put(KEY, io.BytesIO(b"second take"), content_type="video/mp4")

    with staging.staged(store, KEY) as path:
        assert Path(path).read_bytes() == b"second take"
    assert store.gets == 2


def test_an_older_source_is_removed_when_a_new_one_takes_its_place() -> None:
    """A cache of one: a source is gigabytes, and an edit reads one at a time."""
    store = _storage(**{KEY: b"a", OTHER: b"b"})
    staging = SourceStaging(keep=1)
    with staging.staged(store, KEY) as old:
        pass

    with staging.staged(store, OTHER):
        assert not os.path.exists(old)


def test_a_copy_still_being_read_is_not_removed_under_its_reader() -> None:
    store = _storage(**{KEY: b"a", OTHER: b"b"})
    staging = SourceStaging(keep=1)

    with staging.staged(store, KEY) as reading:
        with staging.staged(store, OTHER):
            assert os.path.exists(reading)
        assert Path(reading).read_bytes() == b"a"
    assert not os.path.exists(reading)


def test_a_failed_copy_leaves_nothing_behind_and_is_retried() -> None:
    class Failing(CountingStorage):
        fail = True

        def get(self, key: str) -> BinaryIO:
            if self.fail:
                self.gets += 1
                raise OSError("connection reset")
            return super().get(key)

    store = Failing()
    store.put(KEY, io.BytesIO(b"bytes"), content_type="video/mp4")
    staging = SourceStaging()

    try:
        with staging.staged(store, KEY):
            raise AssertionError("a failed copy must not be yielded")
    except OSError:
        pass

    store.fail = False
    with staging.staged(store, KEY) as path:
        assert Path(path).read_bytes() == b"bytes"
