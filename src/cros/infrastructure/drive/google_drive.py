"""Google Drive v3, read-only (SPEC 16.1, SPEC 39).

The transport half of :mod:`cros.campaign.discovery.drive_source`. It knows how
to list one folder, download a text file, export a native Doc, and nothing else.
It knows nothing about campaigns, and nothing here decides whether a file is
trustworthy.

**Sixty lines of httpx, not the Google client library.** The same reasoning as
the Telegram adapter: Drive v3 is JSON over HTTPS, CROS uses three of its
endpoints, and ``google-api-python-client`` would drag in a discovery-document
cache, its own auth stack and a transitive dependency tree - to be configured
into doing exactly what a ``GET`` does. The refresh-token exchange is one form
POST, which is why no signing library is needed either.

**Read-only, and enforced twice.** :data:`SCOPE` is what the grant should be
issued for, and there is no method here that writes even if it were broader. The
credential this holds opens somebody's documents; the class is the size of what
it is allowed to do.

**A refresh token, not a service account.** A service account would be a
*different identity*, which the operator would then have to share the folder
with - and it would break the trust model downstream, because every file would
be owned by whoever shared it rather than by the account that wrote it. Acting
as the operator is what makes "who owns this file" a question worth asking.

**Nothing in an exception carries a credential.** ``httpx`` puts the request URL
in its error messages and the access token rides in a header, so the token is
not in a URL here the way the Telegram one is - but the refresh exchange posts
the client secret in a body, and no ``str(exc)`` from that call is ever
re-raised. Failures are reported as the exception's *type*.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any, Final
from urllib.parse import quote

import httpx

from cros.campaign.discovery.drive_source import (
    GOOGLE_DOC,
    GOOGLE_SHEET,
    GOOGLE_SHORTCUT,
    DriveFile,
)
from cros.core.clock import Clock, SystemClock
from cros.core.errors import ProviderError, ProviderUnavailableError
from cros.core.logging import get_logger
from cros.infrastructure.google import GoogleOAuth

logger = get_logger(__name__)

DRIVE_API: Final[str] = "https://www.googleapis.com/drive/v3"

#: The only scope this needs. ``drive.file`` would see nothing (it is limited to
#: files the app itself created) and anything wider than ``drive.readonly``
#: would grant writes nothing here performs.
SCOPE: Final[str] = "https://www.googleapis.com/auth/drive.readonly"

#: How many files one poll will read. A folder ignored for a month should
#: produce a long first run rather than an unbounded one - the mailbox's cap,
#: for the mailbox's reason.
DEFAULT_BATCH: Final[int] = 50

DEFAULT_TIMEOUT: Final[float] = 30.0

#: What a real Drive folder id looks like. See the constructor for why this is
#: checked rather than trusted.
_FOLDER_ID: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9_-]{1,128}")

#: What a listing asks for. Everything the source can decide from, and nothing
#: else: no permissions, no parents, no thumbnails. ``fields`` is not an
#: optimisation here, it is the request being specific about what it wants to
#: know about somebody's files.
_FILE_FIELDS: Final[str] = (
    "id,name,mimeType,modifiedTime,size,"
    "owners(emailAddress),lastModifyingUser(emailAddress),webViewLink,"
    "shortcutDetails(targetId,targetMimeType)"
)

_FIELDS: Final[str] = f"nextPageToken,files({_FILE_FIELDS})"

#: What a native document is exported *as*. A Doc has no bytes of its own and a
#: Sheet has none either, so for both of these "download the file" is an error
#: rather than a download, and the export format is a decision rather than a
#: default. CSV for a Sheet because a brief is prose and a table of values is
#: the closest honest rendering of one - and because Google does the conversion,
#: so no spreadsheet parser runs here.
_EXPORT_AS: Final[dict[str, str]] = {
    GOOGLE_DOC: "text/plain",
    GOOGLE_SHEET: "text/csv",
}


class GoogleDriveFolder:
    """Reads one folder of one Drive, as the account that granted the token."""

    def __init__(
        self,
        *,
        folder_id: str,
        client_id: str,
        client_secret: str,
        refresh_token: str,
        batch: int = DEFAULT_BATCH,
        timeout: float = DEFAULT_TIMEOUT,
        client: httpx.Client | None = None,
        clock: Clock | None = None,
    ) -> None:
        # Empty is allowed, and only listing minds. This is the same split as
        # ``require_drive_grant`` / ``require_drive`` one layer down: reading a
        # named document needs the grant, and a folder to poll is an extra ask
        # that only polling makes. ``files()`` refuses without one.
        if folder_id and not _FOLDER_ID.fullmatch(folder_id):
            # The id is interpolated into a query string, and Drive's query
            # language quotes with `'`. This is operator-supplied config rather
            # than anything a stranger can reach, so the check is a backstop -
            # but a mistyped id that silently *widens* the query to a folder
            # nobody meant to read is worth one line to make impossible.
            raise ProviderError(
                "That is not a Drive folder id",
                remediation=(
                    "use the id from the folder's URL - letters, digits, hyphens and "
                    "underscores only"
                ),
            )
        self._folder_id = folder_id
        self._batch = batch
        # Injectable so the tests can drive a MockTransport. Nothing in the
        # tests is allowed to reach the network.
        self._client = client or httpx.Client(timeout=timeout)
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

    # --- DriveFolderReader --------------------------------------------------

    def files(self, *, since: datetime | None = None) -> Iterator[DriveFile]:
        """Yield the folder's files, oldest change first.

        ``trashed = false`` is not a nicety: a brief the operator deleted must
        not come back on the next poll, and Drive keeps trashed files listable.

        Shared drives are included. The source handles a file with no owner
        explicitly - it quarantines it - so excluding them here would replace a
        visible "nobody can say who put this here" with silence.

        **Shortcuts are followed**, and what is yielded describes the *target*:
        its type, its size and above all its owner. That last one is the reason
        the resolution belongs here rather than in the source. A shortcut in the
        operator's folder is owned by the operator while the document behind it
        belongs to whoever wrote it, so trusting the shortcut's owner would
        mark every stranger's brief as the operator's own work. The words are
        the target's, so the trust is the target's.

        One consequence to know: ``since`` filters on the *shortcut's*
        modifiedTime, because that is what the query can see. A target edited
        in place without the shortcut being touched will not resurface in an
        incremental poll. A full poll finds it, and content hashing means
        re-reading costs a duplicate that is recognised rather than a duplicate
        campaign.
        """
        if not self._folder_id:
            raise ProviderError(
                "No Drive folder is configured to poll",
                remediation=(
                    "set CROS_DRIVE_FOLDER_ID to the id in the folder's URL; reading a "
                    "single brief or a folder of footage by link needs no such setting"
                ),
            )

        query = f"'{self._folder_id}' in parents and trashed = false"
        if since is not None:
            # RFC 3339, which is what Drive's query language wants. Unlike
            # IMAP's whole-day SINCE this really is to the second.
            query += f" and modifiedTime > '{_rfc3339(since)}'"

        params: dict[str, str | int] = {
            "q": query,
            "fields": _FIELDS,
            "orderBy": "modifiedTime",
            "pageSize": min(self._batch, 100),
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }

        yielded = 0
        page_token: str | None = None
        while yielded < self._batch:
            if page_token:
                params["pageToken"] = page_token
            body = self._get_json(f"{DRIVE_API}/files", params)
            page = body.get("files") or []
            for entry in page:
                if yielded >= self._batch:
                    break
                yield self._resolved(entry)
                yielded += 1
            page_token = body.get("nextPageToken")
            if not page_token:
                break

        logger.info("drive.listed", folder_id=self._folder_id, found=yielded)

    def file_by_id(self, file_id: str) -> DriveFile:
        """One file, by id, with no folder involved.

        **The folder is not where briefs come from most of the time.** A
        content-reward platform links its rules document from the campaign page
        - one Doc, shared with anybody holding the link - and an operator
        reading that page has a URL, not a folder they have curated. Polling
        cannot see it and there is nothing to poll.

        Shortcuts are followed here for the reason they are followed in a
        listing, so a link to a pointer behaves like a link to the document.
        """
        entry = self._get_json(
            f"{DRIVE_API}/files/{quote(file_id, safe='')}",
            {"fields": _FILE_FIELDS, "supportsAllDrives": "true"},
        )
        return self._resolved(entry)

    def _resolved(self, entry: dict[str, Any]) -> DriveFile:
        """A listing entry, following it if it is a shortcut.

        A target that cannot be read is *not* an error here. The shortcut is
        returned as itself and the source refuses it by name, because a poll of
        twenty briefs must not fail because one of them points at a document
        somebody stopped sharing.
        """
        if entry.get("mimeType") != GOOGLE_SHORTCUT:
            return _to_file(entry)

        target_id = (entry.get("shortcutDetails") or {}).get("targetId")
        shortcut = _to_file(entry)
        if not target_id:
            return shortcut

        try:
            target = self._get_json(
                f"{DRIVE_API}/files/{quote(str(target_id), safe='')}",
                {"fields": _FILE_FIELDS, "supportsAllDrives": "true"},
            )
        except ProviderError as exc:
            logger.warning(
                "drive.shortcut_unresolved",
                file_id=shortcut.file_id,
                name=shortcut.name,
                target_id=target_id,
                error=str(exc),
            )
            return shortcut

        resolved = _to_file(target)
        logger.info(
            "drive.shortcut_followed",
            shortcut_id=shortcut.file_id,
            file_id=resolved.file_id,
            name=resolved.name,
            mime_type=resolved.mime_type,
            owner=resolved.owner,
        )
        # The shortcut's own modifiedTime is what ``since`` filtered on, so it
        # is what stays: replacing it with the target's would make an
        # incremental poll's window disagree with the rows it produced.
        return replace(
            resolved,
            modified_at=shortcut.modified_at or resolved.modified_at,
            via_shortcut=shortcut.name,
        )

    def text_of(self, file: DriveFile) -> str:
        """The file's text: exported for a native document, downloaded otherwise.

        A Doc or a Sheet has no bytes of its own, so asking for its content with
        ``alt=media`` is an error rather than a download - the two endpoints are
        genuinely different operations and the MIME type is what chooses.

        A Sheet exports as CSV, and only its **first tab**: that is what Drive's
        export does, and there is no parameter to widen it. A brief split across
        tabs therefore arrives partial. Worth knowing rather than worth
        preventing - the alternative is the Sheets API, a second scope, and a
        second grant, for a shape briefs do not usually come in.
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

    def __enter__(self) -> GoogleDriveFolder:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


