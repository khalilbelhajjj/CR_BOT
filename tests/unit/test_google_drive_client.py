"""The Drive v3 adapter, against a transport that never leaves the process.

Two things these tests exist to hold down, and neither is "does httpx work":

* **the request is the narrow one.** A listing that forgets ``trashed = false``
  resurrects deleted briefs, and one that forgets ``fields`` asks Google for
  everything it knows about somebody's documents. Both are silent.
* **a credential never reaches an error.** The refresh exchange posts the client
  secret in a body, and the rule is that no message from that call is repeated.

The M4/M6 lesson says an adapter over an external system is not verified by its
unit tests. That stands: this file pins the shape of the request and the reading
of the reply, and the run against real Drive is what would find the rest.
"""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest

from cros.campaign.discovery.drive_source import (
    GOOGLE_DOC,
    GOOGLE_SHEET,
    GOOGLE_SHORTCUT,
    DriveFile,
)
from cros.core.clock import FrozenClock
from cros.core.errors import ProviderError, ProviderUnavailableError
from cros.infrastructure.drive import SCOPE, GoogleDriveFolder
from cros.infrastructure.google import EXPIRY_MARGIN

pytestmark = pytest.mark.unit

NOW = datetime(2026, 8, 25, 12, 0, tzinfo=UTC)
SECRET = "client-secret-nobody-should-see"
REFRESH = "1//0grefresh-token-nobody-should-see"

_ENTRY = {
    "id": "1AbC",
    "name": "Focus Podcast brief.txt",
    "mimeType": "text/plain",
    "modifiedTime": "2026-08-24T09:15:00.000Z",
    "size": "512",
    "owners": [{"emailAddress": "Operator@Studio.Example"}],
    "lastModifyingUser": {"emailAddress": "Colleague@Studio.Example"},
    "webViewLink": "https://docs.google.com/document/d/1AbC",
}


class Recorder:
    """Answers Drive, and remembers exactly what it was asked."""

    def __init__(
        self,
        *responses: httpx.Response,
        listing: dict | None = None,
        targets: dict[str, dict] | None = None,
    ) -> None:
        self._queued = list(responses)
        self._listing = listing if listing is not None else {"files": [_ENTRY]}
        #: Metadata by file id, for the single-file fetch a shortcut triggers.
        #: Absent means the fetch 404s, which is what an unshared target does.
        self._targets = targets or {}
        self.requests: list[httpx.Request] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(
                200, json={"access_token": "ya29.a-fresh-token", "expires_in": 3600}
            )
        if self._queued:
            return self._queued.pop(0)
        if request.url.path.endswith("/files"):
            return httpx.Response(200, json=self._listing)
        if self._targets and "alt" not in request.url.params:
            file_id = request.url.path.rsplit("/", 1)[-1]
            target = self._targets.get(file_id)
            if target is None:
                return httpx.Response(404, json={"error": {"message": "File not found"}})
            return httpx.Response(200, json=target)
        return httpx.Response(200, text="the brief text")

    @property
    def metadata_fetches(self) -> list[httpx.Request]:
        return [
            r
            for r in self.requests
            if r.url.host == "www.googleapis.com"
            and "/drive/v3/files/" in r.url.path
            and "alt" not in r.url.params
            and not r.url.path.endswith("/export")
        ]

    @property
    def listings(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path.endswith("/drive/v3/files")]

    @property
    def refreshes(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.host == "oauth2.googleapis.com"]


def _folder(recorder: Recorder, **kwargs: object) -> GoogleDriveFolder:
    defaults: dict[str, object] = {
        "folder_id": "FOLDER123",
        "client_id": "client-id.apps.googleusercontent.com",
        "client_secret": SECRET,
        "refresh_token": REFRESH,
        "client": httpx.Client(transport=httpx.MockTransport(recorder.handle)),
        "clock": FrozenClock(NOW),
    }
    defaults.update(kwargs)
    return GoogleDriveFolder(**defaults)  # type: ignore[arg-type]


# =============================================================================
# The listing request
# =============================================================================


