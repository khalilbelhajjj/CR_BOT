"""Which address a presigned link points at (SPEC 39).

The only part of ``S3Storage`` that can be checked without a bucket: signing is
arithmetic, not I/O, so ``generate_presigned_url`` produces a URL offline. It is
also the part that was wrong in a way no unit test would have caught until
someone read the link out loud - the container stack signs against
``http://minio:9000``, which resolves on the compose network and nowhere a human
is standing.
"""

from __future__ import annotations

import pytest

from cros.core.config import Settings
from cros.infrastructure.storage.s3_storage import S3Storage

pytestmark = pytest.mark.unit

KEY = "clips/abc/clip.mp4"


def _settings(**overrides: object) -> Settings:
    fields: dict[str, object] = {
        "s3_endpoint": "http://minio:9000",
        # Pinned, not inherited. ``Settings`` reads the developer's own ``.env``,
        # and this machine sets a public endpoint - so a test that left the
        # field alone would assert against whatever the last person configured.
        "s3_public_endpoint": "",
        "s3_access_key": "key",
        "s3_secret_key": "secret",
        "s3_bucket": "cros-media",
    }
    fields.update(overrides)
    return Settings(**fields)  # type: ignore[arg-type]


class TestPresignedLinks:
    def test_it_signs_against_the_public_endpoint_when_one_is_declared(self) -> None:
        """The link is handed to a person, so it has to point somewhere a person
        can go."""
        storage = S3Storage(_settings(s3_public_endpoint="https://media.example.test"))

        url = storage.presigned_url(KEY)

        assert url.startswith("https://media.example.test/cros-media/" + KEY)
        assert "minio:9000" not in url

    def test_it_uses_the_ordinary_endpoint_when_none_is_declared(self) -> None:
        storage = S3Storage(_settings())

        assert storage.presigned_url(KEY).startswith("http://minio:9000/cros-media/" + KEY)

    def test_the_signature_covers_the_public_host(self) -> None:
        """Why this is a second client rather than a string replacement.

        SigV4 signs the ``host`` header. Rewriting the host of a finished URL
        would produce a link that looks right and is refused by the store, which
        is the worst of the three possible outcomes.
        """
        internal = S3Storage(_settings()).presigned_url(KEY)
        public = S3Storage(
            _settings(s3_public_endpoint="https://media.example.test")
        ).presigned_url(KEY)

        assert _signature(internal) != _signature(public)

    def test_a_public_endpoint_equal_to_the_internal_one_changes_nothing(self) -> None:
        storage = S3Storage(_settings(s3_public_endpoint="http://minio:9000"))

        assert storage.presigned_url(KEY).startswith("http://minio:9000/")

    def test_the_ttl_is_the_one_asked_for(self) -> None:
        storage = S3Storage(_settings())

        assert "X-Amz-Expires=3600" in storage.presigned_url(KEY, ttl_seconds=3600)


def _signature(url: str) -> str:
    return url.split("X-Amz-Signature=")[1]
