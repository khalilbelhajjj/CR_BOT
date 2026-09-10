"""A Google Doc has no bytes, and Drive says so in the least useful way.

The operator pasted a link to a campaign's rules. CROS read the document,
created the campaign - and then reported, on the same file, that Drive had
refused the request with a 403 about binary content. Both halves were working
as written: the brief is `export`ed, footage is downloaded, and a download of a
native Google file is a 403 by definition. What reached the phone was a
permission error naming the document that had just been read successfully.
"""

from __future__ import annotations

import pytest

from cros.campaign.discovery.drive_source import GOOGLE_DOC, GOOGLE_SHEET
from cros.core.errors import CrosError
from cros.infrastructure.drive.media import DriveMedia
from cros.infrastructure.workers.asset_tasks import ingest_from_drive

pytestmark = pytest.mark.unit

_SLIDES = "application/vnd.google-apps.presentation"


class TestWhatHasBytesOfItsOwn:
    @pytest.mark.parametrize("mime_type", [GOOGLE_DOC, GOOGLE_SHEET, _SLIDES])
    def test_a_google_format_is_native(self, mime_type: str) -> None:
        assert DriveMedia(file_id="f", name="rules", mime_type=mime_type).is_native

    @pytest.mark.parametrize("mime_type", ["video/mp4", "application/pdf", "image/png"])
    def test_anything_else_is_not(self, mime_type: str) -> None:
        assert not DriveMedia(file_id="f", name="clip", mime_type=mime_type).is_native

    def test_a_docx_is_not_native_because_google_does_not_own_it(self) -> None:
        """It has real bytes, and downloading it is the right call."""
        docx = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        assert not DriveMedia(file_id="f", name="rules.docx", mime_type=docx).is_native


class _StubDrive:
    def __init__(self, *items: DriveMedia) -> None:
        self._items = list(items)
        self.downloaded: list[str] = []

    def __enter__(self) -> _StubDrive:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def resolve(self, link: object) -> list[DriveMedia]:
        return self._items

    def bytes_of(self, file_id: str) -> bytes:
        self.downloaded.append(file_id)
        raise AssertionError("a native Google file must never be downloaded")


@pytest.fixture
def _drive(monkeypatch: pytest.MonkeyPatch):
    import cros.infrastructure.drive as drive_pkg
    from cros.core import config

    def _install(*items: DriveMedia) -> _StubDrive:
        stub = _StubDrive(*items)
        monkeypatch.setattr(drive_pkg, "GoogleDriveMedia", lambda **_: stub)
        monkeypatch.setattr(drive_pkg, "parse_drive_link", lambda link: link)
        monkeypatch.setattr(
            config,
            "get_settings",
            lambda: type("S", (), {"require_drive_grant": staticmethod(lambda: ("i", "s", "r"))})(),
        )
        return stub

    return _install


class TestPastingALinkToTheRules:
    def test_a_lone_google_doc_is_not_downloaded(self, _drive) -> None:
        stub = _drive(DriveMedia(file_id="doc1", name="Rules", mime_type=GOOGLE_DOC))

        with pytest.raises(CrosError) as raised:
            ingest_from_drive("https://docs.google.com/document/d/doc1/edit")

        assert stub.downloaded == []
        assert "no footage" in str(raised.value)

    def test_the_refusal_says_the_text_is_read_as_the_brief(self, _drive) -> None:
        """The operator needs "there was nothing to store", not "access denied"."""
        _drive(DriveMedia(file_id="doc1", name="Rules", mime_type=GOOGLE_DOC))

        with pytest.raises(CrosError) as raised:
            ingest_from_drive("https://docs.google.com/document/d/doc1/edit")

        assert "brief" in str(raised.value)

    def test_an_empty_link_still_says_no_video(self, _drive) -> None:
        """The older message is right for its own case and is kept."""
        _drive()

        with pytest.raises(CrosError) as raised:
            ingest_from_drive("https://drive.google.com/drive/folders/empty")

        assert "no video in it" in str(raised.value)
