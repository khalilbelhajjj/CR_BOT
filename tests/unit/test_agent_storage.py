"""The PC's view of the bucket: a download is trusted only once it is whole and checked."""

from __future__ import annotations

import hashlib
import io
from pathlib import Path

import httpx
import pytest

from cros.agent.storage import HttpStorage
from cros.core.errors import ProviderError, ProviderUnavailableError

SERVER = "https://dash.example.com"
KEY = "sources/a.mp4"
BODY = b"source footage" * 5000


class Bucket:
    """The server's agent routes, as a transport, counting what was asked."""

    def __init__(self, body: bytes = BODY, *, served: bytes | None = None) -> None:
        self.body = body
        self.served = body if served is None else served
        self.downloads = 0
        self.uploaded: dict[str, bytes] = {}
        self.cut = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer pc-key"
        key = request.url.params["key"]
        if request.url.path == "/agent/stat":
            return httpx.Response(
                200,
                json={
                    "size_bytes": len(self.body),
                    "checksum_sha256": hashlib.sha256(self.body).hexdigest(),
                },
            )
        if request.url.path == "/agent/media" and request.method == "GET":
            self.downloads += 1
            if self.cut:
                raise httpx.ReadError("connection reset", request=request)
            return httpx.Response(200, content=self.served)
        if request.url.path == "/agent/media" and request.method == "PUT":
            self.uploaded[key] = request.read()
            return httpx.Response(
                200,
                json={
                    "key": key,
                    "size_bytes": len(self.uploaded[key]),
                    "checksum_sha256": hashlib.sha256(self.uploaded[key]).hexdigest(),
                },
            )
        return httpx.Response(404, json={"detail": "no"})


def _storage(bucket: Bucket, cache: Path) -> HttpStorage:
    return HttpStorage(
        SERVER, "pc-key", cache, client=httpx.Client(transport=httpx.MockTransport(bucket))
    )


def test_a_download_is_checked_then_put_in_place(tmp_path: Path) -> None:
    storage = _storage(Bucket(), tmp_path)

    with storage.get(KEY) as handle:
        assert handle.read() == BODY

    files = sorted(path.name for path in tmp_path.iterdir())
    assert not [name for name in files if name.endswith(".part")]
    assert len([name for name in files if name.endswith(".mp4")]) == 1
    sidecar = next(path for path in tmp_path.iterdir() if path.name.endswith(".sha256"))
    assert sidecar.read_text() == hashlib.sha256(BODY).hexdigest()


def test_a_file_that_is_not_the_servers_is_thrown_away(tmp_path: Path) -> None:
    storage = _storage(Bucket(served=BODY[:-10] + b"tampered!!"), tmp_path)

    with pytest.raises(ProviderError, match="not the one the server has"):
        storage.get(KEY)
    assert list(tmp_path.iterdir()) == [], "neither the part nor a file the cache would trust"


def test_a_cut_download_leaves_nothing_the_cache_would_trust(tmp_path: Path) -> None:
    bucket = Bucket()
    bucket.cut = True
    storage = _storage(bucket, tmp_path)

    with pytest.raises(ProviderUnavailableError):
        storage.get(KEY)
    assert list(tmp_path.iterdir()) == []


def test_a_cached_file_is_not_downloaded_again(tmp_path: Path) -> None:
    bucket = Bucket()
    storage = _storage(bucket, tmp_path)

    storage.get(KEY).close()
    storage.get(KEY).close()

    assert bucket.downloads == 1


def test_a_source_replaced_under_the_same_key_is_downloaded_again(tmp_path: Path) -> None:
    bucket = Bucket()
    storage = _storage(bucket, tmp_path)
    storage.get(KEY).close()

    bucket.body = bucket.served = b"a different cut of it" * 3000
    with storage.get(KEY) as handle:
        assert handle.read() == bucket.body
    assert bucket.downloads == 2


def test_a_clip_is_uploaded_and_described_by_the_server(tmp_path: Path) -> None:
    bucket = Bucket()
    storage = _storage(bucket, tmp_path)

    stored = storage.put("clips/c1.mp4", io.BytesIO(b"rendered"), content_type="video/mp4")

    assert bucket.uploaded == {"clips/c1.mp4": b"rendered"}
    assert stored.checksum_sha256 == hashlib.sha256(b"rendered").hexdigest()


def test_a_missing_object_is_not_there_rather_than_an_outage(tmp_path: Path) -> None:
    def refuses(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"detail": "No call this PC holds names that file."})

    storage = HttpStorage(
        SERVER, "pc-key", tmp_path, client=httpx.Client(transport=httpx.MockTransport(refuses))
    )

    assert storage.exists(KEY) is False
    with pytest.raises(ProviderError, match="No call this PC holds"):
        storage.stat(KEY)


def test_a_pc_never_deletes_lists_or_hands_out_links(tmp_path: Path) -> None:
    storage = _storage(Bucket(), tmp_path)

    for attempt in (
        lambda: storage.delete(KEY),
        lambda: storage.list_keys(""),
        lambda: storage.presigned_url(KEY),
    ):
        with pytest.raises(NotImplementedError):
            attempt()