class TestTheListing:
    def test_it_asks_only_for_the_configured_folder(self) -> None:
        recorder = Recorder()
        list(_folder(recorder).files())
        assert "'FOLDER123' in parents" in recorder.listings[0].url.params["q"]

    def test_it_excludes_trashed_files(self) -> None:
        """A brief the operator deleted must not come back on the next poll."""
        recorder = Recorder()
        list(_folder(recorder).files())
        assert "trashed = false" in recorder.listings[0].url.params["q"]

    def test_since_narrows_the_query_to_the_second(self) -> None:
        recorder = Recorder()
        list(_folder(recorder).files(since=datetime(2026, 8, 20, 6, 30, tzinfo=UTC)))
        assert "modifiedTime > '2026-08-20T06:30:00Z'" in recorder.listings[0].url.params["q"]

    def test_a_naive_since_is_read_as_utc_rather_than_refused(self) -> None:
        recorder = Recorder()
        list(_folder(recorder).files(since=datetime(2026, 8, 20, 6, 30)))
        assert "2026-08-20T06:30:00Z" in recorder.listings[0].url.params["q"]

    def test_it_asks_for_only_the_fields_the_source_decides_from(self) -> None:
        """``fields`` is the request being specific about somebody's files."""
        recorder = Recorder()
        list(_folder(recorder).files())

        fields = recorder.listings[0].url.params["fields"]
        for needed in ("id", "name", "mimeType", "owners", "lastModifyingUser"):
            assert needed in fields
        assert "permissions" not in fields

    def test_it_stops_at_the_batch_size(self) -> None:
        """A folder ignored for a month is a long first run, not an endless one."""
        many = {"files": [dict(_ENTRY, id=f"file-{n}") for n in range(10)]}
        recorder = Recorder(listing=many)
        assert len(list(_folder(recorder, batch=3).files())) == 3

    def test_it_follows_a_page_token_until_the_batch_is_full(self) -> None:
        recorder = Recorder(
            httpx.Response(200, json={"files": [_ENTRY], "nextPageToken": "page-2"}),
            httpx.Response(200, json={"files": [dict(_ENTRY, id="second")]}),
        )
        files = list(_folder(recorder, batch=5).files())

        assert [f.file_id for f in files] == ["1AbC", "second"]
        assert recorder.listings[1].url.params["pageToken"] == "page-2"


class TestReadingTheReply:
    def test_a_listing_entry_becomes_a_drive_file(self) -> None:
        file = next(iter(_folder(Recorder()).files()))

        assert file == DriveFile(
            file_id="1AbC",
            name="Focus Podcast brief.txt",
            mime_type="text/plain",
            modified_at=datetime(2026, 8, 24, 9, 15, tzinfo=UTC),
            size_bytes=512,
            owner="operator@studio.example",
            last_modifier="colleague@studio.example",
            web_link="https://docs.google.com/document/d/1AbC",
        )

    def test_a_missing_owner_stays_missing(self) -> None:
        """A shared drive's file. ``None`` is the finding, not a default."""
        recorder = Recorder(listing={"files": [{k: v for k, v in _ENTRY.items() if k != "owners"}]})
        assert next(iter(_folder(recorder).files())).owner is None

    def test_a_missing_size_stays_missing(self) -> None:
        """A native Doc has no bytes. Zero would read as a measurement."""
        recorder = Recorder(listing={"files": [{k: v for k, v in _ENTRY.items() if k != "size"}]})
        assert next(iter(_folder(recorder).files())).size_bytes is None

    def test_an_unparseable_timestamp_is_no_timestamp(self) -> None:
        recorder = Recorder(listing={"files": [dict(_ENTRY, modifiedTime="whenever")]})
        assert next(iter(_folder(recorder).files())).modified_at is None


# =============================================================================
# Fetching the text
# =============================================================================


class TestTheContent:
    def test_a_text_file_is_downloaded(self) -> None:
        recorder = Recorder()
        folder = _folder(recorder)
        file = next(iter(folder.files()))

        assert folder.text_of(file) == "the brief text"
        fetch = recorder.requests[-1]
        assert fetch.url.path == "/drive/v3/files/1AbC"
        assert fetch.url.params["alt"] == "media"

    def test_a_google_doc_is_exported_instead(self) -> None:
        """``alt=media`` on a native Doc is an error, not a download."""
        recorder = Recorder()
        folder = _folder(recorder)
        doc = DriveFile(file_id="1AbC", name="brief", mime_type=GOOGLE_DOC)

        folder.text_of(doc)
        fetch = recorder.requests[-1]
        assert fetch.url.path == "/drive/v3/files/1AbC/export"
        assert fetch.url.params["mimeType"] == "text/plain"

    def test_a_file_id_is_escaped_into_the_path(self) -> None:
        recorder = Recorder()
        folder = _folder(recorder)
        folder.text_of(DriveFile(file_id="a/b", name="brief", mime_type="text/plain"))
        # ``raw_path``: ``path`` decodes the escape straight back into a slash.
        assert recorder.requests[-1].url.raw_path.startswith(b"/drive/v3/files/a%2Fb")


