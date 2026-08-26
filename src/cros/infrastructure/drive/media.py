"""Pulling source footage out of Drive (SPEC 16.1, M3).

The briefs reader in :mod:`cros.infrastructure.drive.google_drive` watches one
folder the operator configured, and reads text out of it. This reads *media*,
out of whatever folder or file a link points at — which is a different job with
a different shape, and the difference is the operator's reality rather than
tidiness: campaign organisers hand out source material as a link, a new one per
campaign, and a single folder in the settings cannot represent that.

Same grant, same scope. ``drive.readonly`` covers downloading a file's bytes,
so reading footage adds no permission over reading briefs — and nothing here
writes, renames, or marks anything, so a folder somebody shared with the
operator is left exactly as they left it.

**Nothing is transcoded, inspected or trusted here.** A file is a name, a MIME
type, a size and some bytes; whether it is usable video is FFmpeg's answer to
give downstream, not this module's to guess.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Final
from urllib.parse import quote

import httpx

from cros.core.clock import Clock, SystemClock
from cros.core.errors import ProviderError, ProviderUnavailableError
from cros.core.logging import get_logger
from cros.infrastructure.drive.google_drive import DRIVE_API, SCOPE, _raise_for
from cros.infrastructure.drive.links import DriveLink, DriveTarget
from cros.infrastructure.google import GoogleOAuth

logger = get_logger(__name__)

__all__ = ["SCOPE", "DriveMedia", "GoogleDriveMedia"]

DEFAULT_TIMEOUT: Final[float] = 120.0

#: Fields asked for on every metadata read. Named explicitly because Drive's
#: default projection omits size and MIME type, which are the two things that
#: decide whether a file is worth downloading at all.
_FIELDS: Final[str] = "id,name,mimeType,size,modifiedTime"

#: How many files one folder listing returns. A folder of footage is tens of
#: files, not thousands; an operator who points CROS at their whole Drive
#: should get a bounded answer rather than a long one.
DEFAULT_BATCH: Final[int] = 100


@dataclass(frozen=True, slots=True)
class DriveMedia:
    """One media file in Drive, before anything is downloaded."""

    file_id: str
    name: str
    mime_type: str
    size: int | None = None

    @property
    def is_video(self) -> bool:
        return self.mime_type.startswith("video/")


class GoogleDriveMedia:
    """Reads media out of Drive by link, folder or file id."""

    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str,
        refresh_token: str,
        timeout: float = DEFAULT_TIMEOUT,
        client: httpx.Client | None = None,
        clock: Clock | None = None,
    ) -> None:
        # Injectable so the tests can drive a MockTransport. Nothing in the
        # tests is allowed to reach the network.
        self._client = client or httpx.Client(timeout=timeout, follow_redirects=True)
        self._grant = GoogleOAuth(
            client_id=client_id,
            client_secret=client_secret,
            refresh_token=refresh_token,
            client=self._client,
            clock=clock or SystemClock(),
            grant_name="Drive",
            remediation=(
                "re-issue the grant and set CROS_DRIVE_REFRESH_TOKEN; a refresh "
                "token expires if it goes unused, and is revoked by changing the "
                "account's password"
            ),
        )

    def resolve(self, link: DriveLink) -> list[DriveMedia]:
        """Every media file the link points at.

        A file link yields that one file whatever it is - the operator named
        it, and refusing their explicit choice because Drive reported an
        unexpected MIME type would be second-guessing them. A *folder* link
        yields only the videos in it, because a folder of source material
        routinely also holds the brief, a thumbnail and somebody's notes, and
        ingesting those as footage would be noise the operator has to clean up.
        """
        if link.target is DriveTarget.FILE:
            return [self.describe(link.id)]
        return [item for item in self.list_folder(link.id) if item.is_video]

    def describe(self, file_id: str) -> DriveMedia:
        """One file's metadata, without downloading it."""
        url = f"{DRIVE_API}/files/{quote(file_id, safe='')}"
        body = self._get_json(url, {"fields": _FIELDS, "supportsAllDrives": "true"})
        return _to_media(body)

    def list_folder(self, folder_id: str) -> list[DriveMedia]:
        """The folder's files, newest change first, capped.

        ``trashed = false`` for the reason the briefs reader uses it: a file
        the owner deleted must not come back, and Drive keeps trashed files
        listable.
        """
        params = {
            "q": f"'{folder_id}' in parents and trashed = false",
            "fields": f"files({_FIELDS})",
            "orderBy": "modifiedTime desc",
            "pageSize": str(DEFAULT_BATCH),
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
        body = self._get_json(f"{DRIVE_API}/files", params)
        entries = body.get("files")
        if not isinstance(entries, list):
            raise ProviderError("Drive returned no file list", folder_id=folder_id)
        return [_to_media(entry) for entry in entries if isinstance(entry, dict)]

    def bytes_of(self, file_id: str) -> bytes:
        """The file's content.

        Read whole rather than streamed, deliberately and with a ceiling
        enforced by the caller: the ingestion path this feeds writes a temp
        file and hands the path on, so streaming here would buy nothing and
        cost the one thing that matters - a partial download that looks like a
        short video rather than like a failure.
        """
        url = f"{DRIVE_API}/files/{quote(file_id, safe='')}"
        return self._get(url, {"alt": "media", "supportsAllDrives": "true"}).content

    # --- HTTP ---------------------------------------------------------------

    def _get_json(self, url: str, params: dict[str, Any]) -> dict[str, Any]:
        body = self._get(url, params).json()
        if not isinstance(body, dict):  # pragma: no cover - defensive
            raise ProviderError("Drive returned a body that was not an object", url=url)
        return body

    def _get(self, url: str, params: dict[str, Any]) -> httpx.Response:
        headers = self._grant.authorization()
        try:
            response = self._client.get(url, params=params, headers=headers)
        except httpx.HTTPError as exc:
            raise ProviderUnavailableError(
                "Drive request failed",
                url=url,
                error_type=type(exc).__name__,
            ) from None
        _raise_for(response, url)
        return response

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> GoogleDriveMedia:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


def _to_media(entry: dict[str, Any]) -> DriveMedia:
    return DriveMedia(
        file_id=str(entry.get("id") or ""),
        name=str(entry.get("name") or "untitled"),
        mime_type=str(entry.get("mimeType") or "application/octet-stream"),
        size=_parsed_size(entry.get("size")),
    )


def _parsed_size(raw: object) -> int | None:
    """Drive reports size as a string, and omits it for anything it generates.

    ``None`` means "Drive did not say", which is not the same as zero: a caller
    checking a ceiling must decide what to do about an unknown size rather than
    be told it is small.
    """
    if raw is None:
        return None
    try:
        return int(str(raw))
    except ValueError:  # pragma: no cover - defensive
        return None
