"""In-memory StorageProvider fake."""

from __future__ import annotations

import hashlib
import io
from datetime import UTC, datetime
from typing import BinaryIO

from cros.core.errors import ProviderError
from cros.core.ports.storage import StoredObject


class InMemoryStorage:
    """Dict-backed object storage.

    Presigned URLs are synthetic (``memory://...?expires=``) but carry a real
    TTL, so code that reasons about expiry can be exercised without MinIO.
    """

    def __init__(self, *, presign_ttl_seconds: int = 900) -> None:
        self._objects: dict[str, bytes] = {}
        self._meta: dict[str, StoredObject] = {}
        self._presign_ttl = presign_ttl_seconds

    def put(
        self,
        key: str,
        data: BinaryIO,
        *,
        content_type: str,
        metadata: dict[str, str] | None = None,
    ) -> StoredObject:
        payload = data.read()
        checksum = hashlib.sha256(payload).hexdigest()
        self._objects[key] = payload
        stored = StoredObject(
            key=key,
            size_bytes=len(payload),
            content_type=content_type,
            checksum_sha256=checksum,
            stored_at=datetime.now(UTC),
            metadata=metadata or {},
        )
        self._meta[key] = stored
        return stored

    def get(self, key: str) -> BinaryIO:
        if key not in self._objects:
            raise ProviderError("Object not found", key=key)
        return io.BytesIO(self._objects[key])

    def exists(self, key: str) -> bool:
        return key in self._objects

    def delete(self, key: str) -> None:
        self._objects.pop(key, None)
        self._meta.pop(key, None)

    def stat(self, key: str) -> StoredObject:
        if key not in self._meta:
            raise ProviderError("Object not found", key=key)
        return self._meta[key]

    def presigned_url(self, key: str, *, ttl_seconds: int | None = None) -> str:
        if key not in self._objects:
            raise ProviderError("Object not found", key=key)
        return f"memory://{key}?expires={ttl_seconds or self._presign_ttl}"

    def list_keys(self, prefix: str) -> list[str]:
        return sorted(k for k in self._objects if k.startswith(prefix))

    # --- Test helpers -------------------------------------------------------

    @property
    def object_count(self) -> int:
        return len(self._objects)

    def raw(self, key: str) -> bytes:
        return self._objects[key]