# =============================================================================
# The grant
# =============================================================================


class TestTheAccessToken:
    def test_it_is_refreshed_once_and_then_reused(self) -> None:
        recorder = Recorder()
        folder = _folder(recorder)
        list(folder.files())
        list(folder.files())
        assert len(recorder.refreshes) == 1

    def test_it_is_sent_as_a_bearer_header(self) -> None:
        recorder = Recorder()
        list(_folder(recorder).files())
        assert recorder.listings[0].headers["authorization"] == "Bearer ya29.a-fresh-token"

    def test_it_is_refreshed_again_once_it_is_close_to_expiring(self) -> None:
        """The margin: a token checked as valid must not expire in flight."""
        clock = FrozenClock(NOW)
        recorder = Recorder()
        folder = _folder(recorder, clock=clock)
        list(folder.files())

        clock.set(NOW + (datetime(2026, 8, 25, 13, 0, tzinfo=UTC) - NOW) - EXPIRY_MARGIN)
        list(folder.files())
        assert len(recorder.refreshes) == 2

    def test_the_scope_asked_for_is_read_only(self) -> None:
        assert SCOPE == "https://www.googleapis.com/auth/drive.readonly"

    def test_a_revoked_grant_is_refused_as_a_configuration_problem(self) -> None:
        """400, and not retryable: it is fixed by re-consenting, not by waiting."""

        def revoked(request: httpx.Request) -> httpx.Response:
            return httpx.Response(400, json={"error": "invalid_grant"})

        folder = GoogleDriveFolder(
            folder_id="FOLDER123",
            client_id="client-id",
            client_secret=SECRET,
            refresh_token=REFRESH,
            client=httpx.Client(transport=httpx.MockTransport(revoked)),
        )
        with pytest.raises(ProviderError) as caught:
            list(folder.files())
        assert "CROS_DRIVE_REFRESH_TOKEN" in str(caught.value)

    def test_no_credential_appears_in_a_transport_failure(self) -> None:
        """The one request whose *body* carries the client secret."""

        def broken(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("failed to connect", request=request)

        folder = GoogleDriveFolder(
            folder_id="FOLDER123",
            client_id="client-id",
            client_secret=SECRET,
            refresh_token=REFRESH,
            client=httpx.Client(transport=httpx.MockTransport(broken)),
        )
        with pytest.raises(ProviderUnavailableError) as caught:
            list(folder.files())

        message = f"{caught.value} {caught.value.to_dict()}"
        assert SECRET not in message
        assert REFRESH not in message
        # The type, which is all a caller needs, and none of the request.
        assert "ConnectError" in message
        assert "failed to connect" not in message


# =============================================================================
# When Drive says no
# =============================================================================


class TestFailures:
    def test_a_rate_limit_is_retryable(self) -> None:
        recorder = Recorder(httpx.Response(429, json={"error": {"message": "slow down"}}))
        with pytest.raises(ProviderUnavailableError):
            list(_folder(recorder).files())

    def test_a_server_error_is_retryable(self) -> None:
        recorder = Recorder(httpx.Response(503, text="unavailable"))
        with pytest.raises(ProviderUnavailableError):
            list(_folder(recorder).files())

    def test_a_wrong_folder_id_is_not_retryable(self) -> None:
        """404 means the id is wrong or the grant cannot see it. Retrying
        produces the same answer for as long as either stays true."""
        recorder = Recorder(httpx.Response(404, json={"error": {"message": "File not found"}}))
        with pytest.raises(ProviderError) as caught:
            list(_folder(recorder).files())

        assert not isinstance(caught.value, ProviderUnavailableError)
        assert "File not found" in str(caught.value)

    def test_an_empty_folder_id_is_refused_when_something_tries_to_list(self) -> None:
        """It used to be refused at construction, and the refusal moved.

        Reading one document by link needs the grant and no folder at all, so a
        client built for that must not be required to name one. The guard did
        not weaken - it moved to the only method that minds - and the message
        now says which setting is missing rather than "refusing to start".
        """
        folder = _folder(Recorder(), folder_id="")

        with pytest.raises(ProviderError) as caught:
            list(folder.files())

        assert "CROS_DRIVE_FOLDER_ID" in str(caught.value)


def test_a_folder_id_that_could_alter_the_query_is_refused() -> None:
    """Operator config, not stranger input - so a backstop, not a defence.

    Drive's query language quotes with `'`, and an id carrying one would widen
    the listing to something nobody meant to read. Silently.
    """
    with pytest.raises(ProviderError):
        _folder(Recorder(), folder_id="FOLDER' in parents or '")


# =============================================================================
# Shortcuts, which is how a shared brief actually reaches somebody's folder
# =============================================================================

_SHORTCUT = {
    "id": "1SHORT",
    "name": "Goli x ClipFarm",
    "mimeType": GOOGLE_SHORTCUT,
    "modifiedTime": "2026-08-25T08:00:00.000Z",
    "owners": [{"emailAddress": "operator@studio.example"}],
    "shortcutDetails": {"targetId": "1TARGET", "targetMimeType": GOOGLE_DOC},
}

_TARGET = {
    "id": "1TARGET",
    "name": "Goli x ClipFarm",
    "mimeType": GOOGLE_DOC,
    "modifiedTime": "2026-08-20T08:00:00.000Z",
    "owners": [{"emailAddress": "Adi@ClipFarm.Biz"}],
    "webViewLink": "https://docs.google.com/document/d/1TARGET",
}


def _with_shortcut(**targets: dict) -> Recorder:
    return Recorder(listing={"files": [_SHORTCUT]}, targets=dict(targets) or {"1TARGET": _TARGET})


class TestShortcuts:
    def test_the_yielded_file_is_the_target_not_the_pointer(self) -> None:
        """Everything downstream decides from type, size and owner. Describing
        the shortcut would mean deciding about a pointer."""
        recorder = _with_shortcut()

        file = next(iter(_folder(recorder).files()))

        assert file.file_id == "1TARGET"
        assert file.mime_type == GOOGLE_DOC
        assert file.web_link == "https://docs.google.com/document/d/1TARGET"

    def test_the_owner_is_the_targets_owner(self) -> None:
        """The reason this resolution belongs in the adapter. A shortcut in the
        operator's folder is owned by the operator while the document behind it
        belongs to whoever wrote it - trusting the shortcut's owner would mark
        every stranger's brief as the operator's own work."""
        recorder = _with_shortcut()

        file = next(iter(_folder(recorder).files()))

        assert file.owner == "adi@clipfarm.biz"

    def test_arriving_through_a_shortcut_is_recorded(self) -> None:
        recorder = _with_shortcut()

        file = next(iter(_folder(recorder).files()))

        assert file.via_shortcut == "Goli x ClipFarm"

    def test_the_shortcuts_own_modified_time_is_kept(self) -> None:
        """``since`` filtered on the shortcut, so the window and the rows it
        produced have to agree about what was in it."""
        recorder = _with_shortcut()

        file = next(iter(_folder(recorder).files()))

        assert file.modified_at == datetime(2026, 8, 25, 8, 0, tzinfo=UTC)

    def test_an_unreadable_target_yields_the_shortcut_rather_than_raising(self) -> None:
        """A poll of twenty briefs must not fail because one points at a
        document somebody stopped sharing. The source refuses it by name."""
        recorder = Recorder(listing={"files": [_SHORTCUT]}, targets={"1OTHER": _TARGET})

        file = next(iter(_folder(recorder).files()))

        assert file.file_id == "1SHORT"
        assert file.mime_type == GOOGLE_SHORTCUT

    def test_an_ordinary_file_costs_no_extra_request(self) -> None:
        """Only a shortcut is resolved. Fetching metadata per file would double
        the request count against somebody's Drive for nothing."""
        recorder = Recorder(targets={"1AbC": _TARGET})

        list(_folder(recorder).files())

        assert recorder.metadata_fetches == []


class TestSheets:
    def test_a_sheet_is_exported_as_csv(self) -> None:
        """A Sheet has no bytes of its own either, and Google does the
        conversion - so no spreadsheet parser runs in this process."""
        recorder = Recorder()
        folder = _folder(recorder)

        folder.text_of(DriveFile(file_id="1AbC", name="rates", mime_type=GOOGLE_SHEET))

        fetch = recorder.requests[-1]
        assert fetch.url.path == "/drive/v3/files/1AbC/export"
        assert fetch.url.params["mimeType"] == "text/csv"
