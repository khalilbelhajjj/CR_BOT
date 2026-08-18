"""S3-compatible storage adapter (SPEC 9, SPEC 23).

Implements :class:`~cros.core.ports.storage.StorageProvider` against MinIO
locally and any S3-compatible service in production - the API is identical, so
there is no separate code path to keep in sync.

Two properties the rest of the system relies on:

* **Buckets are private.** Readers get a presigned URL with a short TTL. A clip
  awaiting review is not public information, and a permanent public link
  outlives the review that justified it (SPEC 39). Those links are signed
  against ``CROS_S3_PUBLIC_ENDPOINT`` where it is set, because the address the
  system reaches storage on and the address the operator's browser can resolve
  are not the same address in a container stack.
* **Every upload is digested.** The SHA-256 computed while streaming is what
  lets ingestion deduplicate assets and lets QC prove the file reviewed on
  Telegram is the file that was published.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from typing import Any, BinaryIO

import boto3
from botocore.client import Config as BotoConfig
from botocore.exceptions import ClientError

from cros.core.config import Settings, get_settings
from cros.core.errors import ProviderError, ProviderUnavailableError
from cros.core.ports.storage import StoredObject

#: Streaming chunk size for hashing and upload.
CHUNK_SIZE = 1024 * 1024


class S3Storage:
    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or get_settings()
        self._bucket = self._settings.s3_bucket
        self._client = boto3.client(
            "s3",
            endpoint_url=self._settings.s3_endpoint,
            aws_access_key_id=self._settings.s3_access_key.get_secret_value(),
            aws_secret_access_key=self._settings.s3_secret_key.get_secret_value(),
            region_name=self._settings.s3_region,
            # Path-style addressing: MinIO does not serve virtual-host style
            # buckets by default, and signature v4 is required by both.
            config=BotoConfig(
                signature_version="s3v4",
                s3={"addressing_style": "path"},
                retries={"max_attempts": 3},
            ),
        )
        #: A second client, identical but for the endpoint, used only to sign
        #: links a human will open. See ``Settings.s3_public_endpoint``: the
        #: address CROS reaches MinIO on is not always an address the operator's
        #: browser can resolve, and a package whose download link 404s at the
        #: DNS layer is the "post this somewhere" failure in another costume.
        #: Same client object when nothing was declared, so the ordinary case
        #: pays nothing.
        self._presign_client = self._client
        public = self._settings.s3_public_endpoint.strip()
        if public and public != self._settings.s3_endpoint:
            self._presign_client = boto3.client(
                "s3",
                endpoint_url=public,
                aws_access_key_id=self._settings.s3_access_key.get_secret_value(),
                aws_secret_access_key=self._settings.s3_secret_key.get_secret_value(),
                region_name=self._settings.s3_region,
                config=BotoConfig(
                    signature_version="s3v4",
                    s3={"addressing_style": "path"},
                    retries={"max_attempts": 3},
                ),
            )

    # --- Bucket lifecycle ---------------------------------------------------

    def ensure_bucket(self) -> None:
        """Create the bucket if absent. Safe to call on every start."""
        try:
            self._client.head_bucket(Bucket=self._bucket)
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code in ("404", "NoSuchBucket", "NotFound"):
                self._client.create_bucket(Bucket=self._bucket)
            else:
                raise ProviderUnavailableError(
                    "Cannot reach object storage", bucket=self._bucket, code=code
                ) from exc

    def health_check(self) -> bool:
        try:
            self._client.head_bucket(Bucket=self._bucket)
        except ClientError as exc:
            raise ProviderUnavailableError(
                "Object storage health check failed", bucket=self._bucket
            ) from exc
        return True

    # --- StorageProvider ----------------------------------------------------

    def put(
        self,
        key: str,
        data: BinaryIO,
        *,
        content_type: str,
        metadata: dict[str, str] | None = None,
    ) -> StoredObject:
        digest = hashlib.sha256()
        size = 0

        # Buffer to a temporary key-less body while digesting. The stream is
        # consumed once, so the digest is computed on exactly the bytes that
        # were uploaded - not on a re-read that could differ.
        chunks: list[bytes] = []
        while True:
            chunk = data.read(CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
            chunks.append(chunk)

        body = b"".join(chunks)
        checksum = digest.hexdigest()
        extra: dict[str, Any] = {
            "ContentType": content_type,
            "Metadata": {**(metadata or {}), "sha256": checksum},
        }

        try:
            self._client.put_object(Bucket=self._bucket, Key=key, Body=body, **extra)
        except ClientError as exc:
            raise ProviderError("Upload failed", key=key) from exc

        return StoredObject(
            key=key,
            size_bytes=size,
            content_type=content_type,
            checksum_sha256=checksum,
            stored_at=datetime.now(UTC),
            metadata=metadata or {},
        )

    def get(self, key: str) -> BinaryIO:
        try:
            response = self._client.get_object(Bucket=self._bucket, Key=key)
        except ClientError as exc:
            raise ProviderError("Object not readable", key=key) from exc
        body: BinaryIO = response["Body"]
        return body

    def exists(self, key: str) -> bool:
        try:
            self._client.head_object(Bucket=self._bucket, Key=key)
        except ClientError:
            return False
        return True

    def delete(self, key: str) -> None:
        try:
            self._client.delete_object(Bucket=self._bucket, Key=key)
        except ClientError as exc:
            raise ProviderError("Delete failed", key=key) from exc

    def stat(self, key: str) -> StoredObject:
        try:
            head = self._client.head_object(Bucket=self._bucket, Key=key)
        except ClientError as exc:
            raise ProviderError("Object not found", key=key) from exc
        meta = head.get("Metadata", {}) or {}
        return StoredObject(
            key=key,
            size_bytes=int(head.get("ContentLength", 0)),
            content_type=str(head.get("ContentType", "application/octet-stream")),
            checksum_sha256=str(meta.get("sha256", "")),
            stored_at=head.get("LastModified", datetime.now(UTC)),
            metadata={k: v for k, v in meta.items() if k != "sha256"},
        )

    def presigned_url(self, key: str, *, ttl_seconds: int | None = None) -> str:
        """A short-lived link, signed against the endpoint a human can reach."""
        ttl = ttl_seconds or self._settings.s3_presign_ttl_seconds
        url: str = self._presign_client.generate_presigned_url(
            "get_object",
            Params={"Bucket": self._bucket, "Key": key},
            ExpiresIn=ttl,
        )
        return url

    def list_keys(self, prefix: str) -> list[str]:
        keys: list[str] = []
        paginator = self._client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=self._bucket, Prefix=prefix):
            keys.extend(item["Key"] for item in page.get("Contents", []))
        return keys
