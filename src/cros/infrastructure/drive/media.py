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

from cros.campaign.discovery.drive_source import GOOGLE_DOC, GOOGLE_FOLDER, GOOGLE_SHEET
from cros.core.clock import Clock, SystemClock
from cros.core.errors import ProviderError, ProviderUnavailableError
from cros.core.logging import get_logger
from cros.core.ports.llm import DOCUMENT_MEDIA_TYPES, IMAGE_MEDIA_TYPES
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

#: What Drive will export as text on its own, through the documented API. The
#: same short list :mod:`cros.campaign.discovery.drive_source` reads, and for
#: the same reason: exporting is Google's job, and decoding a foreign binary
#: format here would mean parsing hostile input on the operator's behalf.
_TEXT_TYPES: Final[frozenset[str]] = frozenset(
    {GOOGLE_DOC, GOOGLE_SHEET, "text/plain", "text/markdown", "text/x-markdown"}
)

#: What Drive is asked to convert each of its own formats into.
_EXPORT_AS: Final[dict[str, str]] = {GOOGLE_DOC: "text/plain", GOOGLE_SHEET: "text/csv"}


@dataclass(frozen=True, slots=True)
class DriveMedia:
    """One file in Drive, before anything is downloaded."""

    file_id: str
    name: str
    mime_type: str
    size: int | None = None

    @property
    def is_video(self) -> bool:
        return self.mime_type.startswith("video/")

    @property
    def is_image(self) -> bool:
        """A picture, which for a campaign folder usually means a screenshot.

        Only the types a model will actually read. A TIFF or a HEIC in the
        folder is left alone and named, rather than downloaded and refused
        after the bytes have been spent.
        """
        return self.mime_type in IMAGE_MEDIA_TYPES

    @property
    def is_document(self) -> bool:
        """A PDF - the second most common shape a campaign's rules arrive in."""
        return self.mime_type in DOCUMENT_MEDIA_TYPES

    @property
    def is_text(self) -> bool:
        """Something Drive itself can hand over as text.

        A Google Doc and a Sheet are on this list and a .docx is not, which
        looks inconsistent and is not: Google exports its own formats to text
        through the documented API, and a .docx would have to be decoded here
        by a library parsing hostile input. A .docx goes to the model as a
        file instead, or does not go at all.
        """
        return self.mime_type in _TEXT_TYPES

    @property
    def is_folder(self) -> bool:
        return self.mime_type == GOOGLE_FOLDER

    @property
    def is_native(self) -> bool:
        """A file Google owns the format of: a Doc, a Sheet, a Slides deck.

        **It has no bytes of its own.** Drive answers a download request for
        one with a 403 whose message is about binary content, and that error
        reaching an operator is worse than it sounds: it names the very file
        whose text was read successfully a second earlier, through `export`,
        as the campaign brief. The one visible symptom of pasting a link to a
        Doc was therefore a permission error on a document that was in fact
        read perfectly well.

        Kept as a property on the media rather than a check at the call site
        because two callers ask the same question for opposite reasons - one
        exports these, the other must not download them.
        """
        return self.mime_type.startswith("application/vnd.google-apps.")

    @property
    def is_brief(self) -> bool:
        """Whether this file could carry the campaign's terms.

        The question ``/drive`` needs answered. A folder shared by an organiser
        holds the footage *and* the rules, and until this the rules were
        skipped in silence - so a campaign whose instructions were a Doc in the
        folder simply never entered the system.
        """
        return self.is_text or self.is_document or self.is_image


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

    def resolve_all(self, link: DriveLink) -> list[DriveMedia]:
        """Everything the link points at, footage and paperwork alike.

        The counterpart to :meth:`resolve`, which answers "what should I cut
        from" and therefore drops everything that is not a video. This answers
        "what did the organiser actually share", which is the question
        ``/drive`` has to ask: a campaign folder holds the clips *and* the
        rules, and reading only the clips is why a campaign whose instructions
        were a Doc in that folder never entered CROS at all.

        Sub-folders are returned rather than descended into. One level is what
        a shared campaign folder is, and walking a tree on a link somebody
        pasted is how a command turns into a crawl.
        """
        if link.target is DriveTarget.FILE:
            return [self.describe(link.id)]
        return [item for item in self.list_folder(link.id) if not item.is_folder]

    def text_of(self, file: DriveMedia) -> str:
        """The file's text, exported by Drive when Drive owns the format.

        Two genuinely different operations behind one name, and the MIME type
        chooses: a Google Doc has no bytes to download and must be *exported*,
        while a .txt is downloaded as it stands. Getting this wrong returns
        Drive's own error page as though it were the brief.
        """
        file_id = quote(file.file_id, safe="")
        export_as = _EXPORT_AS.get(file.mime_type)
        if export_as is not None:
            url = f"{DRIVE_API}/files/{file_id}/export"
            params: dict[str, str] = {"mimeType": export_as}
        else:
            url = f"{DRIVE_API}/files/{file_id}"
            params = {"alt": "media", "supportsAllDrives": "true"}
        return self._get(url, params).text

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
