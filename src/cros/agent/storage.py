"""The bucket, as a maker's PC sees it: through the dashboard, with a disk cache.

The PC cannot reach the operator's object store and should not: it reaches the
dashboard, and the dashboard lets it read what a call it holds names and write
the clip a render it holds produces (``cros.api.agent_api``).

**A download nobody finished is never trusted.** A file is written as
``<name>.part``, checked against the size and SHA-256 the server reports, and
only then renamed into place, with its checksum beside it. A cut connection
leaves a ``.part`` the next download overwrites; it never leaves a file the
cache would read as the source. A cached copy is reused only while its
checksum is still the server's, so a source replaced under the same key is
fetched again.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO, Final

import httpx

from cros.core.errors import ProviderError, ProviderUnavailableError
from cros.core.ports.storage import StoredObject

_CHUNK: Final = 1024 * 1024
#: Generous on purpose: a 2 GB source over a home connection is minutes.
_TIMEOUT: Final = httpx.Timeout(connect=15.0, read=300.0, write=300.0, pool=15.0)


class HttpStorage:
    """``StorageProvider`` over the agent routes. Reads are cached on disk."""

    def __init__(
        self, server: str, key: str, cache_dir: Path, *, client: httpx.Client | None = None
    ) -> None:
        self._server = server.rstrip("/")
        self._cache = cache_dir
        self._client = client or httpx.Client(timeout=_TIMEOUT)
        self._headers = {"Authorization": f"Bearer {key}"}

    # -- reads ---------------------------------------------------------------

    def stat(self, key: str) -> StoredObject:
        response = self._request("GET", "/agent/stat", key)
        body = response.json()
        return StoredObject(
            key=key,
            size_bytes=int(body["size_bytes"]),
            content_type=str(body.get("content_type") or ""),
            checksum_sha256=str(body["checksum_sha256"]),
            stored_at=datetime.now(UTC),
        )

    def exists(self, key: str) -> bool:
        try:
            self.stat(key)
        except ProviderError:
            return False
        return True

    def get(self, key: str) -> BinaryIO:
        # The caller closes it, as it closes what S3Storage.get returns.
        return open(self.local_copy(key), "rb")

    def local_copy(self, key: str) -> Path:
        """The object on this PC's disk, downloaded at most once while it is unchanged."""
        stored = self.stat(key)
        target = self._cache / _cache_name(key)
        sidecar = target.with_name(target.name + ".sha256")
        if (
            target.is_file()
            and target.stat().st_size == stored.size_bytes
            and _read(sidecar) == stored.checksum_sha256
        ):
            return target
        self._download(key, target, stored)
        sidecar.write_text(stored.checksum_sha256, encoding="ascii")
        return target

    def _download(self, key: str, target: Path, stored: StoredObject) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        part = target.with_name(target.name + ".part")
        digest = hashlib.sha256()
        size = 0
        try:
            with (
                self._client.stream(
                    "GET",
                    f"{self._server}/agent/media",
                    params={"key": key},
                    headers=self._headers,
                ) as response,
                open(part, "wb") as handle,
            ):
                _raise_for(response, key)
                for block in response.iter_bytes(_CHUNK):
                    digest.update(block)
                    size += len(block)
                    handle.write(block)
        except httpx.HTTPError as error:
            _remove(part)
            raise ProviderUnavailableError(
                f"The download of {key} was cut: {error}", key=key
            ) from error
        except BaseException:
            _remove(part)
            raise
        if size != stored.size_bytes or digest.hexdigest() != stored.checksum_sha256:
            _remove(part)
            raise ProviderError(
                "The downloaded file is not the one the server has.",
                key=key,
                size=size,
                expected_size=stored.size_bytes,
            )
        os.replace(part, target)

    # -- the one write -------------------------------------------------------

    def put(
        self,
        key: str,
        data: BinaryIO,
        *,
        content_type: str,
        metadata: dict[str, str] | None = None,
    ) -> StoredObject:
        """Upload a finished clip. The server keeps its own metadata for it."""

        def chunks() -> object:
            while block := data.read(_CHUNK):
                yield block

        try:
            response = self._client.put(
                f"{self._server}/agent/media",
                params={"key": key},
                headers={**self._headers, "Content-Type": content_type},
                content=chunks(),  # type: ignore[arg-type]
            )
        except httpx.HTTPError as error:
            raise ProviderUnavailableError(
                f"The upload of {key} was cut: {error}", key=key
            ) from error
        _raise_for(response, key)
        body = response.json()
        return StoredObject(
            key=str(body["key"]),
            size_bytes=int(body["size_bytes"]),
            content_type=content_type,
            checksum_sha256=str(body["checksum_sha256"]),
            stored_at=datetime.now(UTC),
            metadata=dict(metadata or {}),
        )

    # -- what a PC never does ------------------------------------------------

    def delete(self, key: str) -> None:
        raise NotImplementedError("A maker's PC deletes nothing on the server.")

    def presigned_url(self, key: str, *, ttl_seconds: int | None = None) -> str:
        raise NotImplementedError("A maker's PC hands out no links.")

    def list_keys(self, prefix: str) -> list[str]:
        raise NotImplementedError("A maker's PC lists nothing on the server.")

    # -- plumbing ------------------------------------------------------------

    def _request(self, method: str, path: str, key: str) -> httpx.Response:
        try:
            response = self._client.request(
                method, f"{self._server}{path}", params={"key": key}, headers=self._headers
            )
        except httpx.HTTPError as error:
            raise ProviderUnavailableError(
                f"Cannot reach {self._server}: {error}", key=key
            ) from error
        _raise_for(response, key)
        return response


def _raise_for(response: httpx.Response, key: str) -> None:
    if response.status_code < 400:
        return
    try:
        detail = str(response.json().get("detail") or response.text)
    except (ValueError, AttributeError):
        response.read()
        detail = response.text
    if response.status_code in (401, 502, 503, 504):
        raise ProviderUnavailableError(detail, key=key, status=response.status_code)
    raise ProviderError(detail, key=key, status=response.status_code)


def _cache_name(key: str) -> str:
    """A file name for a key: its hash, keeping the extension for the tools."""
    suffix = Path(key).suffix[:8]
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:32] + suffix


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="ascii").strip()
    except OSError:
        return None


def _remove(path: Path) -> None:
    with contextlib.suppress(FileNotFoundError):
        path.unlink()
