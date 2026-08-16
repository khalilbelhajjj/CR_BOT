"""Object storage port (SPEC 23, SPEC 37).

Buckets are private. Media is never served by a public URL; readers get a
short-lived presigned URL instead (SPEC 39 - a clip under review is not public
information, and a leaked permanent link outlives the review).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import BinaryIO, Protocol, runtime_checkable


@dataclass(frozen=True, slots=True)
class StoredObject:
    key: str
    size_bytes: int
    content_type: str
    checksum_sha256: str
    stored_at: datetime
    metadata: dict[str, str] = field(default_factory=dict)


@runtime_checkable
class StorageProvider(Protocol):
    """S3-compatible object storage."""

    def put(
        self,
        key: str,
        data: BinaryIO,
        *,
        content_type: str,
        metadata: dict[str, str] | None = None,
    ) -> StoredObject:
        """Store an object and return its metadata, including a SHA-256 digest.

        The digest is what lets ingestion deduplicate assets and lets QC prove
        that the file reviewed on Telegram is the file that was published.
        """
        ...

    def get(self, key: str) -> BinaryIO: ...

    def exists(self, key: str) -> bool: ...

    def delete(self, key: str) -> None: ...

    def stat(self, key: str) -> StoredObject: ...

    def presigned_url(self, key: str, *, ttl_seconds: int | None = None) -> str:
        """Return a time-limited read URL. Never a permanent public link."""
        ...

    def list_keys(self, prefix: str) -> list[str]: ...
