"""Reading a Drive share link, which is what an operator actually has.

Campaign organisers on content-reward platforms hand out source footage as a
Drive link. The API takes an id. Everything below is a form seen in the wild,
and the refusals matter as much as the matches: a Drive id is opaque, so a
parser that guessed would eventually hand the API a fragment of somebody's URL
and ask what was in it.
"""

from __future__ import annotations

import pytest

from cros.core.errors import CrosError
from cros.infrastructure.drive.links import DriveTarget, parse_drive_link

pytestmark = pytest.mark.unit

FILE_ID = "1A2b3C4d5E6f7G8h9I0jKlMnOpQrStUv"
FOLDER_ID = "0ByWxyz123456789AbCdEf"


class TestFileLinks:
    @pytest.mark.parametrize(
        "link",
        [
            f"https://drive.google.com/file/d/{FILE_ID}/view?usp=sharing",
            f"https://drive.google.com/file/d/{FILE_ID}/view",
            f"https://drive.google.com/open?id={FILE_ID}",
            f"https://drive.google.com/uc?export=download&id={FILE_ID}",
            f"https://docs.google.com/document/d/{FILE_ID}/edit",
            f"  https://drive.google.com/file/d/{FILE_ID}/view  ",
        ],
    )
    def test_every_shape_yields_the_same_id(self, link: str) -> None:
        parsed = parse_drive_link(link)

        assert parsed.target is DriveTarget.FILE
        assert parsed.id == FILE_ID

    def test_a_bare_id_is_accepted_as_a_file(self) -> None:
        """Operators paste ids - it is what is left after stripping a URL by
        hand, and refusing it would be pedantry. Reading it as a file is wrong
        in the direction that produces a clear 404, not a wrong download."""
        parsed = parse_drive_link(FILE_ID)

        assert parsed.target is DriveTarget.FILE
        assert parsed.id == FILE_ID


class TestFolderLinks:
    @pytest.mark.parametrize(
        "link",
        [
            f"https://drive.google.com/drive/folders/{FOLDER_ID}",
            f"https://drive.google.com/drive/folders/{FOLDER_ID}?usp=drive_link",
            f"https://drive.google.com/drive/u/0/folders/{FOLDER_ID}",
        ],
    )
    def test_a_folder_is_recognised_as_a_folder(self, link: str) -> None:
        parsed = parse_drive_link(link)

        assert parsed.target is DriveTarget.FOLDER
        assert parsed.id == FOLDER_ID

    def test_a_folder_is_never_read_as_a_file(self) -> None:
        """The looser file patterns can match inside a folder URL. Getting this
        backwards downloads nothing and reports a confusing error."""
        parsed = parse_drive_link(f"https://drive.google.com/drive/u/0/folders/{FOLDER_ID}")

        assert parsed.target is not DriveTarget.FILE
        assert parsed.is_folder


class TestWhatItRefuses:
    def test_a_link_to_another_service_is_refused_by_name(self) -> None:
        with pytest.raises(CrosError, match="not a Google Drive address"):
            parse_drive_link("https://dropbox.com/s/abc/video.mp4")

    def test_a_drive_page_that_names_nothing_is_refused(self) -> None:
        """A search or 'my drive' page has no file behind it."""
        with pytest.raises(CrosError, match="does not name a file or a folder"):
            parse_drive_link("https://drive.google.com/drive/my-drive")

    def test_nothing_is_refused(self) -> None:
        with pytest.raises(CrosError, match="No Drive link"):
            parse_drive_link("   ")

    def test_a_word_is_not_an_id(self) -> None:
        with pytest.raises(CrosError, match="neither a Drive link nor a Drive id"):
            parse_drive_link("the folder Ali sent")