# =============================================================================
# Reading what Drive said
# =============================================================================


def _raise_for(response: httpx.Response, url: str) -> None:
    """Split "try again" from "you asked for the wrong thing".

    429 and 5xx are Google having a bad day; 403 is usually a quota or a scope,
    404 is a folder id that is wrong or a file the grant cannot see. The
    difference decides whether a caller should ever repeat the request.
    """
    if response.status_code < 400:
        return
    detail = _message_from(response)
    if response.status_code == 429 or response.status_code >= 500:
        raise ProviderUnavailableError(
            "Drive is unavailable",
            url=url,
            status=response.status_code,
            detail=detail,
        )
    raise ProviderError(
        "Drive refused the request",
        url=url,
        status=response.status_code,
        detail=detail,
    )


def _message_from(response: httpx.Response) -> str:
    """Google's own explanation, if it gave one that parses."""
    try:
        body = response.json()
    except ValueError:
        return response.text[:200]
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict):
        return str(error.get("message", ""))[:200]
    return str(error or "")[:200]


def _to_file(entry: dict[str, Any]) -> DriveFile:
    """One listing entry as a :class:`DriveFile`.

    Every field except the id and the type is optional in the response, and each
    absence means something specific downstream - no ``size`` is a native Doc,
    no ``owners`` is a shared drive - so nothing is defaulted into a value that
    would read as a measurement.
    """
    owners = entry.get("owners") or []
    owner = owners[0].get("emailAddress") if owners else None
    modifier = (entry.get("lastModifyingUser") or {}).get("emailAddress")
    return DriveFile(
        file_id=str(entry.get("id", "")),
        name=str(entry.get("name", "")),
        mime_type=str(entry.get("mimeType", "")),
        modified_at=_parsed_time(entry.get("modifiedTime")),
        size_bytes=_parsed_size(entry.get("size")),
        owner=str(owner).lower() if owner else None,
        last_modifier=str(modifier).lower() if modifier else None,
        web_link=entry.get("webViewLink"),
    )


def _parsed_time(raw: object) -> datetime | None:
    """Drive's RFC 3339, or nothing. A bad timestamp is not a time."""
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


def _parsed_size(raw: object) -> int | None:
    """Drive reports size as a *string*, and omits it for native documents."""
    if not isinstance(raw, str | int):
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _rfc3339(moment: datetime) -> str:
    """UTC, to the second, in the form Drive's query language accepts.

    A naive datetime is read as UTC rather than refused: every clock in CROS is
    timezone-aware, so one that is not has come from a caller's own literal, and
    guessing the local zone would be the invention.
    """
    aware = moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)
    return aware.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
