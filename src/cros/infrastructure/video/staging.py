"""One local copy of a source per process, shared by the probes that read it.

Each probe used to stage its own copy for each measurement, so that a probe
that fails cannot reach the code that produces the clip. That property holds
just as well for a shared copy nobody writes to, and the cost of the old way
was measured on 2026-11-14: a five-piece edit of a 2.2 GB livestream slice
copied the whole object out of storage four times per piece - loudness, faces,
salience, on-screen text - for a few seconds of each, 107-185 s a piece.

The copy is keyed on the object's key *and* its size and checksum, so an object
replaced under the same key is copied again rather than read stale. Only the
``keep`` most recent sources stay on disk, and a copy is never removed while a
reader still holds it.
"""

from __future__ import annotations

import os
import shutil
import tempfile
import threading
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Final

from cros.core.logging import get_logger
from cros.core.ports.storage import StorageProvider

logger = get_logger(__name__)

_COPY_CHUNK_BYTES: Final[int] = 8 * 1024 * 1024


class _Entry:
    def __init__(self, path: str) -> None:
        self.path = path
        self.readers = 0
        self.evicted = False


class SourceStaging:
    def __init__(self, *, keep: int = 1) -> None:
        self._keep = keep
        self._entries: OrderedDict[tuple[str, int, str], _Entry] = OrderedDict()
        self._lock = threading.Lock()

    @contextmanager
    def staged(self, storage: StorageProvider, storage_key: str) -> Iterator[str]:
        """The object on local disk, copied at most once while it is unchanged.

        Raises:
            OSError: the copy could not be made. Nothing is left behind and the
                next call copies again.
        """
        stored = storage.stat(storage_key)
        identity = (storage_key, stored.size_bytes, stored.checksum_sha256)
        with self._lock:
            entry = self._entries.get(identity)
            if entry is None:
                entry = _Entry(self._copy(storage, storage_key))
                self._entries[identity] = entry
            self._entries.move_to_end(identity)
            entry.readers += 1
            self._evict_beyond_keep()
        try:
            yield entry.path
        finally:
            with self._lock:
                entry.readers -= 1
                if entry.evicted and entry.readers == 0:
                    _remove(entry.path)

    def _copy(self, storage: StorageProvider, storage_key: str) -> str:
        descriptor, path = tempfile.mkstemp(suffix=".media")
        os.close(descriptor)
        try:
            with open(path, "wb") as handle:
                shutil.copyfileobj(storage.get(storage_key), handle, _COPY_CHUNK_BYTES)
        except BaseException:
            _remove(path)
            raise
        logger.info("staging.copied", storage_key=storage_key, path=path)
        return path

    def _evict_beyond_keep(self) -> None:
        while len(self._entries) > self._keep:
            _, oldest = self._entries.popitem(last=False)
            oldest.evicted = True
            if oldest.readers == 0:
                _remove(oldest.path)


def _remove(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:  # pragma: no cover - defensive
        logger.warning("staging.temp_file_not_removed", path=path)


#: The process's one cache. Probes share it, so an edit's pieces read one copy.
source_staging: Final[SourceStaging] = SourceStaging()
